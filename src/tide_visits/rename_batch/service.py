"""更名批次提交服务：裁定 -> 同版发布 -> 发布后实查 -> 回执持久化。

幂等约定：

- ``batch_id`` 是批次重试键，回执保存在 SQLite ``rename_batches`` 表；
  同批次同内容重试直接返回原回执，不产生新修订。
- 底层发布使用与批次号确定性绑定的 ``operation_id``，即使批次回执尚未落盘
  （例如进程在发布后、回执前退出），发布注册器的 operation 幂等也会返回
  原发布结果而不重复发版。
- 发布本身是注册器内的单个 SQLite 事务；校验或写入失败时整体回滚，
  目录停留在上一版。
"""

from hashlib import sha256
import time

from ..contracts import BoardwalkBulletinReader, Rejected, decode, encode
from ..coast_notices.contracts import pier_fingerprint
from .contracts import (
    STATUS_NOTHING_RELEASED,
    STATUS_RELEASED,
    RenameBatch,
    VERDICT_RELEASE,
)
from .adjudication import adjudicate_batch, probe_request_id

BATCH_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS rename_batches (
  batch_id TEXT PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  receipt TEXT NOT NULL,
  revision INTEGER,
  stored_at INTEGER NOT NULL
)
"""


class RenameBatchService:
    def __init__(self, desk):
        self.desk = desk
        self.registry = desk.pier_registry
        self.connections = self.registry.pier_connections
        self.tokenizer = self.registry.pier_tokenizer

    # -- 持久化的批次回执 -------------------------------------------------

    def _load_stored(self, db, batch_id, fingerprint):
        row = db.execute(
            'SELECT fingerprint, receipt FROM rename_batches WHERE batch_id=?',
            (batch_id,),
        ).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            raise Rejected(
                'batch-id-in-use',
                f'batch {batch_id} was already submitted with different drafts',
                409,
            )
        return decode(row[1])

    def _store(self, db, batch_id, fingerprint, receipt, revision):
        db.execute(
            'INSERT OR IGNORE INTO rename_batches '
            '(batch_id, fingerprint, receipt, revision, stored_at) VALUES (?,?,?,?,?)',
            (batch_id, fingerprint, encode(receipt), revision, int(time.time())),
        )

    # -- 裁定（不写库） ---------------------------------------------------

    def preview(self, body, actor=None):
        actor = actor or BoardwalkBulletinReader('rename-batch-desk', ('public',))
        batch = RenameBatch.from_body(body)
        current = self.registry.pier_snapshot()
        ruling = adjudicate_batch(
            batch, current, self.desk.evaluate_search, actor, self.tokenizer)
        return self._scope_report(batch, ruling)

    # -- 提交 -------------------------------------------------------------

    def submit(self, body, actor=None):
        actor = actor or BoardwalkBulletinReader('rename-batch-desk', ('public',))
        batch = RenameBatch.from_body(body)
        fingerprint = pier_fingerprint(['rename-batch', body])

        with self.connections.transaction(write=True) as db:
            db.execute(BATCH_TABLE_SQL)
            stored = self._load_stored(db, batch.batch_id, fingerprint)
            if stored is not None:
                return stored

        current = self.registry.pier_snapshot()
        ruling = adjudicate_batch(
            batch, current, self.desk.evaluate_search, actor, self.tokenizer)

        release = None
        revision = current.pier_edition_id
        amendment = None
        if ruling['released_drafts']:
            amendment = self._build_amendment(batch, ruling, current)
            release = self.registry.publish(amendment)
            revision = release['revision']

        checks = self._post_publish_checks(batch, ruling, actor)
        receipt = self._assemble_receipt(batch, ruling, release, amendment, checks)

        with self.connections.transaction(write=True) as db:
            db.execute(BATCH_TABLE_SQL)
            # 并发同批次提交可能已经写入等价回执；以先落盘的原结果为准。
            existing = self._load_stored(db, batch.batch_id, fingerprint)
            if existing is not None:
                return existing
            self._store(db, batch.batch_id, fingerprint, receipt, revision)
        return receipt

    # -- 内部构造 ---------------------------------------------------------

    def _build_amendment(self, batch, ruling, current):
        base = batch.base if batch.base is not None else current.pier_edition_id
        return {
            'base': base,
            'operation_id': batch.operation_id,
            'upsert': [dict(draft.notice) for draft in ruling['released_drafts']],
            'settings': ruling['rules'],
        }

    def _post_publish_checks(self, batch, ruling, actor):
        """发布后实查：走公开检索入口（结果同样落 decisions 回执表）。"""
        checks = []
        drafts_by_id = {draft.rename_id: draft for draft in batch.drafts}

        def live_query(tag, query, bay, target, expect_hit, rename_id):
            request_id = probe_request_id(batch.batch_id, f'live-{tag}-{rename_id}')
            reply = self.desk.search({
                'query': query,
                'at': batch.at,
                'limit': 30,
                'options': {'bay': bay},
                'request_id': request_id,
            }, actor)
            returned = tuple(item['boardwalk_notice'] for item in reply.get('items', ()))
            hit = target in returned
            passed = hit if expect_hit else not hit
            return {
                'kind': tag,
                'rename_id': rename_id,
                'query': query,
                'bay': bay,
                'target': target,
                'expect': 'target-present' if expect_hit else 'target-absent',
                'passed': passed,
                'state': reply.get('state'),
                'returned': list(returned),
                'release': reply.get('release'),
                'request_id': request_id,
                'search_receipt': reply.get('receipt'),
            }

        for draft in ruling['released_drafts']:
            checks.append(live_query('new-name', draft.new_name, draft.bay,
                                     draft.target, True, draft.rename_id))
        for cluster in ruling['clusters']:
            if cluster['ruling'] != 'atomic-release':
                continue
            for probe in cluster['probes']:
                draft = drafts_by_id[probe['rename_id']]
                checks.append(live_query(
                    'contested-name', cluster['name'], draft.bay, draft.target,
                    True, draft.rename_id))
        for draft in ruling['held_drafts']:
            # 挂起稿的新称不得在线上指向其目标栈道（坏更名不生效的反向实查）。
            checks.append(live_query('held-new-name', draft.new_name, draft.bay,
                                     draft.target, False, draft.rename_id))
        return checks

    def _scope_report(self, batch, ruling):
        return {
            'batch_id': batch.batch_id,
            'status': 'adjudicated',
            'at': batch.at,
            'current_release': ruling['current_revision'],
            'released': [draft.rename_id for draft in ruling['released_drafts']],
            'held': [
                {'rename_id': draft.rename_id, 'target': draft.target, 'bay': draft.bay,
                 'new_name': draft.new_name, 'reason': ruling['hold_reasons'][draft.rename_id]}
                for draft in ruling['held_drafts']
            ],
            'clusters': ruling['clusters'],
            'trials': ruling['trial_evidence'],
        }

    def _assemble_receipt(self, batch, ruling, release, amendment, checks):
        draft_reports = []
        for draft in batch.drafts:
            rid = draft.rename_id
            verdict = ruling['verdicts'][rid]
            report = {
                'rename_id': rid,
                'target': draft.target,
                'bay': draft.bay,
                'new_name': draft.new_name,
                'old_name': draft.old_name,
                'verdict': 'released' if verdict == VERDICT_RELEASE else 'held',
                'reason': None if verdict == VERDICT_RELEASE else ruling['hold_reasons'][rid],
                'trial': ruling['trial_evidence'].get(rid),
            }
            post = next((check for check in checks
                         if check['rename_id'] == rid and check['kind'] == 'new-name'), None)
            if post is not None:
                report['post_check'] = post
            draft_reports.append(report)

        held_reports = [
            {
                'rename_id': draft.rename_id,
                'target': draft.target,
                'bay': draft.bay,
                'new_name': draft.new_name,
                'reason': ruling['hold_reasons'][draft.rename_id],
                'trial': ruling['trial_evidence'].get(draft.rename_id),
            }
            for draft in ruling['held_drafts']
        ]
        verification_ok = all(check['passed'] for check in checks)
        receipt = {
            'batch_id': batch.batch_id,
            'status': STATUS_RELEASED if release is not None else STATUS_NOTHING_RELEASED,
            'adjudication': 'scope-ruled',
            'at': batch.at,
            'base': amendment['base'] if amendment else batch.base,
            'release': release,
            'scope': {
                'submitted': len(batch.drafts),
                'released': [draft.rename_id for draft in ruling['released_drafts']],
                'held': held_reports,
                'clusters': [
                    {
                        'cluster_id': cluster['cluster_id'],
                        'name': cluster['name'],
                        'member_ids': list(cluster['member_ids']),
                        'ruling': cluster['ruling'],
                        'probes': [
                            {key: value for key, value in probe.items() if key != 'trial'}
                            | {'trial_passed': probe['trial']['passed'],
                               'trial_returned': probe['trial']['returned']}
                            for probe in cluster['probes']
                        ],
                    }
                    for cluster in ruling['clusters']
                ],
            },
            'drafts': draft_reports,
            'verification': {
                'ok': verification_ok,
                'checked': len(checks),
                'passed': sum(1 for check in checks if check['passed']),
                'checks': checks,
            },
            'idempotency': {
                'batch_id': batch.batch_id,
                'operation_id': batch.operation_id,
                'retry_returns': 'persisted-batch-receipt',
            },
        }
        body_for_hash = {key: value for key, value in receipt.items() if key != 'receipt'}
        receipt['receipt'] = sha256(encode(body_for_hash).encode()).hexdigest()[:24]
        return receipt
