# coldchain_recall_mesh 契约与接口规范

## 1. 数据与持久化契约

本系统全部持久化状态存储在单个 SQLite WAL 数据库（`PRAGMA journal_mode=WAL`）中，包含 5 张核心表：

1. `lot_embargoes`：批次禁售指令表（主键 `lot_id`，索引 `(sku_id, active)`），用于 M4 临期/质检即时锁定，并按生效集计算 SHA-256 前 16 位 `embargo_checksum`。
2. `depot_zone_slots`：前置仓温层槽位与冷媒车厢负载表（复合主键 `(depot_id, temp_zone)`），每次更新自动递增 `state_version` 并触发 M5 策略版本化缓存失效。
3. `funnel_drop_ledger`：跨 M3/M4/M5 三阶段召回折损归因台账，记录 `request_id`、`sku_id`、`lot_id`、`depot_id`、`stage_name`、`reason_code`、`detail_json`、`embargo_checksum`、`policy_hash`、`recorded_at`。
4. `recall_receipts`：可履约回执表（主键 `request_id`），存储请求指纹、响应 JSON、回执摘要、生效禁售校验和与策略哈希，用于同一请求重试幂等。
5. `mesh_meta`：全局版本元数据键值表。

### 1.1 批次归并与单一生效状态契约

- **归并时点**：同一 SKU 同仓的临期旧批与新鲜替补批，先在 M3 保持 SKU 级融合秩，M4 **逐批**裁决禁售与半开保质期；M4 之后、M5 之前按 SKU 归并出唯一代表批次。归并中点常量为 `after_expiry_embargo_gate_before_depot_capacity_filter`。
- **替补选择规则**：`max_freshness_ratio__then_max_remaining_seconds__then_lot_id_asc`，结果确定性且与输入顺序无关。
- **裁定依据**：`/api/recall` 响应新增 `batch_merge_diagnostics`，逐 SKU 记录 `selected_lot_id`、`merged_lot_ids`（被归并的通过批次）、`blocked_lot_ids`（被拦截批次）与 `rationale`（`SUBSTITUTE_RECOVERED` / `MERGED_AFTER_BATCH_GATE` / `SINGLE_PASSING_LOT` / `ALL_LOTS_BLOCKED_BY_BATCH_GATE`）。
- **单一生效状态**：每次召回在入口读取一份生效禁售快照（清单与 `embargo_checksum` 同连接同读事务），整条漏斗按该快照裁决。M4 `evaluate_candidates` 支持传入 `embargo_snapshot`，未传入时也在内部一次性读取一致快照，避免“读列表”与“算校验和”分属不同事务的竞态。
- **回执幂等**：`request_id` 为回执幂等键；首次请求落库回执，重试直接复用且返回 `receipt.idempotent_reuse=true`，不重新执行门禁也不新增台账拦截记录。同一 `request_id` 携带不同请求内容（指纹不一致）时拒绝返回错配回执。
- **回执内容**：`receipt` 含 `status`（`FULFILLABLE` / `ZERO_FULFILLABLE`）、`embargo_checksum`、`policy_hash`、`fulfillable_lot_ids` 与 `receipt_digest`（对“生效校验和 + 策略哈希 + 可履约批次集”的确定性摘要）。

## 2. 拦截原因码字典

| 阶段模块 | 原因码 | 业务含义 |
| --- | --- | --- |
| `temp_zone_validator` | `THERMAL_ZONE_UNSUPPORTED` | 前置仓无对应温层设施且无法降级保温履约（如冻品落入常温仓） |
| `temp_zone_validator` | `THERMAL_TRANSIT_TIMEOUT` | 预估配送在途时长超过该温层安全时限 |
| `temp_zone_validator` | `THERMAL_HAZARD_CONFLICT_BLOCK` / `THERMAL_SUMMER_SURGE_BLOCK` | 多规则冲突仲裁中高优先级安全锁定胜出 |
| `expiry_embargo_gate` | `BATCH_EMBARGO_LOCK` / `SKU_GLOBAL_EMBARGO_LOCK` | 命中 SQLite WAL 实时生效的批次或全 SKU 禁售指令 |
| `expiry_embargo_gate` | `EXPIRED_BOUNDARY` | 命中半开区间 `[mfg_ts, exp_ts)` 的右开到期边界（`now_ts >= exp_ts`） |
| `expiry_embargo_gate` | `PRE_MFG_NOT_RELEASED` | 当前时刻早于批次起售时刻（`now_ts < mfg_ts`） |
| `expiry_embargo_gate` | `NEAR_EXPIRY_BUFFER` | 剩余保质期落入对应温层临期禁售缓冲带内 |
| `depot_capacity_filter` | `DEPOT_SLOT_FULL` | 前置仓温层扣除保留底线后无剩余槽位 |
| `depot_capacity_filter` | `VEHICLE_COLD_CAP` | 单品及附带冰袋配重超过配送车厢剩余冷媒载重额度 |
| `depot_capacity_filter` | `SUMMER_COLD_SURGE_LIMIT` | 高温高峰策略下冻品应急槽位不足触发限流 |

## 3. HTTP API 契约

- `GET /healthz`：返回服务状态、`journal_mode`、当前 `embargo_checksum` 与 `policy_hash`。
- `GET /routes`：返回全部已注册接口清单。
- `POST /api/recall`：输入查询文本、`as_of_ts`、`depot_id`、`top_k` 与可选 `raw_candidates`，返回编码特征、融合诊断、批次归并诊断、最终可履约排序列表、安全质量指标、可履约回执与本次请求漏斗折损归因快照。同一 `request_id` 重试默认复用既有回执（可用 `replay_cached_receipt=false` 强制执行）。
- `GET /api/recall/receipt`：按 `request_id` 查询已落库的幂等可履约回执（含请求指纹、回执摘要、生效校验和与策略哈希）。
- `GET /api/embargo`：返回当前 SQLite WAL 中全部生效禁售指令及版本校验和。
- `POST /api/embargo`：支持 `action=publish`（发布/更新批次禁售）与 `action=lift`（解除禁售），落盘后立刻影响后续 `/api/recall`。
- `GET /api/depot/status`：按可选 `depot_id` 返回各温层槽位、冷媒余量、当前 `policy_hash` 及缓存统计。
- `POST /api/depot/status`：更新前置仓温层槽位负载与/或替换 `vehicle_policy`，立即刷新 `state_version` / `policy_hash` 并失效旧缓存。
- `GET /api/ledger`：按 `request_id`、`stage_name`、`reason_code`、`depot_id`、`sku_id`、`limit` 查询折损明细，并附带全库聚合摘要与校验和一致性检查。

## 4. CLI 子命令规范

- `python3 -m coldchain_recall_mesh.cli demo`：运行正常冷链召回并串联发布批次禁售与仓容变更，对比变更前后可履约集与台账。
- `python3 -m coldchain_recall_mesh.cli degraded`：运行极端 logit（±420）、临界过期与满载退化压力样例。
- `python3 -m coldchain_recall_mesh.cli embargo`：管理批次禁售指令（`--list` / `--lift` / 发布）。
- `python3 -m coldchain_recall_mesh.cli recall`：对指定 SQLite WAL 库执行单次冷链召回。
- `python3 -m coldchain_recall_mesh.cli depot-load`：查看或更新前置仓温层槽位与冷媒载重。
- `python3 -m coldchain_recall_mesh.cli ledger`：检索并核验跨阶段漏斗折损归因台账。
