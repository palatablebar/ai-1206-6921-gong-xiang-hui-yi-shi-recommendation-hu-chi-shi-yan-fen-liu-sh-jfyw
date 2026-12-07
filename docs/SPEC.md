# cowork_meet_ab 数据契约与数学规格

## 1. 请求与分桶契约 (`room_req_router`)
- **输入规范化**：
  - `attendee_count`：经 NFKC 归一与正整数提取，合法区间 `[1, 500]`；越界或非法格式标记 `CAPACITY_OUT_OF_RANGE` / `INVALID_ATTENDEE_COUNT` 并置 `valid=False`。
  - `duration_minutes`：合法区间 `[15, 480]`，非 15 分钟整数倍时对齐至最近 15 分钟粒度并附 `DURATION_ROUNDED_TO_15M`。
  - `projection_mode`：映射至 `none` / `hdmi_screen` / `wireless_cast` / `dual_4k_vc`；当 `video_conf_required=True` 且投影为 `none` 时自动升档至 `dual_4k_vc`。
- **确定性分桶**：
  - `bucket = int.from_bytes(sha256(f"{salt}|{layer_id}|{entity_key}")[:8], "big") % total_buckets`，默认 `total_buckets = 1000`。

## 2. 互斥仲裁与半开时间窗 (`space_mutex_matrix`)
- **优先级排序键**：`(PRIORITY_TIER_RANK[tier], -priority_weight, layer_id, rule_id)`，其中：
  - `EMERGENCY_FREEZE = 0`
  - `MUTEX_DOMAIN_EXCLUSIVE = 1`
  - `ORTHOGONAL_LAYER = 2`
  - `BASELINE_FALLBACK = 3`
- **半开区间约束**：规则生效需满足 `start_epoch_utc <= query_epoch_utc < end_epoch_utc` 且 `bucket_start <= bucket < bucket_end`。同 `(layer_id, mutex_domain)` 内两条规则当且仅当 `max(s1, s2) < min(e1, e2)` 且 `max(b1_start, b2_start) < min(b1_end, b2_end)` 时判定 `TIME_WINDOW_OVERLAP`。

## 3. SRM 卡方检验与 Welford 方差 (`srm_traffic_probe`)
- **Pearson 卡方统计量**：$\chi^2 = \sum_{i=1}^{k} \frac{(O_i - E_i)^2}{E_i}$，其中 $E_i = N \cdot \frac{r_i}{\sum_j r_j}$；自由度 $df = k - 1$，通过正则化上尾不完全 Gamma 函数 $Q(df/2, \chi^2/2)$ 精确求解 $p$ 值。
- **单趟 Welford 更新**：
  - $\delta_n = x_n - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta_n / n$，$M_{2,n} = M_{2,n-1} + \delta_n (x_n - \mu_n)$。
  - 样本标准差 $\sigma = \sqrt{\max(0, M_2 / (n - 1)) + \varepsilon}$，当 $M_2 / (n - 1) \le 10^{-15}$ 时判定 `ZERO_VARIANCE_METRIC` 并安全输出 `z_score = 0.0`。

## 4. 平移 LogSumExp、Wilson 区间与 Helmholtz 自由能 (`room_uplift_eval`, `room_guard_eval`)
- **平移 LogSumExp**：$\text{LSE}(x) = m + \ln\sum_i \exp(x_i - m)$，$m = \max_i x_i$；相对 60 位 `Decimal` 基线最大误差 `< 1e-6`。
- **Wilson 95% 置信区间**：对 `total == 0` 短路返回 `(0.0, 0.0, 0.0)`；零转化对照组输出 `relative_uplift = None` 与 `ZERO_CONVERSION_CONTROL`。
- **Helmholtz 自由能**：$F(x; T) = -T \cdot \text{LSE}(x / T)$，当 $F(x; T) > \tau_{\text{energy}}$ 时标记 `HIGH_FREE_ENERGY_OOD` 并隔离至基线。

## 5. 事务乐观锁与台账快照 (`meet_exp_registry`, `cowork_ab_ledger`)
- **乐观锁**：`BEGIN IMMEDIATE` 下校验 `expected_version == active_version`，失配抛 `StaleRevisionError`（HTTP 409）。
- **哈希链与原子导出**：每条凭证以 `GENESIS_HASH = "0" * 64` 起链计算 `sha256(canonical_json)`；导出经同目录临时文件 `fsync` 后通过 `os.replace` 原子替换目标文件。

