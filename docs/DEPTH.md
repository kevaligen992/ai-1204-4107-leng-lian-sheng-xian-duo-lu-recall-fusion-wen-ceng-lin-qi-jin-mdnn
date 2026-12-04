# coldchain_recall_mesh 架构深度与陷阱登记

- 项目名称：`coldchain_recall_mesh`（生鲜冷链多路召回秩融合、温层履约网格拦截与临期禁售联动引擎）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + Python 3.11 标准库 HTTP API，无前端页面）
- 核心业务对象：社区冷链生鲜多路候选流与仓配温层库存
- 核心业务产出：通过温层与临期禁售裁决的可履约生鲜召回集

## 功能模块

| 编号 | 模块名称 | 核心职责 | 核心文件 | 独立测试 |
| --- | --- | --- | --- | --- |
| M1 | `fresh_query_encoder` | 生鲜搜索词典分词、温层偏好与包装规格解析，及点时刻历史 IDF 防未来泄漏编码 | `src/coldchain_recall_mesh/fresh_query_encoder/contracts.py` `src/coldchain_recall_mesh/fresh_query_encoder/pit_idf_encoder.py` `src/coldchain_recall_mesh/fresh_query_encoder/service.py` | `tests/test_fresh_query_encoder.py` |
| M2 | `multi_channel_fusion` | BM25 / 协同过滤 / 热门三路异构分数校准、确定性平局破平、RRF 秩融合与 Log-Sum-Exp 稳定化加权 | `src/coldchain_recall_mesh/multi_channel_fusion/contracts.py` `src/coldchain_recall_mesh/multi_channel_fusion/rrf_calibrator.py` `src/coldchain_recall_mesh/multi_channel_fusion/service.py` | `tests/test_multi_channel_fusion.py` |
| M3 | `temp_zone_validator` | 冷冻/冷藏/常温三温层网格兼容矩阵、在途时效裕度计算与多规则冲突显式优先级晶格仲裁 | `src/coldchain_recall_mesh/temp_zone_validator/contracts.py` `src/coldchain_recall_mesh/temp_zone_validator/thermal_arbiter.py` `src/coldchain_recall_mesh/temp_zone_validator/service.py` | `tests/test_temp_zone_validator.py` |
| M4 | `expiry_embargo_gate` | 基于 SQLite WAL 的批次禁售即时锁定与半开鲜度时间窗 `[mfg_ts, exp_ts)` 及温层临期缓冲门禁 | `src/coldchain_recall_mesh/expiry_embargo_gate/contracts.py` `src/coldchain_recall_mesh/expiry_embargo_gate/freshness_window_gate.py` `src/coldchain_recall_mesh/expiry_embargo_gate/service.py` | `tests/test_expiry_embargo_gate.py` |
| M5 | `depot_capacity_filter` | 前置仓温层槽位负载与冷媒车厢载重过滤，采用 `policy_hash + state_version` 复合键缓存失效机制 | `src/coldchain_recall_mesh/depot_capacity_filter/contracts.py` `src/coldchain_recall_mesh/depot_capacity_filter/slot_capacity_cache.py` `src/coldchain_recall_mesh/depot_capacity_filter/service.py` | `tests/test_depot_capacity_filter.py` |
| M6 | `fulfillment_rank_bridge` | 履约感知后置重排桥接（融合相关性、鲜度裕度、温层安全与仓容余量）与空候选/全过滤安全指标计算；M4 后按 SKU 归并批次 | `src/coldchain_recall_mesh/fulfillment_rank_bridge/contracts.py` `src/coldchain_recall_mesh/fulfillment_rank_bridge/fulfillment_reranker.py` `src/coldchain_recall_mesh/fulfillment_rank_bridge/service.py` `src/coldchain_recall_mesh/fulfillment_rank_bridge/batch_merge.py` | `tests/test_fulfillment_rank_bridge.py` `tests/test_batch_substitute_and_receipt.py` |
| M7 | `recall_drop_ledger` | SQLite WAL 跨阶段漏斗折损归因台账，落盘 M3/M4/M5 拦截原因码、禁售版本校验和与策略哈希 | `src/coldchain_recall_mesh/recall_drop_ledger/contracts.py` `src/coldchain_recall_mesh/recall_drop_ledger/funnel_drop_store.py` `src/coldchain_recall_mesh/recall_drop_ledger/service.py` | `tests/test_recall_drop_ledger.py` |

## 深度登记表

