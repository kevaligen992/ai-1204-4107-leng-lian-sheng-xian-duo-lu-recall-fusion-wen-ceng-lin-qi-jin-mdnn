"""同仓同一生鲜品多批次归并时点裁定与确定性替补选择。

业务约束：
- 同一 SKU 同仓会同时出现“临期旧批”与“新鲜替补批”；
- 旧批被禁售后，新鲜替补批仍必须可履约；
- 按商品（SKU）合并能稳住融合秩，但若在禁售裁决前合并，旧批被禁会让整 SKU
  （连同新鲜替补批）一起消失；
- 按批保留能保住替补批，却会打散融合秩。

因此归并时点严格定在 **M4 按批禁售/保质期裁决之后、M5 仓容过滤之前**：
先按批裁决，再在通过门禁的批次中为每个 SKU 选出一个代表批次，融合秩（SKU 级）
保持不变。被归并的其它通过批次在诊断中登记为“替补/合并”，被禁售的批次登记为
“拦截”，使裁定过程可审计、可解释。
"""

from __future__ import annotations

from dataclasses import replace

from coldchain_recall_mesh.expiry_embargo_gate.contracts import FreshnessVerdict
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import (
    LOT_SELECTION_RULE,
    MERGE_STAGE_AFTER_BATCH_GATE,
    BatchMergeDiagnostics,
    LotMergeDecision,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate


def collect_lots_by_sku(raw_candidates: list[object]) -> dict[str, tuple[str, ...]]:
    """按确定性顺序收集每 SKU 在本次请求中出现的全部批次号。"""
    seen: dict[str, dict[str, None]] = {}
    for rec in raw_candidates:
        sku_id = str(getattr(rec, "sku_id"))
        lot_id = str(getattr(rec, "lot_id"))
        seen.setdefault(sku_id, {})[lot_id] = None
    return {sku: tuple(lots) for sku, lots in seen.items()}


def build_batch_candidates(
    fused_candidates: list[FusedCandidate],
    lots_by_sku: dict[str, tuple[str, ...]],
) -> list[FusedCandidate]:
    """把 SKU 级融合候选展开为批次级候选，供 M4 逐批裁决。

    融合秩来自 SKU 级 `fused_score`，批次展开只复制同一融合候选并替换 `lot_id`，
    因此不会打散融合秩，也不会重复计权。
    """
    batch_rows: list[FusedCandidate] = []
    for cand in fused_candidates:
        lots = lots_by_sku.get(cand.sku_id, (cand.lot_id,))
        if cand.lot_id not in lots:
            lots = (cand.lot_id,) + lots
        for lot_id in lots:
            batch_rows.append(replace(cand, lot_id=lot_id))
    return batch_rows


def _selection_key(verdict: FreshnessVerdict) -> tuple[float, int, str]:
    """替补选择规则：鲜度裕度最高优先，其次剩余保质期最长，最后批次号升序稳定破平。"""
    return (-verdict.freshness_ratio, -verdict.remaining_seconds, verdict.lot_id)


def merge_batches_by_sku(
    batch_candidates: list[FusedCandidate],
    expiry_verdicts: list[FreshnessVerdict],
    fused_order: list[str],
) -> tuple[list[FusedCandidate], dict[str, FreshnessVerdict], BatchMergeDiagnostics]:
    """在 M4 按批裁决之后为每个 SKU 归并出唯一代表批次。

    返回 (归并后的 SKU 级候选列表, SKU -> 选中批次裁决, 归并诊断)。
    """
    passed_by_sku: dict[str, list[FreshnessVerdict]] = {}
    blocked_by_sku: dict[str, list[str]] = {}
    verdicts_by_lot: dict[tuple[str, str], FreshnessVerdict] = {}

    for verdict in expiry_verdicts:
        verdicts_by_lot[(verdict.sku_id, verdict.lot_id)] = verdict
        if verdict.passed:
            passed_by_sku.setdefault(verdict.sku_id, []).append(verdict)
        else:
            blocked_by_sku.setdefault(verdict.sku_id, []).append(verdict.lot_id)

    prototype_lot_by_sku: dict[str, str] = {}
    for cand in batch_candidates:
        prototype_lot_by_sku.setdefault(cand.sku_id, cand.lot_id)

    merged: list[FusedCandidate] = []
    selected_verdicts: dict[str, FreshnessVerdict] = {}
    decisions: list[LotMergeDecision] = []
    recovered_skus = 0

    for sku_id in fused_order:
        candidates_for_sku = [c for c in batch_candidates if c.sku_id == sku_id]
        if not candidates_for_sku:
            continue
        passed = passed_by_sku.get(sku_id, [])
        blocked_ids = tuple(sorted(set(blocked_by_sku.get(sku_id, ()))))
        if not passed:
            # 全部批次被 M4 拦截：该 SKU 本次不可履约，无代表批次。
            if blocked_ids:
                decisions.append(
                    LotMergeDecision(
                        sku_id=sku_id,
                        depot_id=candidates_for_sku[0].depot_id,
                        selected_lot_id="",
                        selected_freshness_ratio=0.0,
                        merged_lot_ids=(),
                        blocked_lot_ids=blocked_ids,
                        rationale="ALL_LOTS_BLOCKED_BY_BATCH_GATE",
                    )
                )
            continue

        passed_sorted = sorted(passed, key=_selection_key)
        chosen = passed_sorted[0]
        proto_lot = prototype_lot_by_sku.get(sku_id, chosen.lot_id)
        merged_ids = tuple(v.lot_id for v in passed_sorted[1:] if v.lot_id != chosen.lot_id)
        if proto_lot in blocked_ids and chosen.lot_id != proto_lot:
            recovered_skus += 1
            rationale = (
                "SUBSTITUTE_RECOVERED: prototype lot "
                f"{proto_lot} blocked; selected fresh substitute {chosen.lot_id} "
                f"(freshness={chosen.freshness_ratio:.4f}, remaining={chosen.remaining_seconds}s)"
            )
        elif merged_ids:
            rationale = (
                f"MERGED_AFTER_BATCH_GATE: selected {chosen.lot_id} by "
                f"freshness={chosen.freshness_ratio:.4f}, remaining={chosen.remaining_seconds}s; "
                f"merged lots {','.join(merged_ids)}"
            )
        else:
            rationale = f"SINGLE_PASSING_LOT: {chosen.lot_id}"

        base = candidates_for_sku[0]
        merged.append(replace(base, lot_id=chosen.lot_id))
        selected_verdicts[sku_id] = chosen
        decisions.append(
            LotMergeDecision(
                sku_id=sku_id,
                depot_id=base.depot_id,
                selected_lot_id=chosen.lot_id,
                selected_freshness_ratio=chosen.freshness_ratio,
                merged_lot_ids=merged_ids,
                blocked_lot_ids=blocked_ids,
                rationale=rationale,
            )
        )

    diagnostics = BatchMergeDiagnostics(
        merge_stage=MERGE_STAGE_AFTER_BATCH_GATE,
        lot_selection_rule=LOT_SELECTION_RULE,
        batch_candidates_before_merge=len(batch_candidates),
        sku_candidates_after_merge=len(merged),
        substitute_recovered_sku_count=recovered_skus,
        decisions=tuple(decisions),
    )
    return merged, selected_verdicts, diagnostics
