"""履约感知重排打分与零可履约/空候选集安全指标计算器（TRAP-43）。"""

from __future__ import annotations

import math

from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotGateVerdict
from coldchain_recall_mesh.expiry_embargo_gate.contracts import FreshnessVerdict
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import (
    FulfillmentQualityMetrics,
    FulfillmentRankItem,
    RerankWeights,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate
from coldchain_recall_mesh.temp_zone_validator.contracts import ThermalDecision


def compute_dcg(grades: list[int], k: int) -> float:
    """计算前 k 位折损累计增益 DCG@k。"""
    if k <= 0 or not grades:
        return 0.0
    total = 0.0
    for idx, grade in enumerate(grades[:k], start=1):
        gain = max(0, int(grade))
        total += (float(2 ** gain - 1)) / math.log2(idx + 1.0)
    return total


def compute_safe_fulfillment_metrics(
    ranked_items: list[FulfillmentRankItem],
    total_fused_candidates: int,
    all_relevance_grades: list[int],
    top_k: int,
) -> FulfillmentQualityMetrics:
    """安全计算可履约召回集的 NDCG@k、MRR 与鲜度/温层裕度均值（TRAP-43）。

    当输入候选为空或全部被温层/临期禁售/仓配容量拦截（zero-fulfillable）时，
    绝不出现 ZeroDivisionError 或 NaN，统一返回确定性 0.0 指标并显式标记退化原因。
    """
    safe_total = max(0, int(total_fused_candidates))
    fulfillable_cnt = len(ranked_items)

    if safe_total == 0:
        return FulfillmentQualityMetrics(
            total_candidates=0,
            fulfillable_count=0,
            fulfillable_ratio=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            avg_freshness_ratio=0.0,
            avg_thermal_margin=0.0,
            zero_fulfillable=True,
            degraded_reason="EMPTY_CANDIDATE_POOL",
        )

    if fulfillable_cnt == 0:
        return FulfillmentQualityMetrics(
            total_candidates=safe_total,
            fulfillable_count=0,
            fulfillable_ratio=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            avg_freshness_ratio=0.0,
            avg_thermal_margin=0.0,
            zero_fulfillable=True,
            degraded_reason="ALL_CANDIDATES_FILTERED_OUT",
        )

    k = max(1, int(top_k))
    ranked_grades = [item.relevance_grade for item in ranked_items]
    dcg = compute_dcg(ranked_grades, k)
    # 理想排序参考全量候选集合（若所有相关品都被拦截，IDCG 可能为 0，需要防除零）
    ideal_source = all_relevance_grades if all_relevance_grades else ranked_grades
    ideal_grades = sorted((max(0, int(g)) for g in ideal_source), reverse=True)
    idcg = compute_dcg(ideal_grades, k)
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

    mrr = 0.0
    for idx, item in enumerate(ranked_items[:k], start=1):
        if item.relevance_grade > 0:
            mrr = 1.0 / float(idx)
            break

    avg_freshness = sum(item.freshness_ratio for item in ranked_items) / float(fulfillable_cnt)
    avg_thermal = sum(item.thermal_margin_score for item in ranked_items) / float(fulfillable_cnt)
    ratio = fulfillable_cnt / float(safe_total)

    return FulfillmentQualityMetrics(
        total_candidates=safe_total,
        fulfillable_count=fulfillable_cnt,
        fulfillable_ratio=ratio,
        ndcg_at_k=ndcg,
        mrr=mrr,
        avg_freshness_ratio=avg_freshness,
        avg_thermal_margin=avg_thermal,
        zero_fulfillable=False,
        degraded_reason="NONE",
    )


def rerank_fulfillable_candidates(
    fused_candidates: list[FusedCandidate],
    thermal_passed: dict[str, ThermalDecision],
    expiry_passed: dict[str, FreshnessVerdict],
    depot_passed: dict[str, DepotGateVerdict],
    weights: RerankWeights,
    top_k: int = 10,
    thermal_passed_by_lot: dict[tuple[str, str], ThermalDecision] | None = None,
    depot_passed_by_lot: dict[tuple[str, str], DepotGateVerdict] | None = None,
) -> list[FulfillmentRankItem]:
    """合并三道冷链门禁通过的候选并按融合相关性、鲜度裕度、温层安全与仓容余量重排。

    `expiry_passed` 以 `sku_id` 为键时对应归并后的代表批次裁决；为兼容批次级调用，
    额外支持 `(sku_id, lot_id)` 复合键的按批裁决映射。未提供复合映射时按 sku_id 回退。
    """
    w_sum = (
        max(0.0, weights.fusion_score)
        + max(0.0, weights.freshness_margin)
        + max(0.0, weights.thermal_margin)
        + max(0.0, weights.depot_headroom)
    )
    if w_sum <= 0.0:
        w_fusion, w_fresh, w_thermal, w_depot = 0.55, 0.20, 0.15, 0.10
    else:
        w_fusion = max(0.0, weights.fusion_score) / w_sum
        w_fresh = max(0.0, weights.freshness_margin) / w_sum
        w_thermal = max(0.0, weights.thermal_margin) / w_sum
        w_depot = max(0.0, weights.depot_headroom) / w_sum

    def _lookup(mapping, cand):
        if mapping is None:
            return None
        key = (cand.sku_id, cand.lot_id)
        if key in mapping:
            return mapping[key]
        return mapping.get(cand.sku_id)

    scored_rows: list[tuple[float, FusedCandidate, ThermalDecision, FreshnessVerdict, DepotGateVerdict]] = []
    for cand in fused_candidates:
        t_dec = _lookup(thermal_passed_by_lot, cand) or _lookup(thermal_passed, cand)
        e_ver = _lookup(expiry_passed, cand)
        d_ver = _lookup(depot_passed_by_lot, cand) or _lookup(depot_passed, cand)
        if t_dec is None or e_ver is None or d_ver is None:
            continue
        if not (t_dec.passed and e_ver.passed and d_ver.passed):
            continue

        insulation_penalty = 0.03 if t_dec.requires_insulated_pack else 0.0
        final_score = (
            w_fusion * cand.fused_score
            + w_fresh * e_ver.freshness_ratio
            + w_thermal * t_dec.thermal_margin_score
            + w_depot * d_ver.headroom_score
            - insulation_penalty
        )
        scored_rows.append((final_score, cand, t_dec, e_ver, d_ver))

    scored_rows.sort(
        key=lambda row: (
            -row[0],
            -row[1].fused_score,
            -row[3].freshness_ratio,
            row[1].sku_id,
        )
    )

    k = max(0, int(top_k))
    ranked: list[FulfillmentRankItem] = []
    for rank_idx, (final_score, cand, t_dec, e_ver, d_ver) in enumerate(scored_rows[:k], start=1):
        ranked.append(
            FulfillmentRankItem(
                rank=rank_idx,
                sku_id=cand.sku_id,
                lot_id=cand.lot_id,
                depot_id=cand.depot_id,
                title=cand.title,
                temp_zone=cand.temp_zone,
                final_score=final_score,
                fused_score=cand.fused_score,
                freshness_ratio=e_ver.freshness_ratio,
                thermal_margin_score=t_dec.thermal_margin_score,
                depot_headroom_score=d_ver.headroom_score,
                remaining_seconds=e_ver.remaining_seconds,
                requires_insulated_pack=t_dec.requires_insulated_pack,
                relevance_grade=cand.relevance_grade,
                channel_ranks=dict(cand.channel_ranks),
            )
        )
    return ranked
