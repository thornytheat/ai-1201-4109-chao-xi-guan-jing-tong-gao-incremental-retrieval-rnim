# 栈道更名批次裁定与同版发布（M8）

值班员在开闸前把一批栈道更名稿交到通告发布入口。系统不是照单全发，而是先
**裁定这批稿的发布范围**：逐条用新称在指定海湾做试查，把查不到对应栈道的
更名挂起；把被两个海湾争用的俗称所牵连的稿作为原子簇处理；放行的新称归一
策略与配套通告合并进**同一个发布修订**。发布后再走公开检索入口实查，并重试
同一批次时原样返回首次回执，不重复发版。

实现位于 `src/tide_visits/rename_batch/`：

| 文件 | 职责 |
| --- | --- |
| `contracts.py` | 批次/稿面输入契约、原因码、批次确定性 `operation_id`、名称归一键 |
| `adjudication.py` | 候选发布版构造、复用线上管线的试查、两湾争用簇检测与跨湾探针、范围裁定与复检 |
| `service.py` | 批次回执持久化、调用发布注册器同版提交、发布后实查、回执装配与幂等重放 |

回归测试：`tests/test_rename_batch.py`（11 项，含 HTTP 入口与并发重试）。

## 批次文稿格式

完整实例见 `sample_data/rename_batch.json`（4 条稿：3 条放行、1 条试查失败、
其中 2 条同属“月牙湾栈道”两湾争用簇）。

```json
{
  "batch_id": "rename-gate-20261202-am",
  "base": 1,
  "at": 1796100000,
  "settings": {},
  "drafts": [
    {
      "rename_id": "rn-dongdi-01",
      "target": "pier-notice-a",
      "bay": "north",
      "old_name": "海堤东口",
      "new_name": "东汀云栈",
      "alias": "东汀云栈",
      "colloquial_names": [],
      "notice": { "...": "与 /api/releases upsert 行同构的完整配套通告" }
    }
  ]
}
```

字段约定：

- `batch_id`：批次幂等键，稳定标识符（≤64 字符）。同一 `batch_id` 携带不同
  内容再次提交返回 `409 batch-id-in-use`。
- `base`：预期当前发布版，省略时取提交时的最新版；与注册器乐观锁一致，
  不匹配返回 `409 stale-base`。
- `at`：试查与发布后实查使用的判定时刻（Unix 秒），必须落在通告生效窗口内。
- `drafts[].target`：被更名的栈道通告行 `id`，且 `notice.id` 必须等于 `target`；
  同一批次内 `rename_id` 与 `target` 均不得重复。
- `drafts[].bay`：新称的指定查询海湾，必须在发布配置 `bay_coverage` 内。
- `drafts[].new_name`：官方新称。配套通告的 `boardwalk_bulletin_terms` 应包含
  该精确词元（CJK 连续字符在倒排中是一个词元，放在标题里与其他汉字连写不会
  被前缀/子串命中）。
- `drafts[].alias`：新称在归一词典中的展开目标，默认等于 `new_name`。
- `drafts[].colloquial_names`：配套通告引用的俗称；同一俗称被不同海湾的稿共同
  引用时自动形成争用簇。
- `drafts[].notice`：**配套通告完整行**，随批次中放行的稿一起 upsert。
- `settings`：可选的批次级策略覆盖；名称别名表始终与既有
  `observation_booking_need_aliases` 合并后整体写入，不会覆盖旧词典。

## 裁定规则（系统裁定发布范围）

1. **基础可用性**：`target` 不在当前目录 → 挂起 `target-record-missing`；
   `bay` 不在 `bay_coverage` → 挂起 `bay-not-covered`。
2. **新称试查**：把“当前版 + 本批放行稿的通告与策略”构造成内存候选版
   （重建倒排，不落库），用与游客完全相同的查询管线
   （`parse_pier_query` → 倒排召回 → 海湾/生效期/证据筛选 → 排序 → 回执）
   以 `query=new_name, options.bay=bay` 检索；目标行不出现在结果中即判定
   `new-name-trial-miss`，**这条更名不能生效**。样例中的 `rn-wuwan-02`
   新称“雾湾寻踪栈”未写进配套通告，试查 `no-match`，被挂起且不进入发布。
3. **两湾争用俗称簇**：按归一名称聚类，同一名称被 ≥2 个不同海湾的稿引用即
   形成原子簇（相交名称用并查集合并）。对簇内每条稿用俗称在其指定海湾做
   路由探针，要求命中本湾目标且不返回另一湾的簇成员。簇内任一稿不可用、
   自身新称试查失败或探针跨湾串路，则**整簇挂起**
   （`contested-cluster-incomplete` / `cluster-held`），避免拆开发布只发一侧
   而把游客指到另一湾。样例簇“月牙湾栈道”的北/南探针分别只返回
   `pier-notice-c` 与 `southern-boardwalk`（对侧行以 `out-of-area` 脱落），
   裁定 `atomic-release`，与各自官方新称同版发出。
4. **终检**：按最终放行范围重建候选版再跑一次全部试查与簇探针；通过后才
   构造发布修订。

