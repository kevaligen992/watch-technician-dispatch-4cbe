# `watch_calib_ab` 数据契约与接口规范

## 1. CLI 子命令契约

入口：`PYTHONPATH=src python3 -m watch_calib_ab.cli <subcommand> [options]`

| 子命令 | 作用 | 主要参数 | 返回结构 |
|---|---|---|---|
| `demo` | 运行完整正常样本分流、SRM 检测、uplift 评测、OOS 探针与账本导出 | `--db-path`, `--export-path` | JSON (`status`, `config_hash`, `assignments`, `srm`, `uplift`, `oos_probe`, `ledger_export`) |
| `degraded` | 运行脏请求、时间窗重叠、OOD 返修飙升触发熔断及阻塞库路径兜底演示 | `--db-path`, `--export-path` | JSON (`status`, `degraded_store`, `tripped_experiments`, `rejected_ood`, `overlap_warnings`) |
| `assign` | 执行单笔技师推荐请求的正交分流、互斥裁决、分层护栏与组合连带回切，返回**实际采用的推荐组合与裁决单** | `--request-id`, `--dispatcher`, `--caliber`, `--complication`, `--timestamp`, `--layer-signals`(JSON), `--cascade-bindings`(JSON) | JSON (`status`, `adjudication_status`, `request`, `winner_exp_id`, `adopted_winner_exp_id`, `final_arm`, `recommended_combo`, `adopted_combo`, `final_combo`, `adjudication`, `matrix`, `breaker`, `ledger_entry`, `idempotent_replay`) |
| `adjudication` | 按 `request-id` 取回已入账的原始裁决单；同一笔派单重试只返回该单 | `--request-id`, `--db-path` | JSON (`status`, `request_id`, `adjudication`, `response`, `ledger_entry_id`, `config_version`, `config_hash`) |
| `breaker` | 提交 30 日走时返修遥测批次并评估/触发熔断器 | `--exp-id`, `--rework-rate`, `--baseline-rate`, `--logits` | JSON (`exp_id`, `tripped`, `action`, `free_energy`, `ood_rejected`, `config_hash`) |
| `eval` | 对照组 vs 试验组批量离线评估（含空队列与全负例保护） | `--cohort-file` | JSON (`status`, `cohorts`, `overall_uplift`, `srm_report`) |

## 2. HTTP JSON API 契约

服务监听：`http://<host>:<port>`（容器内默认 `0.0.0.0:8000`，Compose 映射宿主机 `20020`）。

| 方法与路径 | 说明 | 错误处理 |
|---|---|---|
| `GET /healthz` | 服务健康探针，返回 `status`、`config_hash`、`degraded_mode` | — |
| `GET /routes` | 返回全部已注册路由与方法清单 | — |
| `POST /api/v1/route/assign` | 清洗请求、检测半开窗口、正交/互斥仲裁、分层护栏与连带回切，生成**裁决单**并写入哈希链台账；同 `request_id` 重试返回原裁决单 | 缺必填字段或非法时间格式返回 HTTP `400`；提交时配置版本冲突经重试仍失败返回 `409` |
| `POST /api/v1/dispatch/adjudicate` | `/api/v1/route/assign` 的裁决语义别名，请求体与幂等语义完全相同 | 同 `/api/v1/route/assign` |
| `GET /api/v1/dispatch/adjudication?request_id=` | 按派单号取回原始裁决单（含每层去向/依据、组合安全 attestation、最终派单结果与缓存的入口响应） | 缺少 `request_id` 返回 `400`；不存在返回 `404` |
| `POST /api/v1/matrix/arbitrate` | 对候选实验列表执行优先级排序与正交/互斥冲突仲裁 | 空或非法实验条目返回 HTTP `400` |
| `POST /api/v1/monitor/srm` | 执行分桶流量 SRM 卡方检验与 Welford 30 日返修均值方差更新 | 桶计数或比例无效返回 HTTP `400` |
| `POST /api/v1/breaker/evaluate` | 计算 `±500` 平移 Softmax/自由能 OOD 与 30 日返修熔断状态 | `logits` 缺失或非有限数值返回 HTTP `400` |
| `POST /api/v1/registry/transition` | 通过 WAL `BEGIN IMMEDIATE` 乐观锁执行实验发版/熔断/回滚并更新 `config_hash` | 版本冲突返回 HTTP `409`，非法动作返回 `400` |
| `POST /api/v1/eval/uplift` | 计算处理组 vs 对照组日差与返修 uplift，返回异常分桶状态码 | 非法数值返回 HTTP `400` |
| `POST /api/v1/oos/probe` | 执行 OOD 敏感度、顺序置换不变性与 SRM 校准探针 | 非法探针配置返回 HTTP `400` |
| `GET /api/v1/ledger/entries` | 查询哈希链分流/熔断/裁决台账记录与链完整性校验结果 | — |
| `POST /api/v1/ledger/export` | 将哈希链台账通过临时文件 `fsync + os.replace` 原子导出为 JSON 文件 | 导出路径指向已存在目录等非法输入返回 HTTP `400` |

## 3. 核心状态码与不变量

