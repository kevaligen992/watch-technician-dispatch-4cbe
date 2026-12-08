# `watch_calib_ab` 数据契约与接口规范

## 1. CLI 子命令契约

入口：`PYTHONPATH=src python3 -m watch_calib_ab.cli <subcommand> [options]`

| 子命令 | 作用 | 主要参数 | 返回结构 |
|---|---|---|---|
| `demo` | 运行完整正常样本分流、SRM 检测、uplift 评测、OOS 探针与账本导出 | `--db-path`, `--export-path` | JSON (`status`, `config_hash`, `assignments`, `srm`, `uplift`, `oos_probe`, `ledger_export`) |
| `degraded` | 运行脏请求、时间窗重叠、OOD 返修飙升触发熔断及阻塞库路径兜底演示 | `--db-path`, `--export-path` | JSON (`status`, `degraded_store`, `tripped_experiments`, `rejected_ood`, `overlap_warnings`) |
| `assign` | 执行单笔技师推荐请求的正交分流与互斥裁决 | `--request-id`, `--dispatcher`, `--caliber`, `--complication`, `--timestamp` | JSON (`request`, `winner`, `layer_slots`, `ledger_entry`) |
| `breaker` | 提交 30 日走时返修遥测批次并评估/触发熔断器 | `--exp-id`, `--rework-rate`, `--baseline-rate`, `--logits` | JSON (`exp_id`, `tripped`, `action`, `free_energy`, `ood_rejected`, `config_hash`) |
| `eval` | 对照组 vs 试验组批量离线评估（含空队列与全负例保护） | `--cohort-file` | JSON (`status`, `cohorts`, `overall_uplift`, `srm_report`) |

## 2. HTTP JSON API 契约

服务监听：`http://<host>:<port>`（容器内默认 `0.0.0.0:8000`，Compose 映射宿主机 `20020`）。

| 方法与路径 | 说明 | 错误处理 |
|---|---|---|
| `GET /healthz` | 服务健康探针，返回 `status`、`config_hash`、`degraded_mode` | — |
| `GET /routes` | 返回全部已注册路由与方法清单 | — |
| `POST /api/v1/route/assign` | 清洗请求、检测半开窗口并生成正交分流裁决单（写入哈希链台账） | 缺必填字段或非法时间格式返回 HTTP `400` |
| `POST /api/v1/matrix/arbitrate` | 对候选实验列表执行优先级排序与正交/互斥冲突仲裁 | 空或非法实验条目返回 HTTP `400` |
| `POST /api/v1/monitor/srm` | 执行分桶流量 SRM 卡方检验与 Welford 30 日返修均值方差更新 | 桶计数或比例无效返回 HTTP `400` |
| `POST /api/v1/breaker/evaluate` | 计算 `±500` 平移 Softmax/自由能 OOD 与 30 日返修熔断状态 | `logits` 缺失或非有限数值返回 HTTP `400` |
| `POST /api/v1/registry/transition` | 通过 WAL `BEGIN IMMEDIATE` 乐观锁执行实验发版/熔断/回滚并更新 `config_hash` | 版本冲突返回 HTTP `409`，非法动作返回 `400` |
| `POST /api/v1/eval/uplift` | 计算处理组 vs 对照组日差与返修 uplift，返回异常分桶状态码 | 非法数值返回 HTTP `400` |
| `POST /api/v1/oos/probe` | 执行 OOD 敏感度、顺序置换不变性与 SRM 校准探针 | 非法探针配置返回 HTTP `400` |
| `GET /api/v1/ledger/entries` | 查询哈希链分流/熔断台账记录与链完整性校验结果 | — |
| `POST /api/v1/ledger/export` | 将哈希链台账通过临时文件 `fsync + os.replace` 原子导出为 JSON 文件 | 导出路径指向已存在目录等非法输入返回 HTTP `400` |

## 3. 核心状态码与不变量

- **分桶范围**：`bucket_id ∈ [0, 10000)` 整数；`control_baseline` 默认兜底桶永远具备可路由性。
- **半开时间窗**：请求时间 `t` 仅在 `start_utc <= t < end_utc` 时命中。
- **数值误差约束**：`±500` 极端 logits 下 `shifted_logsumexp` 与 50 位 `Decimal` 参考值误差 `< 1e-6`。
- **异常分桶状态码**：`OK`、`EMPTY_COHORT`、`ALL_NEGATIVE_BUCKET`、`SRM_ALERT`、`OOD_REJECTED`、`BREAKER_TRIPPED`。
- **哈希链不变量**：除创世记录 `prev_hash == "0" * 64` 外，第 `k` 条台账严格满足 `entry[k].prev_hash == entry[k - 1].entry_hash`。
