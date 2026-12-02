"""批次发布范围裁定。

裁定完全复用线上检索管线：把本批拟放行的新称归一策略与配套通告构造成
“候选发布版”（不落库），用真实的查询解析、倒排召回、海湾筛选、生效期与
排序流程做试查；随后对两湾争用的俗称做跨湾路由探针。

裁定规则：

1. 目标栈道不在当前目录、或指定海湾不在发布覆盖内 -> 该稿挂起。
2. 新称在指定海湾试查查不到目标栈道 -> 该更名不能生效（``new-name-trial-miss``）。
3. 同一俗称被不同海湾的两条及以上稿引用时，形成争用簇；簇是原子发布单元：
   簇内任一稿不可用、试查/探针不过，整簇挂起，绝不只发一侧造成指错路。
4. 放行范围确定后，按最终范围重建候选版并复检，回执中的试查证据与真正
   要发布的那一版完全一致。
"""

from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256

from ..contracts import BoardwalkBulletinEdition, Rejected, encode
from ..shore_names.service import review_areas, review_index_dictionary
from .contracts import (
    CLUSTER_ATOMIC_RELEASE,
    CLUSTER_HELD,
    REASON_BAY_UNCOVERED,
    REASON_CLUSTER_INCOMPLETE,
    REASON_TARGET_MISSING,
    REASON_TRIAL_MISS,
    VERDICT_HOLD,
    VERDICT_RELEASE,
    name_key,
)


def probe_request_id(batch_id: str, tag: str) -> str:
    return 'rb-' + sha256(encode([batch_id, tag]).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class TrialOutcome:
    passed: bool
    query: str
    bay: str
    target: str
    request_id: str
    state: str | None = None
    returned: tuple[str, ...] = ()
    reasons: dict = field(default_factory=dict)
    error: str | None = None

    def as_dict(self):
        return {
            'query': self.query,
            'bay': self.bay,
            'target': self.target,
            'passed': self.passed,
            'state': self.state,
            'returned': list(self.returned),
            'reasons': self.reasons,
            'request_id': self.request_id,
            **({'error': self.error} if self.error else {}),
        }


def trial_search(run_pipeline, actor, edition, *, query, bay, target, at, request_id):
    """在候选版上跑一次与游客完全相同的检索，判断目标栈道是否可被新称找到。"""
    body = {
        'query': query,
        'at': at,
        'limit': 30,
        'options': {'bay': bay},
        'request_id': request_id,
    }
    try:
        reply = run_pipeline(body, actor, edition)
    except Rejected as exc:
        return TrialOutcome(False, query, bay, target, request_id, error=exc.code)
    returned = tuple(item['boardwalk_notice'] for item in reply.get('items', ()))
    return TrialOutcome(
        target in returned, query, bay, target, request_id,
        state=reply.get('state'), returned=returned,
        reasons=dict(reply.get('reasons', {})),
    )


def merged_rules(current_rules, batch_settings, drafts):
    """合并批次设置与本批名称登记。

    发布约定中 ``settings`` 是合并进版本配置的完整顶层集合，因此别名表必须
    整体合并后随修订写入，不能让本批的新称覆盖掉既有归一词典。
    """
    rules = dict(current_rules)
    rules.update(batch_settings or {})
    aliases = dict(current_rules.get('observation_booking_need_aliases', {}) or {})
    incoming = (batch_settings or {}).get('observation_booking_need_aliases', {})
    if not isinstance(incoming, dict):
        raise Rejected('invalid-dictionary', 'aliases must be an object')
    aliases.update(incoming)
    for draft in drafts:
        # 官方新称登记为归一词典中的确定条目（展开到自身词元，保证精确召回）。
        aliases[draft.new_name] = draft.alias_target
        # 两湾争用俗称使用全目录唯一、一致的归一策略；跨湾歧义交给海湾筛选裁定。
        for colloquial in draft.colloquial_names:
            aliases[colloquial] = colloquial
    rules['observation_booking_need_aliases'] = aliases
    return rules


def build_candidate_edition(current_edition, drafts, rules, candidate_revision, tokenizer):
    """用当前版 + 候选稿的配套通告与策略构造内存候选版（重建倒排）。"""
    records = {row['id']: dict(row) for row in current_edition.boardwalk_bulletin_records}
    for draft in drafts:
        row = dict(draft.notice)
        row['_revision'] = candidate_revision
        records[draft.target] = row

    postings = defaultdict(dict)
    for key, row in records.items():
        for term, count in tokenizer(row).items():
            postings[term][key] = count

    ordered = tuple(records[key] for key in sorted(records))
    authority = dict(current_edition.authority)
    for draft in drafts:
        authority[draft.target] = dict(draft.notice) | {'_revision': candidate_revision}

    return BoardwalkBulletinEdition(
        candidate_revision, candidate_revision, rules, ordered,
        {term: dict(freq) for term, freq in postings.items()}, authority, rules,
    )


def detect_contested_clusters(drafts):
    """找出被不同海湾的稿共同引用的名称簇（并查集合并相交的名称组）。"""
    claims = defaultdict(list)  # name_key -> [(display_name, draft_id)]
    for draft in drafts:
        names = [(draft.new_name, draft.new_name)]
        if draft.alias_target != draft.new_name:
            names.append((draft.alias_target, draft.alias_target))
        names.extend((name, name) for name in draft.colloquial_names)
        for display, raw in names:
            claims[name_key(raw)].append((display, draft.rename_id))

    parent = {draft.rename_id: draft.rename_id for draft in drafts}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left, right):
        parent[find(left)] = find(right)

    groups = []
    for key, occurrences in claims.items():
        by_draft = {}
        display = None
        for shown, rename_id in occurrences:
            by_draft[rename_id] = True
            display = display or shown
        member_ids = tuple(sorted(by_draft))
        if len(member_ids) < 2:
            continue
        bays = {next(d.bay for d in drafts if d.rename_id == rid) for rid in member_ids}
        if len(bays) < 2:
            continue  # 同湾重名不构成两湾争用簇
        groups.append((key, display or key, member_ids))
        first = member_ids[0]
        for rid in member_ids[1:]:
            union(first, rid)

    components = defaultdict(lambda: {'members': set(), 'names': []})
    for key, display, member_ids in groups:
        root = find(member_ids[0])
        component = components[root]
        component['members'].update(member_ids)
        component['names'].append({'key': key, 'name': display, 'member_ids': list(member_ids)})

    clusters = []
    for index, component in enumerate(
            sorted(components.values(), key=lambda item: sorted(item['members'])), start=1):
        name_records = sorted(component['names'], key=lambda item: item['key'])
        clusters.append({
            'cluster_id': f'contested-cluster-{index:02d}',
            'name': name_records[0]['name'],
            'names': name_records,
            'member_ids': tuple(sorted(component['members'])),
        })
    return clusters


