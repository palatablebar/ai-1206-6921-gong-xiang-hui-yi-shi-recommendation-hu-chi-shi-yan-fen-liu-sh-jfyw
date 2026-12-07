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
