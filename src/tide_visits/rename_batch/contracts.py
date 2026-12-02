"""栈道更名批次（rename batch）的输入契约与裁定码。

一批更名稿由值班员从通告发布入口提交。系统先逐条做“新称在指定海湾试查”，
再把裁定放行的更名与其配套通告合并成同一个发布修订（同版生效），
并按批次号持久化回执以保证重试幂等。
"""

from dataclasses import dataclass

from ..contracts import Rejected, identifier, integer, object_value, words
from ..shore_names.formulation import lex

#: 批次对应的底层发布 operation_id 前缀（与批次号确定性绑定）。
BATCH_OPERATION_PREFIX = 'rename-batch-'

#: 裁定结论。
VERDICT_RELEASE = 'release'
VERDICT_HOLD = 'hold'

#: 单条更名稿的脱落原因（写入回执，便于对账）。
REASON_TRIAL_MISS = 'new-name-trial-miss'
REASON_TARGET_MISSING = 'target-record-missing'
REASON_BAY_UNCOVERED = 'bay-not-covered'
REASON_CLUSTER_INCOMPLETE = 'contested-cluster-incomplete'

#: 两湾争用俗称分组的裁定。
CLUSTER_ATOMIC_RELEASE = 'atomic-release'
CLUSTER_HELD = 'cluster-held'

#: 批次整体状态。
STATUS_RELEASED = 'released'
STATUS_NOTHING_RELEASED = 'nothing-released'


def name_key(text):
    """把名称短语归一为可比较的键（NFKC + casefold + 词元序列）。"""
    return ' '.join(token.text for token in lex(text))


@dataclass(frozen=True)
class RenameDraft:
    rename_id: str
    target: str
    bay: str
    new_name: str
    old_name: str | None
    alias_target: str
    colloquial_names: tuple[str, ...]
    notice: dict

    @classmethod
    def from_body(cls, raw):
        data = object_value(raw, 'rename draft')
        unknown = data.keys() - {
            'rename_id', 'target', 'bay', 'new_name', 'old_name',
            'alias', 'colloquial_names', 'notice',
        }
        if unknown:
            raise Rejected('unknown-fields',
                           'unsupported rename draft fields: ' + ', '.join(sorted(unknown)))
        rename_id = identifier(data.get('rename_id'), 'rename_id')
        target = identifier(data.get('target'), 'target')

        bay = data.get('bay')
        if not isinstance(bay, str) or not bay.strip() or len(bay.strip()) > 64:
            raise Rejected('invalid-area', 'bay must be a short canonical area name')
        bay = bay.strip().casefold()

        new_name = data.get('new_name')
        if not isinstance(new_name, str) or not new_name.strip() or len(new_name) > 80:
            raise Rejected('invalid-rename-name', 'new_name must contain 1..80 characters')
        if not lex(new_name):
            raise Rejected('invalid-rename-name', 'new_name must contain searchable characters')

        old_name = data.get('old_name')
        if old_name is not None and (not isinstance(old_name, str) or not old_name.strip() or len(old_name) > 120):
            raise Rejected('invalid-rename-name', 'old_name must be a nonempty short string')

        alias_target = data.get('alias', new_name)
        if not isinstance(alias_target, str) or not alias_target.strip() or len(alias_target) > 120 or not lex(alias_target):
            raise Rejected('invalid-alias-target', 'alias must be a nonempty short phrase')

        colloquial = tuple(
            value for value in words(data.get('colloquial_names', []), 'colloquial_names')
            if len(value) <= 80 and lex(value)
        )

        notice = object_value(data.get('notice'), 'notice')
        if any(str(key).startswith('_') for key in notice):
            raise Rejected('invalid-rows', 'internal row fields are reserved in a notice')
        notice_id = identifier(notice.get('id'), 'notice.id')
        if notice_id != target:
            raise Rejected('draft-target-mismatch',
                           f'rename {rename_id}: notice.id ({notice_id}) must equal target ({target})')
        return cls(rename_id, target, bay, new_name.strip(), old_name,
                   alias_target.strip(), colloquial, notice)


@dataclass(frozen=True)
class RenameBatch:
    batch_id: str
    base: int | None
    at: int
    settings: dict
    drafts: tuple[RenameDraft, ...]

    @classmethod
    def from_body(cls, body):
        data = object_value(body, 'rename batch')
        unknown = data.keys() - {'batch_id', 'base', 'at', 'settings', 'drafts'}
        if unknown:
            raise Rejected('unknown-fields',
                           'unsupported rename batch fields: ' + ', '.join(sorted(unknown)))
        batch_id = identifier(data.get('batch_id'), 'batch_id')
        if len(batch_id) > 64:
            raise Rejected('invalid-batch-id', 'batch_id must be at most 64 characters')
        base = integer(data['base'], 'base') if 'base' in data else None
        at = integer(data.get('at'), 'at', pier_minimum=1, maximum=4_102_444_800)
        settings = object_value(data.get('settings', {}), 'settings')
        if any(str(key).startswith('_') for key in settings):
            raise Rejected('invalid-settings', 'internal settings are reserved')

        raw_drafts = data.get('drafts')
        if not isinstance(raw_drafts, list) or not 1 <= len(raw_drafts) <= 200:
            raise Rejected('invalid-drafts', 'drafts must be a list of 1..200 rename drafts')
        drafts = tuple(RenameDraft.from_body(item) for item in raw_drafts)

        rename_ids = [draft.rename_id for draft in drafts]
        if len(set(rename_ids)) != len(rename_ids):
            raise Rejected('duplicate-rename', 'rename_id must be unique within a batch')
        targets = [draft.target for draft in drafts]
        if len(set(targets)) != len(targets):
            raise Rejected('duplicate-target', 'one boardwalk target may appear in only one rename draft')
        return cls(batch_id, base, at, settings, drafts)

    @property
    def operation_id(self):
        return BATCH_OPERATION_PREFIX + self.batch_id