| 陷阱编号 | 陷阱名称 | 工程与算法处理策略 | 实现位置 | 回归测试锚点 |
| --- | --- | --- | --- | --- |
| TRAP-19 | 多规则冲突优先级仲裁 | 采用显式优先级晶格 `RULE_PRIORITY_LATTICE` 与动作安全序 `BLOCK > ALLOW_WITH_INSULATION > ALLOW`，确保仲裁与规则注册顺序无关 | `src/coldchain_recall_mesh/temp_zone_validator/thermal_arbiter.py:136` | `tests/test_temp_zone_validator.py::TestTempZoneValidator::test_multi_rule_conflict_priority_is_order_invariant_trap_19` |
| TRAP-23 | 半开时间窗 `[mfg, exp)` 边界裁决 | 严格按左闭右开 `[mfg_ts, exp_ts)` 校验：`now_ts < mfg_ts` 判预售未启，`now_ts >= exp_ts`（含精确等于）判过期，再扣除温层临期缓冲带 | `src/coldchain_recall_mesh/expiry_embargo_gate/freshness_window_gate.py:30` | `tests/test_expiry_embargo_gate.py::TestExpiryEmbargoGate::test_half_open_window_rejects_exact_expiry_and_pre_mfg_trap_23` |
| TRAP-31 | Log-Sum-Exp 极端分数数值稳定 | 在通道注意力与概率归一化前平移最大 logit 锚点，避免 ±420 极端通道分数引发 `math.exp` 上溢或下溢除零 | `src/coldchain_recall_mesh/multi_channel_fusion/rrf_calibrator.py:18` | `tests/test_multi_channel_fusion.py::TestMultiChannelFusion::test_log_sum_exp_handles_extreme_channel_logits_without_overflow_trap_31` |
| TRAP-42 | 点时刻历史统计防未来泄漏 | 仅纳入 `doc.indexed_at <= request.as_of_ts` 的语料快照构建 IDF 表，严格排除未来入库商品对当前查询词权的反向污染 | `src/coldchain_recall_mesh/fresh_query_encoder/pit_idf_encoder.py:167` | `tests/test_fresh_query_encoder.py::TestFreshQueryEncoder::test_pit_idf_excludes_future_documents_trap_42` |
| TRAP-43 | 空候选与零可履约安全指标 | 当召回输入为空或全部候选被三道门禁拦截时，跳过除零分母并返回确定性 `0.0` 有限指标与 `zero_fulfillable=True` 退化标记 | `src/coldchain_recall_mesh/fulfillment_rank_bridge/fulfillment_reranker.py:29` | `tests/test_fulfillment_rank_bridge.py::TestFulfillmentRankBridge::test_all_filtered_zero_fulfillable_returns_safe_metrics_trap_43` |
| TRAP-50 | 异构多路分数校准与 RRF 秩融合 | 对 BM25、协同余弦与热门 logit 在通道内独立排序与 Z-Score/LSE 校准，再经 RRF 倒数秩融合，消除跨路量纲支配 | `src/coldchain_recall_mesh/multi_channel_fusion/rrf_calibrator.py:50` | `tests/test_multi_channel_fusion.py::TestMultiChannelFusion::test_heterogeneous_scale_rrf_prevents_large_logit_domination_trap_50` |
| TRAP-54 | 策略哈希与版本复合键缓存失效 | 以 `(depot_id, temp_zone, policy_hash, state_version)` 为容量缓存键，策略变更或 SQLite 槽位更新时立即失效旧缓存条目 | `src/coldchain_recall_mesh/depot_capacity_filter/slot_capacity_cache.py:31` | `tests/test_depot_capacity_filter.py::TestDepotCapacityFilter::test_policy_hash_change_invalidates_stale_cache_immediately_trap_54` |
| TRAP-61 | 同仓同 SKU 临期旧批与新鲜替补批的归并时点 | 融合秩按 SKU 稳定；M4 按**批次**裁决，M4 之后、M5 之前按 SKU 归并唯一代表批次（鲜度最优），旧批被禁时替补批仍可履约，归并依据逐 SKU 写入 `batch_merge_diagnostics` | `src/coldchain_recall_mesh/fulfillment_rank_bridge/batch_merge.py:64` | `tests/test_batch_substitute_and_receipt.py::TestBatchSubstituteAndConsistency::test_near_expiry_old_lot_blocked_but_fresh_substitute_still_fulfillable` |
| TRAP-62 | 禁售变更与召回并发提交的单一生效状态 | 召回入口在同一连接同一读事务内读取生效禁售集与校验和，M4 严格按该 `EmbargoStateSnapshot` 裁决，杜绝“一半按旧单放行” | `src/coldchain_recall_mesh/core/mesh_state_db.py:272` | `tests/test_batch_substitute_and_receipt.py::TestBatchSubstituteAndConsistency::test_published_embargo_uses_single_effective_state_for_whole_request` |
| TRAP-63 | 召回重试幂等与拦截记录去重 | 以 `request_id` 为回执主键，`INSERT ... ON CONFLICT DO NOTHING` 后回读先到者回执；重试复用回执并返回 `idempotent_reuse=true`，不新增台账记录；同键不同内容拒绝复用 | `src/coldchain_recall_mesh/fulfillment_rank_bridge/service.py:126` | `tests/test_batch_substitute_and_receipt.py::TestBatchSubstituteAndConsistency::test_retry_same_request_id_reuses_receipt_without_new_ledger_records` |

## 模块依赖有向无环图（DAG）

- `M1 fresh_query_encoder`：无跨模块依赖
- `M2 multi_channel_fusion` -> `M1.contracts`
- `M3 temp_zone_validator` -> `M2.contracts`
- `M4 expiry_embargo_gate` -> `M2.contracts`、`core.mesh_state_db`
- `M5 depot_capacity_filter` -> `M2.contracts`、`core.mesh_state_db`
- `M7 recall_drop_ledger` -> `M3.contracts`、`M4.contracts`、`M5.contracts`、`core.mesh_state_db`
- `M6 fulfillment_rank_bridge` -> `M1..M5` 及 `M7` 的公开 `contracts` / `service` 门面
