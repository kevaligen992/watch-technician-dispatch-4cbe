> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 机械腕表走时保养技师推荐正交分流与返修熔断引擎 (`watch_calib_ab`)

面向钟表售后派单员的机械腕表机芯保养技师推荐 A/B 正交实验分流与 30 日走时返修自动熔断引擎。项目基于 **Python 3.11 纯标准库**构建，零第三方运行时依赖，原生兼容 Apple Silicon (`linux/arm64`) 与 `linux/amd64` 容器环境。

## 核心能力

1. **请求清洗与确定性正交分流 (`watch_req_router`)**
   - 清洗派单文本中的 BOM、零宽字符、全角数字与异常空白，解析机芯型号（如 `ETA-2824-2`、`Cal.3235`、`Cal.7750`、`Cal.89`）、复杂功能等级（三针日历 / 计时 / 陀飞轮 / 万年历 / 三问）与目标日差精度等级（COSC / 常规 / 收藏级）。
   - 统一 `Z` 与 `+08:00` 等时区至 UTC 秒级时间戳，按半开区间 `[start_utc, end_utc)` 校验实验窗口并发出窗口重叠告警。
   - 基于层专属盐值（`layer_salt`）与 `SHA-256` 哈希映射执行 `[0, 10000)` 确定性分桶。
2. **正交与互斥实验层优先级仲裁 (`caliber_ortho_matrix`)**
   - 区分正交域（如技师排序策略层、工时预估展示层）与互斥域（如高复杂机芯大师专派域、计时擒纵专修域），按显式优先级 `(priority_rank, -layer_weight, exp_id)` 仲裁，消除候选列表输入顺序对裁决结果的影响，并维护基于 `config_hash` 的仲裁缓存。
3. **SRM 流量比例监测与 Welford 返修统计 (`timing_srm_monitor`)**
   - 使用 Pearson 卡方检验检测分桶样本量偏离期望配比（SRM 告警阈值与 `p_value` 近似计算）。
   - 使用单趟 Welford 在线算法累计 30 日返修率与走时日差（支持 `1e5` 高基线偏移及零方差常数队列，将 `eps` 置于 `sqrt(variance + eps)` 内部避免相消负方差与 `NaN`）。
4. **走时返修熔断器与 OOD 拒判 (`rework_cap_breaker`)**
   - 当试验组 30 日返修率相对基线或硬上限触发越界时，自动熔断并回切至 `control_baseline`。
   - 对派单风险 logits 执行 `±500` 平移稳定 `LogSumExp` / `Softmax` 计算、温度缩放校准及 Helmholtz 自由能 + 遥测 Z-范数双门限分布外（OOD）拒判，并按 `config_hash` 缓存风险裁决。
5. **处理组提升评估 (`horology_uplift_eval`)**
   - 计算走时日差改善量、30 日返修率差值、Welch Z 统计量与校准误差（ECE / Brier），显式隔离 `EMPTY_COHORT` 与 `ALL_NEGATIVE_BUCKET` 异常分桶，防止除零或虚高 uplift。
6. **WAL 乐观锁实验注册中心 (`watch_exp_registry`)**
   - 通过 SQLite WAL 模式 `BEGIN IMMEDIATE` 事务校验 `expected_version` 执行实验发布、熔断回切与人工回滚；若数据库父目录遇到阻塞普通文件则自动降级至可写兜底库。
   - 每次状态变更生成新 `config_hash`，同步失效 `caliber_ortho_matrix`、`rework_cap_breaker` 与 `caliber_ab_ledger` 的下游缓存。
7. **SHA-256 哈希链分流台账 (`caliber_ab_ledger`)**
   - 记录不可篡改的分流裁决单与熔断凭证（`prev_hash` 链式校验），支持通过临时文件 `flush + os.fsync + os.replace` 原子导出 JSON 审计快照。
8. **分布外敏感度与 SRM 校准探针 (`horology_oos_probe`)**
   - 检测高风险稀缺机芯 OOD 请求敏感度、多顺序排列分流一致性与 SRM 校准偏差。
9. **派单裁决单与推荐组合护栏 (`dispatch_adjudicator`)**
   - 派单入口返回**实际采用的推荐组合**（每层仲裁命中的实验/桶臂 → 护栏与连带裁决后的最终实验/臂），并产出可逐行核对的**裁决单**：每层去向（保留 / 本层护栏回基线 / 连带回切 / 组合 OOD 回退 / 基线兜底）、风险分与走时偏离等依据数值与阈值、组合安全 attestation、最终派单结果。
   - 命中多层时按各层 `risk_score` 与 `rate_error_sec_day`（及可选分层返修率）检查返修护栏，越线层回到 `control_baseline`。
   - 对“仅对原组合成立”的安全结论维护组合绑定关系：异常层回切使原结论失效时，由系统按绑定关系**精确连带回切**相关层，未绑定的可靠推荐保留；绑定可声明回切后重算，重算通过则不连带。
   - 裁决单与哈希链台账行在同一 `BEGIN IMMEDIATE` 事务提交，提交时校验钉住的 `config_version/config_hash`：派单中途并发更新配置时，尚未入账的旧版组合直接拒绝并按新配置重算；同一 `request_id` 重试返回原裁决单、不新增记录（`GET /api/v1/dispatch/adjudication?request_id=`、CLI `adjudication`）。

## 快速运行

### 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 子命令

```bash
PYTHONPATH=src python3 -m watch_calib_ab.cli demo
PYTHONPATH=src python3 -m watch_calib_ab.cli degraded
PYTHONPATH=src python3 -m watch_calib_ab.cli assign --request-id REQ-2026-01 --dispatcher DISP-SH-09 --caliber "Ｃａｌ．３２３５" --complication three_hand_date
# 多层命中 + 分层风险护栏 + 组合连带回切（layer-signals / cascade-bindings 均为 JSON）
PYTHONPATH=src python3 -m watch_calib_ab.cli assign --request-id REQ-2026-02 --dispatcher DISP-BJ-04 \
  --caliber "ETA-7750 Valjoux" --complication chronograph \
  --layer-signals '{"layer_sla_penalty_ortho":{"risk_score":0.97,"rate_error_sec_day":2.0}}' \
  --cascade-bindings '[{"binding_id":"ranker_sla_joint","layer_ids":["layer_ranker_ortho","layer_sla_penalty_ortho"]}]'
# 重试同一 request-id 只会返回原裁决单；也可单独取回
PYTHONPATH=src python3 -m watch_calib_ab.cli adjudication --request-id REQ-2026-02
PYTHONPATH=src python3 -m watch_calib_ab.cli breaker --exp-id exp_master_rank_v2 --rework-rate 0.145 --baseline-rate 0.032
PYTHONPATH=src python3 -m watch_calib_ab.cli eval --cohort-file sample_data/horology_eval_scenarios.json
```

### 启动 HTTP API 服务（默认容器端口 8000，Compose 映射 `20020:8000`）

```bash
PYTHONPATH=src python3 -m watch_calib_ab.server --host 0.0.0.0 --port 8000
```

或使用 Docker Compose 一键启停：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:20020/healthz
curl -s http://127.0.0.1:20020/routes
docker compose down --remove-orphans
```
