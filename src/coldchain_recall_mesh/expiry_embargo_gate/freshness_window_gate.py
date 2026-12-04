"""半开保质期时间窗 [mfg, exp) 校验（TRAP-23）与批次禁售锁定算法。"""

from __future__ import annotations

from coldchain_recall_mesh.expiry_embargo_gate.contracts import (
    BatchLotRecord,
    EmbargoDirective,
    FreshnessVerdict,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate

DEFAULT_NEAR_EXPIRY_BUFFERS: dict[str, int] = {
    "frozen": 21600,   # 6 小时
    "chilled": 14400,  # 4 小时
    "ambient": 7200,   # 2 小时
}


def is_embargo_effective(directive: EmbargoDirective, now_ts: int) -> bool:
    """判定一条批次禁售指令在当前时刻是否有效（同样遵守半开生效窗口 [issued_at, expires_at)）。"""
    if not directive.active:
        return False
    if now_ts < directive.issued_at:
        return False
    if directive.expires_at is not None and now_ts >= directive.expires_at:
        return False
    return True


def evaluate_half_open_freshness(
    lot: BatchLotRecord,
    now_ts: int,
    near_expiry_buffer_sec: int,
) -> tuple[bool, str, int, float]:
    """基于半开鲜度时间窗 [mfg_ts, exp_ts) 判定批次是否可售（TRAP-23）。

    关键边界语义：
    - `lot.exp_ts <= lot.mfg_ts`：非法空窗，直接拒绝；
    - `now_ts < lot.mfg_ts`：尚未到达生产起售时刻（预售/时钟超前），拒绝；
    - `now_ts >= lot.exp_ts`：已到达或超过到期边界（右开端点不可售），拒绝；
    - `exp_ts - now_ts <= near_expiry_buffer_sec`：落入温层临期禁售缓冲带，拒绝；
    - 其余情况返回 `(True, "FRESHNESS_OK", remaining, freshness_ratio)`。
    """
    shelf_span = lot.exp_ts - lot.mfg_ts
    if shelf_span <= 0:
        return False, "INVALID_SHELF_WINDOW", 0, 0.0

    if now_ts < lot.mfg_ts:
        return False, "PRE_MFG_NOT_RELEASED", lot.exp_ts - now_ts, 0.0

    # 半开区间 [mfg_ts, exp_ts)：now_ts == exp_ts 严格属于已过期边界
    if now_ts >= lot.exp_ts:
        return False, "EXPIRED_BOUNDARY", lot.exp_ts - now_ts, 0.0

    remaining = lot.exp_ts - now_ts
    effective_buffer = max(0, int(near_expiry_buffer_sec))
    if remaining <= effective_buffer:
        ratio = max(0.0, min(1.0, remaining / float(shelf_span)))
        return False, "NEAR_EXPIRY_BUFFER", remaining, ratio

    usable_span = max(1, shelf_span - effective_buffer)
    freshness_ratio = max(0.0, min(1.0, (remaining - effective_buffer) / float(usable_span)))
    return True, "FRESHNESS_OK", remaining, freshness_ratio


def evaluate_candidate_expiry_and_embargo(
    candidate: FusedCandidate,
    lot_registry: dict[str, BatchLotRecord],
    active_embargoes_by_lot: dict[str, EmbargoDirective],
    active_embargoes_by_sku: dict[str, list[EmbargoDirective]],
    now_ts: int,
    embargo_checksum: str,
    buffer_by_zone: dict[str, int] | None = None,
) -> FreshnessVerdict:
    """结合批次召回禁售锁与半开保质期窗口裁决单个生鲜候选。"""
    buffers = buffer_by_zone or DEFAULT_NEAR_EXPIRY_BUFFERS

    # 1. 优先命中精确批次号禁售指令
    lot_directive = active_embargoes_by_lot.get(candidate.lot_id)
    if lot_directive is not None and is_embargo_effective(lot_directive, now_ts):
        return FreshnessVerdict(
            sku_id=candidate.sku_id,
            lot_id=candidate.lot_id,
            depot_id=candidate.depot_id,
            passed=False,
            reason_code=lot_directive.reason_code or "BATCH_EMBARGO_LOCK",
            remaining_seconds=0,
            freshness_ratio=0.0,
            embargo_matched=True,
            embargo_checksum=embargo_checksum,
        )

    # 2. 次优命中通配整 SKU 紧急封禁（lot_id == "*"）
    for sku_dir in active_embargoes_by_sku.get(candidate.sku_id, ()):
        if sku_dir.lot_id == "*" and is_embargo_effective(sku_dir, now_ts):
            return FreshnessVerdict(
                sku_id=candidate.sku_id,
                lot_id=candidate.lot_id,
                depot_id=candidate.depot_id,
                passed=False,
                reason_code=sku_dir.reason_code or "SKU_GLOBAL_EMBARGO_LOCK",
                remaining_seconds=0,
                freshness_ratio=0.0,
                embargo_matched=True,
                embargo_checksum=embargo_checksum,
            )

    # 3. 校验批次记录与半开保质期窗口 [mfg_ts, exp_ts)
    lot = lot_registry.get(candidate.lot_id)
    if lot is None:
        return FreshnessVerdict(
            sku_id=candidate.sku_id,
            lot_id=candidate.lot_id,
            depot_id=candidate.depot_id,
            passed=False,
            reason_code="LOT_METADATA_MISSING",
            remaining_seconds=0,
            freshness_ratio=0.0,
            embargo_matched=False,
            embargo_checksum=embargo_checksum,
        )

    zone_key = lot.temp_zone.lower()
    buffer_sec = int(buffers.get(zone_key, DEFAULT_NEAR_EXPIRY_BUFFERS.get(zone_key, 7200)))
    ok, reason_code, remaining, ratio = evaluate_half_open_freshness(
        lot=lot,
        now_ts=now_ts,
        near_expiry_buffer_sec=buffer_sec,
    )
    return FreshnessVerdict(
        sku_id=candidate.sku_id,
        lot_id=candidate.lot_id,
        depot_id=candidate.depot_id,
        passed=ok,
        reason_code=reason_code,
        remaining_seconds=remaining,
        freshness_ratio=ratio,
        embargo_matched=False,
        embargo_checksum=embargo_checksum,
    )