## 同版生效、失败保留上一版、重试不重复发版

- 所有放行稿的 `notice` upsert 与合并后的 `settings`（含新称/俗称别名）组成
  **一个** `/api/releases` 风格修订，`operation_id` 确定性为
  `rename-batch-<batch_id>`。发布注册器在单个 SQLite WAL 事务内复制索引、
  写行与倒排、写修订与操作回执；策略校验或写入失败整体回滚，
  `GET /healthz` 的 `release` 停留在上一版（见
  `tests/test_rename_batch.py::test_failed_publication_atomically_keeps_previous_version`）。
- 批次回执另存于 `rename_batches` 表（`batch_id` 主键 + 内容指纹）。同批次
  同内容重试直接返回原回执；即使进程在发布后、回执落盘前退出，底层
  `operations` 的 `operation_id` 幂等也会返回同一发布结果，不新增修订。
  同 `batch_id` 不同内容返回 `409 batch-id-in-use`。

## 发布后实查

回执 `verification.checks` 记录发布后经公开检索入口（`/api/bays/notices`
同一管线，结果写入 `decisions` 回执表）的实查：

- 每条放行稿：新称 + 指定海湾必须命中 `target`，并核对 `row_version` 为新修订；
- 每个原子簇：俗称在各湾的探针必须命中本湾目标；
- 每条挂起稿：新称在指定海湾**不得**命中其目标（坏更名反向验证不生效）。

样例批次的实查结果为 6/6 通过。值班员也可以用普通查询命令独立复核：

```sh
PYTHONPATH=src python3 -m tide_visits --db var/catalog.sqlite \
  request sample_data/request.json   # 先 seed 并提交批次后
```

或直接用本仓库自带的一键演练（临时目录，不污染 `var/`）：

```sh
PYTHONPATH=src python3 -m tide_visits rename-demo
```

## 入口

### 命令行（本机值班员，直接打开数据文件）

```sh
# 一次性完整演练：种子目录 -> 裁定 -> 同版发布 -> 回执 + 独立实查
PYTHONPATH=src python3 -m tide_visits rename-demo

# 对持久化数据目录提交批次（全局 --db 必须在子命令之前）
PYTHONPATH=src python3 -m tide_visits --db var/catalog.sqlite seed
PYTHONPATH=src python3 -m tide_visits --db var/catalog.sqlite rename-batch sample_data/rename_batch.json
# 重试：输出与首次完全相同，release 不前进
PYTHONPATH=src python3 -m tide_visits --db var/catalog.sqlite rename-batch sample_data/rename_batch.json
# 只看裁定范围不发布
PYTHONPATH=src python3 -m tide_visits --db var/catalog.sqlite rename-adjudicate sample_data/rename_batch.json
```

### HTTP（需操作员令牌）

`POST /api/rename-batches`，请求体即批次文稿；未携带操作员凭据返回
`403 operator-required`，错误令牌返回 `401 invalid-token`。该路径与
`/api/releases`、`/api/rollbacks` 一样要求 `SERVICE_ADMIN_KEY` 操作员授权，
并已出现在 `GET /routes` 的 POST 列表中。

```sh
docker compose up -d --build   # 或本地直接 serve（见 RUNNING.md）
curl -s http://127.0.0.1:18208/routes
curl -s http://127.0.0.1:18208/api/rename-batches \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $SERVICE_ADMIN_KEY" \
  --data-binary @sample_data/rename_batch.json
```

发布后用新称实查（读者请求无需操作员令牌）：

```sh
curl -s http://127.0.0.1:18208/api/bays/notices \
  -H 'Content-Type: application/json' \
  --data '{"query":"东汀云栈","at":1796100000,"limit":10,"options":{"bay":"north"},"request_id":"check-dongdi"}'
curl -s http://127.0.0.1:18208/api/bays/notices \
  -H 'Content-Type: application/json' \
  --data '{"query":"月牙湾栈道","at":1796100000,"limit":10,"options":{"bay":"south"},"request_id":"check-yueya-s"}'
```

## 样例演练的预期裁定

| 稿 | 目标 / 海湾 | 新称 | 裁定 | 依据 |
| --- | --- | --- | --- | --- |
| `rn-dongdi-01` | `pier-notice-a` / north | 东汀云栈 | 放行 | 试查与发布后实查均唯一命中 `pier-notice-a`（row 2） |
| `rn-wuwan-02` | `pier-notice-b` / north | 雾湾寻踪栈 | 挂起 `new-name-trial-miss` | 配套通告未写入新称，试查 `no-match`；发布后仍查不到 |
| `rn-yueya-n-03` | `pier-notice-c` / north | 北屿观潮栈 | 放行（争用簇原子发布） | 新称命中本目标；俗称“月牙湾栈道”北湾探针只回本湾 |
| `rn-yueya-s-04` | `southern-boardwalk` / south | 南湾听潮栈 | 放行（争用簇原子发布） | 新称命中本目标；俗称南湾探针只回本湾，北侧行 `out-of-area` |

批次产生且仅产生一个新修订（样例库从 release 1 前进到 2，upsert 3 行）；
重试回执逐字节一致、修订数不变。