- **分桶范围**：`bucket_id ∈ [0, 10000)` 整数；`control_baseline` 默认兜底桶永远具备可路由性。
- **半开时间窗**：请求时间 `t` 仅在 `start_utc <= t < end_utc` 时命中。
- **数值误差约束**：`±500` 极端 logits 下 `shifted_logsumexp` 与 50 位 `Decimal` 参考值误差 `< 1e-6`。
- **异常分桶状态码**：`OK`、`EMPTY_COHORT`、`ALL_NEGATIVE_BUCKET`、`SRM_ALERT`、`OOD_REJECTED`、`BREAKER_TRIPPED`。
- **哈希链不变量**：除创世记录 `prev_hash == "0" * 64` 外，第 `k` 条台账严格满足 `entry[k].prev_hash == entry[k - 1].entry_hash`。

## 4. 派单裁决单与推荐组合契约（dispatch_adjudicator）

派单入口 `POST /api/v1/route/assign`（以及 CLI `assign`、`WatchCalibPipeline.assign_dispatch`）在原有清洗/分桶/仲裁之后，额外执行一次**组合裁决**，响应中同时给出：

- `recommended_combo`（别名 `adopted_combo` / `combo` / `combination`）：实际采用的推荐组合，每个元素含 `layer_id`、`exp_id`（仲裁命中实验）、`proposed_arm`（桶分配臂）、`adopted_exp_id`、`adopted_arm`（护栏/连带裁决后的最终去向）、`disposition`、`disposition_label`、`reasons`。
- `adjudication`（别名 `adjudication_sheet` / `verdict_sheet` / `dispatch_verdict`）：裁决单全文。`layers[]` 逐行给出每层的 `selected_*` → `adopted_*`、`destination`、`guardrail.checks[]`（风险分、走时偏离、返修率等数值/阈值/是否越线/证据来源）、`basis[]`、`cascade` 依据；`attestations[]` 给出组合安全结论及其绑定层与失效/重算状态；`cascade_plan` 给出 `direct_rollback_layer_ids` / `cascade_rollback_layer_ids` / `kept_layer_ids`；`final_dispatch` 给出最终主派单实验与臂及计数。
- 台账新增事件类型 `DISPATCH_ADJUDICATION`，其 payload 内嵌完整裁决单；`dispatch_adjudications` 表以归一化 `request_id` 为唯一键并与哈希链行在同一 `BEGIN IMMEDIATE` 事务内提交。

### 4.1 分层返修护栏

命中多层时，对仲裁选出的每一层分别检查：

1. **风险分** `risk_score`（默认阈值 `dispatch_adjudication.layer_risk_score_limit = 0.8`，严格大于越线）；请求可通过 `layer_risks` / `layer_signals` / `layer_risk_scores` 等键按 `layer_id` 或 `exp_id` 提供分层信号，缺省时由请求 `risk_logits` 校准概率与返修率置信比确定性合成。
2. **走时偏离** `abs(rate_error_sec_day)`（阈值沿用 `rework_guardrail.rate_error_limit_sec_day = 6.0`）。
3. 可选的分层 30 日返修率绝对上限与相对基线增量（提供 `sample_size/rework_count` 或 `rework_rate` 时生效）。

任一检查越线，该层 `disposition = GUARDRAIL_ROLLBACK`，`adopted_exp_id/adopted_arm` 回到 `control_baseline`。

### 4.2 连带回切（系统决定范围）

- `cascade_bindings`（配置 `configs/watch_exp_policy.json` 的 `dispatch_adjudication.cascade_bindings`，或请求内 `cascade_bindings` / `safety_bindings` / `safety_dependencies` 等）声明只对原组合成立的安全结论及其绑定层集合。
- 绑定内某层被直接护栏回切后，原组合安全 attestation 标记 `INVALIDATED`；系统仅把**仍在该绑定内、未被直接回切**的层置为 `CASCADE_ROLLBACK`，未绑定的可靠层保持 `KEPT`，避免一刀切停掉可靠推荐。
- 若绑定声明 `recompute_after_rollback=true` 且回切后按新组合重算的安全门限仍通过，则该 attestation 为 `RECOMPUTED_PASS`，绑定层保留。
- 组合级 OOD 双门限（Helmholtz 自由能 + 遥测 Z-范数）失败时，全部非兜底层以 `COMBO_OOD_ROLLBACK` 回基线。

### 4.3 并发配置与幂等

- 裁决单在计算时钉住 `config_version` + `config_hash`；提交事务内再次校验持久化配置状态，不一致则抛 `DispatchConfigConflictError`（`StaleVersionError` 子类，HTTP `409`）且**零写入**——尚未入账的旧版组合不生效。流水线捕获后按最新配置重算并重试（上限 `dispatch_adjudication.max_commit_attempts`）。
- 同一归一化 `request_id` 的重试在计算前先查 `dispatch_adjudications`：命中即返回原裁决单与原台账行（响应 `idempotent_replay=true`），不新增任何记录；`GET /api/v1/dispatch/adjudication?request_id=` 与 CLI `adjudication` 子命令返回同一原始单据。