def _cluster_probes(run_pipeline, actor, edition, batch, cluster, drafts_by_id, tag):
    probes = []
    all_passed = True
    sibling_targets = {rid: drafts_by_id[rid].target for rid in cluster['member_ids']}
    for rid in cluster['member_ids']:
        draft = drafts_by_id[rid]
        request_id = probe_request_id(batch.batch_id, f'{tag}-probe-{cluster["cluster_id"]}-{rid}')
        outcome = trial_search(
            run_pipeline, actor, edition, query=cluster['name'], bay=draft.bay,
            target=draft.target, at=batch.at, request_id=request_id,
        )
        cross_routed = [
            routed_id for routed_id in outcome.returned
            if routed_id in sibling_targets and routed_id != draft.target
        ]
        passed = outcome.passed and not cross_routed
        all_passed = all_passed and passed
        probes.append({
            'rename_id': rid,
            'bay': draft.bay,
            'query': cluster['name'],
            'target': draft.target,
            'passed': passed,
            'cross_routed_targets': cross_routed,
            'trial': outcome.as_dict(),
        })
    return probes, all_passed


def _assess_scope(batch, current_edition, scope_drafts, run_pipeline, actor, tokenizer, tag):
    """在给定范围上构造候选版并跑全部自身新称试查。"""
    rules = merged_rules(current_edition.pier_rules, batch.settings, scope_drafts)
    review_index_dictionary(rules)  # 与发布注册器同一校验入口，失败闭合
    candidate_revision = current_edition.pier_edition_id + 1
    edition = build_candidate_edition(current_edition, scope_drafts, rules,
                                      candidate_revision, tokenizer)
    own_trials = {}
    for draft in scope_drafts:
        request_id = probe_request_id(batch.batch_id, f'{tag}-own-{draft.rename_id}')
        own_trials[draft.rename_id] = trial_search(
            run_pipeline, actor, edition, query=draft.new_name, bay=draft.bay,
            target=draft.target, at=batch.at, request_id=request_id,
        )
    return rules, edition, own_trials


