# `watch_calib_ab` 系统架构与工程设计

## 1. 业务背景与目标

机械腕表售后服务中心在派单高峰期需要把不同机芯型号与复杂功能保养工单分配给具备相应资质的制表师。算法团队在线上运行多组技师推荐实验（召回权重、工时惩罚、大师专派等），同时必须守住 30 日走时返修率护栏。一旦某试验桶 30 日返修率超过控制基线允许的增量或绝对上限，系统需立即将受影响机芯流量熔断回切至 `control_baseline`，并保留完整的哈希链审计凭证。

## 2. 八子包严格有向无环图（DAG）

所有业务逻辑拆分为 8 个物理隔离的领域子包，跨包调用仅通过 `__init__.py`、`contracts.py` 与 `service.py` 公开接口完成：

```text
watch_req_router ───────────────────────┐
       │                                │
       ▼                                │
caliber_ortho_matrix                    │
       │                                │
       ├──────────────┐                 │
       ▼              ▼                 ▼
timing_srm_monitor ──▶ rework_cap_breaker ──▶ caliber_ab_ledger
       │                     │                  ▲
       ▼                     ▼                  │
horology_uplift_eval ◀───────┘                  │
       ▲                                        │
       │                                        │
horology_oos_probe                              │
                                                │
watch_exp_registry ─────────────────────────────┘
   (变更 config_hash 时同步失效 matrix / breaker / ledger 缓存)
```

顶层支撑文件职责：
- `exp_wal_store.py`：SQLite WAL 存储引擎，封装 `BEGIN IMMEDIATE` 版本锁、退化路径兜底、实验状态与审计流水持久化。
- `pipeline.py`：串联 8 个子包的业务编排器，提供完整派单分流、遥测熔断检测、效果评估、OOS 探针与账本导出能力。
- `cli.py`：`argparse` 命令行入口（`demo` / `degraded` / `assign` / `breaker` / `eval`）。
- `server.py`：`ThreadingHTTPServer` + `BaseHTTPRequestHandler` JSON API 服务。

## 3. 核心数值与并发保障

### 3.1 确定性盐值分流与半开实验窗
- 每个正交实验层拥有独立 `layer_salt`，通过 `SHA-256(f"{layer_salt}:{routing_key}")` 取前 8 字节无符号整数对 `10000` 取模，保证同层请求可复现且跨层相互正交。
- 实验生效窗口解析 ISO-8601 字符串中的 `Z` 与 `±HH:MM` 时区偏移并归约为 UTC 整数秒，采用半开区间 `[start_utc, end_utc)` 判断生效状态，避免边界双命中；同时扫描同互斥域窗口两两重叠并输出重叠报告。

### 3.2 订单顺序无关的冲突仲裁与 `config_hash` 缓存
- 互斥实验层按照 `(priority_rank, -layer_weight, exp_id)` 固定全序排序，保证无论外部请求按何种顺序列出候选实验，胜出实验与被抑制实验完全一致。
- 仲裁缓存、熔断风险缓存及台账摘要缓存均以 `config_hash` 为前置键组成部分；`watch_exp_registry` 执行发版、熔断或回滚后更新 `config_hash`，并显式向上述三个模块广播缓存失效。

### 3.3 单趟 Welford 与高精度 LogSumExp / OOD 拒判
- 30 日返修率及日差漂移样本常带有 `1e5` 量级时间戳或累计摆幅基准偏移，且部分冷门机芯队列方差为零。采用单趟 Welford 更新 `mean` 与 `M2`，并在 `sqrt(variance + eps)` 内部加入 `1e-12`，防止相消负方差与 `NaN`。
- 风险 logits 在 `±500` 极端区间先减去局部最大 logit 后执行 `exp` 与求和；自由能 `E(x) = -T * logsumexp(logits / T)` 与遥测 Z-范数共同构成 OOD 门限，当请求落入分布外区间时拒绝分配激进试验组并强制回退 `control_baseline`。

### 3.4 WAL 乐观锁与原子账本导出
- `watch_exp_registry` 在写入 SQLite 时强制使用 `BEGIN IMMEDIATE` 校验 `expected_version == current_version`；陈旧版本提交直接返回版本冲突拒绝，避免并发回滚覆盖。
- 若预设数据库父路径被非目录阻塞文件占据或无写权限，`exp_wal_store` 自动切换至可写临时兜底库并在状态载荷中标记 `degraded_mode=True`。
- `caliber_ab_ledger` 写入台账时计算 `SHA-256(prev_hash + canonical_payload)` 串联校验和，导出 JSON 时先写同目录临时文件、执行 `flush()` 与 `os.fsync()`，再通过 `os.replace()` 原子替换目标文件。

### 3.5 派单裁决组合、分层护栏与幂等入账（`dispatch_adjudicator`）

- `dispatch_adjudicator` 子包在仲裁矩阵之上产出 `DispatchAdjudication` 裁决单：逐行记录每个命中层的仲裁实验/桶臂、护栏数值依据（风险分、走时日差、分层返修率）、处置去向（`KEPT` / `GUARDRAIL_ROLLBACK` / `CASCADE_ROLLBACK` / `COMBO_OOD_ROLLBACK` / `BASELINE_FALLBACK`）与最终派单结果；响应以 `recommended_combo` 给出实际采用的组合，并以 `adjudication` 全文供审计。
- 分层护栏阈值集中在 `configs/watch_exp_policy.json` 的 `dispatch_adjudication`（风险分上限 `0.8`、走时偏离上限复用 `rework_guardrail.rate_error_limit_sec_day=6.0`）；请求可携带 `layer_risks` 等分层信号与 `cascade_bindings` 组合安全绑定，缺省信号由请求 logits 校准概率与返修率确定性合成，保证无额外输入时结果可复现。
- 连带回切采用“组合安全 attestation + 绑定图”模型：直接越线层先回基线；仅当某绑定内的层被回切、原组合结论失效且不可重算通过时，才把绑定内其余层标记 `CASCADE_ROLLBACK`；未绑定层与重算通过的绑定层保持推荐，避免扩大回切面。
- 裁决单经 `HorologyExpWalStore.commit_dispatch_adjudication` 在单个 `BEGIN IMMEDIATE` 事务内完成“按归一化 `request_id` 幂等查重 → 校验钉住的 `(version, config_hash)` → 追加哈希链 `DISPATCH_ADJUDICATION` 行 → 写 `dispatch_adjudications` 索引表”。配置在计算后、提交前变更时抛 `DispatchConfigConflictError`（`StaleVersionError` 子类）且零写入，`WatchCalibPipeline` 捕获后按最新配置重算；重试命中已有裁决时直接回放缓存的入口响应，不新增台账记录。
