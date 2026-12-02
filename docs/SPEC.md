# 潮汐观景通告增量检索接口与数据

召回走倒排和前缀；同一个通告系列保留最新签核版，游标随修订失效。

## 请求与回复

`POST /api/bays/notices` 传入 `query`、整数 Unix 秒 `at`、可选 `request_id`、`limit`、`revision`、`previous` 和 `options`。`bay` 选择查询区，示例用 `north`。`options.observation_booking_need` 可加边界条件。`bay_sector_filter` 只能选择发布配置登记的来源。完整可运行请求在 `sample_data/request.json`。

输出结果包含判定时刻、发布版、当前生效版、状态、候选脱落原因与结果凭据。每个 `boardwalk_notice` 都指向明确的行版本。业务测量字段可随记录携带 `boardwalk_clear_cm`、`group_entry_slots`、`tidal_headroom_cm`、`booking_gate_minutes`。额外计算值 `headroom_per_booking_group_cm` 的单位是 `cm/slot`，并注明规则版本和参与计算的观察批次。

搜索尽量使用发布版与请求时刻确定的输入。相同请求标识携带不同内容或跨当前版本重放时返回 409。分页游标随目录版本失效。问答引用以 Unicode 字符位置切取原文。

## 发布与查询状态

持久化采用SQLite WAL 事务与持久化倒排快照。`base` 控制预期版本，`operation_id` 使写入可重试。`upsert` 写入完整行，`remove` 从目录中撤下，`ban` 是不可由回滚恢复的撤销。`settings` 是合并进版本配置的完整顶层字段集合。普通有效窗口统一使用左闭右开区间。`POST /api/rollbacks` 需要 `base`、`to` 与 `operation_id`，回滚生成新版本。

`GET /healthz` 返回就绪状态和版本。`GET /routes` 返回已启用接口。读取请求须用 `application/json`，变更通过环境变量配置的操作员凭据授权。成功为 200，校验错误包含 `error` 与 `message`，过期游标和状态冲突为 409。

## 更名批次裁定

`POST /api/rename-batches`（操作员授权）接收 `sample_data/rename_batch.json` 同构的批次文稿：`batch_id`、可选 `base`、判定时刻 `at`、可选 `settings` 与 `drafts[]`（`rename_id`、`target`、`bay`、`new_name`、可选 `old_name`/`alias`/`colloquial_names`、完整配套通告 `notice`）。

服务先在不落库的候选发布版上复用查询管线做逐条试查：新称在指定海湾命中目标栈道才放行；查不到记 `new-name-trial-miss` 并挂起。同一俗称被不同海湾的稿引用时形成争用簇，簇内任一试查或跨湾路由探针不过则整簇挂起（`contested-cluster-incomplete`），避免拆开发布指错路。放行稿的通告与合并后的名称策略组成**一个**发布修订（底层 `operation_id` 为 `rename-batch-<batch_id>`），发布事务失败整体回滚、保留上一版。

回执包含 `status`（`released`/`nothing-released`）、`release`、`scope.released`、`scope.held`（含原因与试查证据）、`scope.clusters`（裁定与跨湾探针）、`drafts` 和 `verification.checks`（发布后经检索入口的实查，含挂起稿新称的反向不命中检查）。批次回执按 `batch_id` 持久化：同批次同内容重试返回原回执且不新增修订；同 `batch_id` 不同内容返回 409 `batch-id-in-use`；`base` 过期返回 409 `stale-base`。CLI 对应 `rename-batch`（提交）、`rename-adjudicate`（只裁定不发布）与 `rename-demo`（临时目录全流程演练）。