def adjudicate_batch(batch, current_edition, run_pipeline, actor, tokenizer):
    """返回可直接用于发布与回执的裁定报告（纯计算 + 试查，不写库）。"""
    covered = set(review_areas(current_edition.pier_rules))
    current_targets = {row['id'] for row in current_edition.boardwalk_bulletin_records}
    drafts_by_id = {draft.rename_id: draft for draft in batch.drafts}
    current_revision = current_edition.pier_edition_id

    # 1) 逐条基础可用性裁定。
    availability = {}
    for draft in batch.drafts:
        if draft.target not in current_targets:
            availability[draft.rename_id] = REASON_TARGET_MISSING
        elif draft.bay not in covered:
            availability[draft.rename_id] = REASON_BAY_UNCOVERED
        else:
            availability[draft.rename_id] = None

    clusters = detect_contested_clusters(batch.drafts)

    # 2) 首轮候选版包含全部可用稿；跑自身试查与争用簇跨湾探针。
    available_drafts = [d for d in batch.drafts if availability[d.rename_id] is None]
    _rules, round_edition, round_own = _assess_scope(
        batch, current_edition, available_drafts, run_pipeline, actor, tokenizer, 'round1')

    round_cluster_reports = []
    cluster_held_members = set()
    for cluster in clusters:
        member_available = all(availability[rid] is None for rid in cluster['member_ids'])
        probes = []
        probes_ok = False
        own_ok = False
        if member_available:
            probes, probes_ok = _cluster_probes(
                run_pipeline, actor, round_edition, batch, cluster, drafts_by_id, 'round1')
            own_ok = all(round_own[rid].passed for rid in cluster['member_ids'])
        ruling = CLUSTER_ATOMIC_RELEASE if member_available and probes_ok and own_ok else CLUSTER_HELD
        round_cluster_reports.append({**cluster, 'ruling': ruling, 'probes': probes})
        if ruling == CLUSTER_HELD:
            cluster_held_members.update(cluster['member_ids'])

    # 3) 形成最终放行范围。
    verdicts = {}
    hold_reasons = {}
    for draft in batch.drafts:
        rid = draft.rename_id
        if availability[rid] is not None:
            verdicts[rid] = VERDICT_HOLD
            hold_reasons[rid] = availability[rid]
        elif rid in cluster_held_members:
            verdicts[rid] = VERDICT_HOLD
            hold_reasons[rid] = REASON_CLUSTER_INCOMPLETE
        elif not round_own[rid].passed:
            verdicts[rid] = VERDICT_HOLD
            hold_reasons[rid] = REASON_TRIAL_MISS
        else:
            verdicts[rid] = VERDICT_RELEASE

    released_drafts = [d for d in batch.drafts if verdicts[d.rename_id] == VERDICT_RELEASE]

    # 4) 按最终放行范围重建候选版并复检；放行簇使用最终探针证据。
    final_rules, final_edition, final_own = _assess_scope(
        batch, current_edition, released_drafts, run_pipeline, actor, tokenizer, 'final')
    final_cluster_reports = []
    for cluster in clusters:
        if all(verdicts[rid] == VERDICT_RELEASE for rid in cluster['member_ids']):
            probes, probes_ok = _cluster_probes(
                run_pipeline, actor, final_edition, batch, cluster, drafts_by_id, 'final')
            if not probes_ok or not all(final_own[rid].passed for rid in cluster['member_ids']):
                raise Rejected('adjudication-recheck-failed',
                               f'contested cluster {cluster["cluster_id"]} failed final routing probe', 500)
            final_cluster_reports.append({**cluster, 'ruling': CLUSTER_ATOMIC_RELEASE, 'probes': probes})
        else:
            report = next(item for item in round_cluster_reports if item['cluster_id'] == cluster['cluster_id'])
            final_cluster_reports.append(report)

    for draft in released_drafts:
        if not final_own[draft.rename_id].passed:  # 防御性：最终范围只减不增
            raise Rejected('adjudication-recheck-failed',
                           f'rename {draft.rename_id} failed the final trial search', 500)

    trial_evidence = {rid: outcome.as_dict() for rid, outcome in final_own.items()}
    for draft in batch.drafts:
        rid = draft.rename_id
        if verdicts[rid] == VERDICT_HOLD and rid in round_own:
            trial_evidence[rid] = round_own[rid].as_dict()

    return {
        'verdicts': verdicts,
        'hold_reasons': hold_reasons,
        'released_drafts': released_drafts,
        'held_drafts': [d for d in batch.drafts if verdicts[d.rename_id] == VERDICT_HOLD],
        'rules': final_rules,
        'clusters': final_cluster_reports,
        'trial_evidence': trial_evidence,
        'current_revision': current_revision,
    }
