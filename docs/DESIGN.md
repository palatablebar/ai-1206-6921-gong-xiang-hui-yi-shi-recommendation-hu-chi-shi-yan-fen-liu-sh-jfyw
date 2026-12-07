# 共享会议室推荐互斥实验分流与爽约取消率护栏熔断 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向企业行政共享会议室推荐场景的零第三方依赖实验分流、互斥仲裁、爽约率护栏熔断与防篡改台账引擎，基于 SQLite WAL 事务与内存态 `config_hash` 协同机制保证线上策略一致性。
- 目标场景：行政空间运营人员与推荐策略工程师提交共享会议室实验规则、评估预订转化提升、隔离分布外跨区流量，并在爽约率或取消率超限以及流量分配失衡时自动回切基线策略。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `room_req_router` | 会议人数/时长/投屏需求规范化与 SHA-256 盐值正交分桶 | `CLI route` / `POST /api/router/assign` | `src/cowork_meet_ab/room_req_router/service.py` | `tests/test_room_req_router.py` |
| `space_mutex_matrix` | 四档优先级冲突仲裁与半开 UTC 窗口重叠校验 | `POST /api/matrix/arbitrate` | `src/cowork_meet_ab/space_mutex_matrix/service.py` | `tests/test_space_mutex_matrix.py` |
| `srm_traffic_probe` | 卡方 SRM 流量偏差检验与单趟 Welford 爽约率监控 | `CLI srm` / `POST /api/srm/probe` | `src/cowork_meet_ab/srm_traffic_probe/service.py` | `tests/test_srm_traffic_probe.py` |
| `noshow_breaker_gate` | 爽约率/取消率/超时占用率超限自动熔断状态机 | `POST /api/breaker/check` | `src/cowork_meet_ab/noshow_breaker_gate/service.py` | `tests/test_noshow_breaker_gate.py` |
| `room_uplift_eval` | 平移 LogSumExp 转化校准与退化分桶除零防护 | `CLI uplift` / `POST /api/uplift/evaluate` | `src/cowork_meet_ab/room_uplift_eval/service.py` | `tests/test_room_uplift_eval.py` |
| `meet_exp_registry` | SQLite WAL 乐观锁换版、熔断回切与三路缓存失效广播 | `CLI publish` / `POST /api/registry/publish` | `src/cowork_meet_ab/meet_exp_registry/service.py` | `tests/test_meet_exp_registry.py` |
| `cowork_ab_ledger` | SHA-256 哈希链裁决/熔断凭证记录与 `os.replace` 原子导出 | `GET /api/ledger/entries` / `POST /api/ledger/export` | `src/cowork_meet_ab/cowork_ab_ledger/service.py` | `tests/test_cowork_ab_ledger.py` |
| `room_guard_eval` | 温度校准 ECE 计算、Helmholtz 自由能 OOD 拒判与流量隔离 | `CLI eval-guard` / `POST /api/guard/evaluate` | `src/cowork_meet_ab/room_guard_eval/service.py` | `tests/test_room_guard_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同请求命中急停、互斥与正交多条规则 | 按规则列表顺序覆盖导致胜出策略随输入排列漂移 | 按 `(PRIORITY_TIER_RANK, -priority_weight, layer_id, rule_id)` 显式排序仲裁并输出冲突记录 | `src/cowork_meet_ab/space_mutex_matrix/service.py` | `tests/test_space_mutex_matrix.py::TestSpaceMutexMatrix::test_priority_arbitration_invariant_to_rule_order` |
| 混合时区实验窗口与边界贴合或局部重叠 | 闭区间误判交接时刻或漏报跨时区重叠时段 | 统一解析至 UTC Epoch 秒并执行 `[start, end)` 半开判定，同时扫描同域重叠分桶 | `src/cowork_meet_ab/space_mutex_matrix/service.py` | `tests/test_space_mutex_matrix.py::TestSpaceMutexMatrix::test_half_open_utc_boundary_and_overlap_scan` |
| 多方并发提交策略换版或熔断回切 | 过期提交覆盖当前已激活版本或已回切版本 | 在 SQLite WAL `BEGIN IMMEDIATE` 事务中核对 `expected_version == active_version`，不匹配直接回滚并抛出冲突异常 | `src/cowork_meet_ab/meet_exp_registry/service.py` | `tests/test_meet_exp_registry.py::TestMeetExpRegistry::test_optimistic_lock_rejects_stale_version` |
| 候选 Logits 出现 `±500` 量级极端值 | 直接计算指数引发上溢异常或全负下溢 `0/0` | 减去最大值 `peak` 执行平移 `shifted_logsumexp` 与 `shifted_softmax` | `src/cowork_meet_ab/room_uplift_eval/service.py` | `tests/test_room_uplift_eval.py::TestRoomUpliftEval::test_shifted_logsumexp_matches_decimal_oracle` |
| 大常数偏移指标或恒定零方差分桶监控 | 两趟方差出现负值 `NaN` 或标准差分母为零 | 单趟 Welford 在线累计 `M2`，开方内部叠加 `eps` 并对零方差输出 `z_score=0.0` | `src/cowork_meet_ab/srm_traffic_probe/service.py` | `tests/test_srm_traffic_probe.py::TestSrmTrafficProbe::test_welford_large_offset_and_zero_variance` |
| 冷门时段空实验组或零转化/全转化对照组 | 相对提升率或双比例检验抛出除零异常 | 显式识别 `EMPTY_*_ARM`、`ZERO_CONVERSION_CONTROL` 与退化方差态并安全返回 Wilson 区间 | `src/cowork_meet_ab/room_uplift_eval/service.py` | `tests/test_room_uplift_eval.py::TestRoomUpliftEval::test_empty_and_zero_conversion_guards` |
| 跨区访客请求或低证据平坦 Logits 污染实验 | 未校准概率误放行导致实验指标污染与误判 | 温度缩放校准后计算 Helmholtz 自由能并联合园区白名单执行 OOD 拒判与基线隔离 | `src/cowork_meet_ab/room_guard_eval/service.py` | `tests/test_room_guard_eval.py::TestRoomGuardEval::test_helmholtz_free_energy_and_cross_region_isolation` |
| 换版或熔断回切后下游缓存仍保留旧策略 | 请求继续命中失效实验桶或按旧阈值放行 | `meet_exp_registry` 提交新版本后生成 `config_hash` 并广播失效矩阵、熔断器与台账三处缓存 | `src/cowork_meet_ab/meet_exp_registry/service.py` | `tests/test_end_to_end.py::TestEndToEndCoworkMeetAB::test_breaker_rollback_invalidates_downstream_caches` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`registry_head` 与 `exp_revisions` 在 `BEGIN IMMEDIATE` 锁下严格递增 `version_id`，任何成功换版或回切同步更新 `cache_epochs` 并广播新 `config_hash` 至 `space_mutex_matrix`、`noshow_breaker_gate`、`cowork_ab_ledger`。
- **确定性与链式防篡改**：相同 `(salt, layer_id, entity_key)` 在任意运行次序下映射同一分桶槽位；`cowork_ab_ledger` 每条记录基于规范化 JSON 计算 SHA-256 并链接 `prev_hash`，任意篡改均在全链校验时被精确定位。

## 5. 当前范围与运行边界
- 全部核心算法、SQLite WAL 持久化、HTTP JSON API 与 `unittest` 测试套件仅依赖 Python 3.11 标准库，支持离线与跨架构容器（`arm64` / `amd64`）直接运行。
- 当前范围为策略分流裁决、护栏熔断与统计评估引擎，不包含会议室物理门禁硬件联动与实时日历锁房接口。
