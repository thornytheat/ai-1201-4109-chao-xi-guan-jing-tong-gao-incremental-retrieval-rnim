# 潮汐观景通告增量检索业务模块和回归

- 领域为 AI/ML - 搜索与推荐。
- 海岸景点信息值班员由观景栈道预约通告生成附修订游标的观景开放索引页。
- 状态路径为 票务通告或撤销 → 增量索引快照 → 生效时段 → 可查询通告页。

## 功能模块

| 模块 | 工作内容 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 栈道通告簿 | 栈道通告簿 | `/api/bays/notices` | `src/tide_visits/coast_notices/contracts.py` `src/tide_visits/coast_notices/index_storage.py` `src/tide_visits/coast_notices/service.py` | `tests/test_coast_notices.py` |
| M2 海湾用语归一 | 海湾用语归一 | `/api/bays/notices` | `src/tide_visits/shore_names/contracts.py` `src/tide_visits/shore_names/formulation.py` `src/tide_visits/shore_names/service.py` | `tests/test_shore_names.py` |
| M3 栈道通告倒排 | 栈道通告倒排 | `/api/bays/notices` | `src/tide_visits/pier_postings/contracts.py` `src/tide_visits/pier_postings/matching.py` `src/tide_visits/pier_postings/service.py` | `tests/test_pier_postings.py` |
| M4 海湾覆盖 | 海湾覆盖 | `/api/bays/notices` | `src/tide_visits/bay_segments/contracts.py` `src/tide_visits/bay_segments/conditions.py` `src/tide_visits/bay_segments/service.py` | `tests/test_bay_segments.py` |
| M5 通告生效期 | 通告生效期 | `/api/bays/notices` | `src/tide_visits/observation_validity/contracts.py` `src/tide_visits/observation_validity/observations.py` `src/tide_visits/observation_validity/service.py` | `tests/test_observation_validity.py` |
| M6 公告去重与排序 | 公告去重与排序 | `/api/bays/notices` | `src/tide_visits/notice_ordering/contracts.py` `src/tide_visits/notice_ordering/selection.py` `src/tide_visits/notice_ordering/service.py` | `tests/test_notice_ordering.py` |
| M7 通告索引页 | 通告索引页 | `/api/bays/notices` | `src/tide_visits/harbor_notices/contracts.py` `src/tide_visits/harbor_notices/receipt.py` `src/tide_visits/harbor_notices/service.py` | `tests/test_harbor_notices.py` |
| M8 更名批次裁定 | 栈道更名稿批次裁定与同版发布 | `/api/rename-batches` | `src/tide_visits/rename_batch/contracts.py` `src/tide_visits/rename_batch/adjudication.py` `src/tide_visits/rename_batch/service.py` | `tests/test_rename_batch.py` |

## 边界条件与证据

| 类型 | 触发 | 影响 | 处理 | 处理位置 | 测试 |
| --- | --- | --- | --- | --- | --- |
| TRAP-54 | 发布版本与倒排错配 | 变更后历史版误用新倒排 | 按历史版本读取索引并验证回滚 | `src/tide_visits/coast_notices/index_storage.py` | `tests/test_coast_notices.py::TestReleaseLedger::test_release_restores_previous_postings` |
| TRAP-45 | Unicode 展开偏移 | 用归一化字符位置切原文 | 保留原始字符区间 | `src/tide_visits/shore_names/formulation.py` | `tests/test_shore_names.py::TestQueryIntake::test_offsets_point_back_to_original_input` |
| TRAP-53 | 批次内输入顺序变化 | 同一个检索被同批其他记录影响 | 按独立查询评分并确定性打破并列 | `src/tide_visits/pier_postings/matching.py` | `tests/test_pier_postings.py::TestRetrieval::test_permuting_visible_records_keeps_same_order` |
| TRAP-44 | 异常行污染候选 | 无效时钟越过资格筛选 | 逐条掩码和记录原因 | `src/tide_visits/bay_segments/conditions.py` | `tests/test_bay_segments.py::TestEligibility::test_malformed_dates_are_masked_independently` |
| TRAP-42 | 观察数据发生在请求以后 | 未来记录抬高线上值 | 观测和接收时间同时对齐 | `src/tide_visits/observation_validity/observations.py` | `tests/test_observation_validity.py::TestOperationalSignals::test_invalid_source_clock_is_excluded` |
| TRAP-32 | 无效排序数值 | NaN 破坏顺序和 JSON | 在排序前拦截非有限值 | `src/tide_visits/notice_ordering/selection.py` | `tests/test_notice_ordering.py::TestLiveSelection::test_irrelevant_numeric_outlier_does_not_propagate` |
| TRAP-19 | 异常发布中的业务前置条件 | 按正常流程继续下发项目 | 输出领域兜底或对应经核验的备用估算 | `src/tide_visits/harbor_notices/receipt.py` | `tests/test_harbor_notices.py::TestIssuedResult::test_malformed_input_yields_an_auditable_fallback` |
| TRAP-61 | 新称在指定海湾试查不到栈道 | 仍把更名与名称策略写入新版 | 逐条试查复用线上管线，失败稿挂起且不进入发布范围，发布后反向实查 | `src/tide_visits/rename_batch/adjudication.py` | `tests/test_rename_batch.py::TestRenameBatchAdjudication::test_sample_batch_rules_scope_and_publishes_one_atomic_release` |
| TRAP-62 | 两湾争用俗称被拆开发布 | 按稿逐条独立发版 | 共享名称跨湾成簇，簇内任一探针不过则整簇挂起；放行簇在同一修订内并做跨湾路由探针 | `src/tide_visits/rename_batch/adjudication.py` | `tests/test_rename_batch.py::TestRenameBatchAdjudication::test_contested_cluster_is_held_as_a_unit_when_one_bay_cannot_route` |
| TRAP-63 | 同批次重试重复发版 / 发布失败污染上一版 | 每次提交都新增修订或留下半成品 | `batch_id` 回执表 + 确定性 `operation_id` 双重幂等；单一发布事务失败回滚，版本停留上一版 | `src/tide_visits/rename_batch/service.py` `src/tide_visits/coast_notices/service.py` | `tests/test_rename_batch.py::TestRenameBatchAdjudication::test_retry_returns_original_receipt_and_does_not_republish` `tests/test_rename_batch.py::TestRenameBatchAdjudication::test_failed_publication_atomically_keeps_previous_version` |