## 6. 分流边界、比例归臂、回执与批次粘性 (`shunt_boundary`, `room_req_router`, `router_app`)
- **分流边界（随机化单元）**：边界粒度取值即 `LayerHashSpec.hash_unit`：`requester_id` / `request_id` / `campus_dept` / `campus_id` / `campus_time_cell` / `campus_floor_time_cell` / `campus_room_tier_time_cell` / `batch_key`。时段键按 UTC epoch 对齐到 `time_cell_minutes`（默认 30 分钟）网格，竞争组键为 `campus_id|aligned_cell_iso`（可再叠加 `floor_zone` / `room_size_tier`）。
- **边界选择依据**：
  - 房源竞争约束：`mutex_domain ∈ policy.sharding.contention_domains`（默认 `room_ranking_core`）或 `strategy` 命中 `contention_keywords`，或规则/层覆盖显式 `sharding.contention=true` 的实验，其处理会改变共享房源推荐，**禁止按人分流**（`PERSON_LEVEL_REJECTED_FOR_CONTENTION`），默认边界为 `campus_time_cell`——同园区同一时段的争抢请求整组同臂，消除串组。
  - 可用样本约束：`BoundarySampleInventory` 可由台账历史归臂记录或请求上下文构建，给出各候选粒度的去重簇数；当 `campus_id` 簇数 `< campus_min_clusters`（默认 4）时判定整园区分流 `CAMPUS_MODE_SAMPLE_INADEQUATE`，回落到 `campus_time_cell`（簇数多一个数量级，小流量试验也能凑齐对照）；单元数低于 `min_clusters` 时输出 `SAMPLE_BELOW_THRESHOLD_DEGRADED` 但不阻断分流。非竞争实验（如签到提醒正交层）保持 `requester_id`。
  - 选择优先级：规则 `sharding.boundary_mode` > `policy.sharding.layer_overrides[layer_id]` > 竞争默认 `contention_mode` > 非竞争 `default_mode`；每次决策输出全部候选评估与原因码。
- **按规则比例归臂**：命中规则的桶 `b ∈ [bucket_start, bucket_end)` 后，将规则桶区间按 `expected_split` 权重以最大余数法划分为连续臂槽位 `[arm_slot_start, arm_slot_end)`（覆盖整个门区间，实际比例与配置偏差 ≤ 1 桶），`bucket` 落入哪个槽位即归该臂；空 split 退化为单臂 `control`。同一边界键 + 同一规则版本必然得到同一桶与同一臂。
- **回执**：分流入口（`RoomRoutingOrchestrator.route_meeting_request` / `POST /api/router/receipt` / `POST /api/pipeline/route`）对每个请求出具 `receipt`（`AssignmentReceipt.to_dict()`），含 `receipt_id`、`version_id`、`config_hash`、`experiment_id`、`rule_id`、`arm`/`arm_index`/`arm_ratio`、`bucket`、`boundary` 决策、`arm_assignment`、`ledger_seq_no`/`ledger_entry_id`/`ledger_entry_hash` 与 `version_consistent`（回执哈希版本必须等于台账行 `config_hash`）。
- **台账可查实际归臂**：每条 `ROUTE_ASSIGNMENT` 载荷持久化 `receipt_id`、`arm`、`arm_ratio`、`boundary`（含 `selected_mode`/`entity_key`/候选评估）、`version_id` 与 `layer_boundaries`；`GET /api/ledger/assignments` 与 `orch.query_assignments(...)` 支持按 `experiment_id/arm/request_id/batch_key/version_id/config_hash/layer_id` 过滤，`GET /api/receipts?receipt_id=` 可查回执。
- **同批重试粘性**：请求体的 `batch_key/batch_id/idempotency_key/booking_id/...`（`BATCH_KEY_FIELDS`）、`retry_of*` 引用与稳定 `request_id` 构成粘性查找键；`assignment_sticky` SQLite 表以 `BEGIN IMMEDIATE` 原子认领，首次归臂的完整回执与版本落库。同批重试（即使换新 `request_id`）复用首次 `arm/bucket/version/config_hash`，追加一条 `STICKY_BATCH_REPLAY_OF_SEQ_*` 台账行（盖**原始版本**哈希）并出具带 `sticky_replay=true`、`original_receipt_id` 的重试回执；粘性记录跨进程重启有效。
- **发版并发版本隔离**：每次路由在入口一次性钉住 `active ExperimentRevision`（`version_id + config_hash + policy + layers` 快照），边界配置、哈希规格、臂比例、守卫策略、回执与台账行全部派生自该快照；发版提交只切换 registry head 并广播缓存失效，不改变在途请求所用快照。发版后**新批次**按新版本规则归臂（新 `receipt_id`/新哈希）；旧批次重试仍回放旧版本，回执与台账行永不跨版混用。进程内以 `RLock` 串行化「粘性查询 → 哈希链追加 → 粘性认领」临界区，配合 SQLite 事务保证并发下哈希链完整、回执-台账版本配对一致。
