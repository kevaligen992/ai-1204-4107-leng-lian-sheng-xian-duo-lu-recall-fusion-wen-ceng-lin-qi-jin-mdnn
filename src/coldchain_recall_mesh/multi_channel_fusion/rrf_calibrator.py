"""异构多路召回分数校准、RRF 秩融合（TRAP-50）与 Log-Sum-Exp 数值稳定加权（TRAP-31）。"""

from __future__ import annotations

import math
from collections import defaultdict

from coldchain_recall_mesh.fresh_query_encoder.contracts import EncodedFreshQuery
from coldchain_recall_mesh.multi_channel_fusion.contracts import (
    ChannelCandidate,
    ChannelConfig,
    FusedCandidate,
    FusionBatchResult,
    FusionDiagnostics,
)


def log_sum_exp_stable(logits: list[float]) -> tuple[float, float]:
    """计算数值稳定的 log(sum(exp(x_i)))，返回 (lse_value, shift_anchor)（TRAP-31）。

    通过减去最大 logit 锚点，避免极端通道分数（如 ±400）引发 exp 溢出或全零下溢。
    """
    if not logits:
        return 0.0, 0.0
    anchor = max(logits)
    shifted_sum = sum(math.exp(val - anchor) for val in logits)
    return anchor + math.log(shifted_sum), anchor


def softmax_stable(logits: list[float], temperature: float = 1.0) -> tuple[list[float], float]:
    """基于 log-sum-exp 锚点的稳定 Softmax 归一化，返回 (probs, anchor)（TRAP-31）。"""
    if not logits:
        return [], 0.0
    temp = max(float(temperature), 1e-6)
    scaled = [val / temp for val in logits]
    lse_val, anchor = log_sum_exp_stable(scaled)
    probs = [math.exp(val - lse_val) for val in scaled]
    return probs, anchor


def sanitize_score(raw_value: float) -> tuple[float, bool]:
    """过滤 NaN / Inf 非有限通道分数，返回 (clean_value, was_sanitized)。"""
    if math.isnan(raw_value):
        return 0.0, True
    if math.isinf(raw_value):
        return (500.0 if raw_value > 0 else -500.0), True
    return float(raw_value), False


def calibrate_heterogeneous_channel(
    records: list[ChannelCandidate],
    temperature: float = 1.0,
) -> tuple[dict[str, int], dict[str, float], dict[str, float], float, int]:
    """对单路异构候选（BM25 / 协同余弦 / 热门 logit）执行稳健排序与 LSE 概率校准（TRAP-50 + TRAP-31）。

    绝不直接拼接原始跨路分值，而是：
    1) 在通道内部按 (raw_score 降序, sku_id 升序) 确定性赋予 1-based 秩次，消除量纲差异；
    2) 在通道内部先做稳健均值-标准差缩放（或极值安全缩放），再经 log-sum-exp softmax 得到可比概率。
    """
    sanitized_count = 0
    best_by_sku: dict[str, tuple[float, ChannelCandidate]] = {}
    for rec in records:
        clean_score, fixed = sanitize_score(rec.raw_score)
        if fixed:
            sanitized_count += 1
        existing = best_by_sku.get(rec.sku_id)
        if existing is None or clean_score > existing[0]:
            best_by_sku[rec.sku_id] = (clean_score, rec)

    ordered = sorted(
        best_by_sku.items(),
        key=lambda item: (-item[1][0], item[0]),
    )
    if not ordered:
        return {}, {}, {}, 0.0, sanitized_count

    ranks: dict[str, int] = {}
    raw_scores: list[float] = []
    sku_order: list[str] = []
    for idx, (sku_id, (score, _)) in enumerate(ordered, start=1):
        ranks[sku_id] = idx
        sku_order.append(sku_id)
        raw_scores.append(score)

    # 通道内稳健标准化：针对 BM25(>20)、协同([-1,1])、热门(±400) 等异构尺度统一映射
    mean_val = sum(raw_scores) / len(raw_scores)
    variance = sum((s - mean_val) ** 2 for s in raw_scores) / len(raw_scores)
    std_val = math.sqrt(variance)

    if std_val > 1e-9:
        z_logits = [(s - mean_val) / std_val for s in raw_scores]
    else:
        z_logits = [0.0 for _ in raw_scores]

    # 对原始极端值额外做直接 LSE 检验，确保即使在未缩放 logit 上也完全数值稳定
    _, raw_anchor = log_sum_exp_stable([s / max(temperature, 1e-6) for s in raw_scores])
    probs, _ = softmax_stable(z_logits, temperature=temperature)

    calibrated_scores: dict[str, float] = {}
    rank_percentiles: dict[str, float] = {}
    total_n = len(sku_order)
    for idx, sku_id in enumerate(sku_order):
        calibrated_scores[sku_id] = probs[idx]
        rank_percentiles[sku_id] = (total_n - idx) / total_n

    return ranks, calibrated_scores, rank_percentiles, raw_anchor, sanitized_count


def fuse_multi_channel_candidates(
    candidates: list[ChannelCandidate],
    config: ChannelConfig,
    encoded_query: EncodedFreshQuery | None = None,
) -> FusionBatchResult:
    """将 BM25、协同过滤与热门多路候选进行 RRF 秩融合与温层/规格轻量加权（TRAP-50 + TRAP-31）。"""
    by_channel: dict[str, list[ChannelCandidate]] = defaultdict(list)
    sku_prototype: dict[str, ChannelCandidate] = {}

    for rec in candidates:
        by_channel[rec.channel].append(rec)
        # 优先保留携带更高 relevance_grade 或最早注册的元数据视图
        prev = sku_prototype.get(rec.sku_id)
        if prev is None or rec.relevance_grade > prev.relevance_grade:
            sku_prototype[rec.sku_id] = rec

    active_channels = tuple(sorted(by_channel.keys()))
    channel_ranks_map: dict[str, dict[str, int]] = {}
    channel_probs_map: dict[str, dict[str, float]] = {}
    channel_max_raw: dict[str, float] = {}
    channel_min_raw: dict[str, float] = {}
    lse_anchors: dict[str, float] = {}
    total_sanitized = 0

    for channel in active_channels:
        recs = by_channel[channel]
        finite_vals = [sanitize_score(r.raw_score)[0] for r in recs]
        channel_max_raw[channel] = max(finite_vals) if finite_vals else 0.0
        channel_min_raw[channel] = min(finite_vals) if finite_vals else 0.0
        ranks, probs, _, anchor, sanitized = calibrate_heterogeneous_channel(
            recs, temperature=config.attention_temperature
        )
        channel_ranks_map[channel] = ranks
        channel_probs_map[channel] = probs
        lse_anchors[channel] = anchor
        total_sanitized += sanitized

    # 通道权重归一化
    raw_weights = {
        ch: max(0.0, float(config.channel_weights.get(ch, 0.15))) for ch in active_channels
    }
    weight_sum = sum(raw_weights.values())
    norm_weights = {
        ch: (w / weight_sum if weight_sum > 0.0 else 1.0 / max(len(active_channels), 1))
        for ch, w in raw_weights.items()
    }

    rrf_k = max(float(config.rrf_k), 1.0)
    fused_list: list[FusedCandidate] = []

    for sku_id, proto in sku_prototype.items():
        sku_ranks: dict[str, int] = {}
        sku_cal_scores: dict[str, float] = {}
        rrf_total = 0.0
        prob_weighted = 0.0

        for ch in active_channels:
            rank = channel_ranks_map[ch].get(sku_id)
            if rank is not None:
                sku_ranks[ch] = rank
                rrf_total += norm_weights[ch] / (rrf_k + float(rank))
                cal_prob = channel_probs_map[ch].get(sku_id, 0.0)
                sku_cal_scores[ch] = cal_prob
                prob_weighted += norm_weights[ch] * cal_prob

        # 将 RRF 主干量纲放缩到 [0, 1] 附近并融合 LSE 概率置信度
        scaled_rrf = rrf_total * (rrf_k + 1.0)
        intent_boost = 0.0
        if encoded_query is not None:
            if encoded_query.temp_intent.preferred_zone == proto.temp_zone:
                intent_boost += config.temp_intent_bonus * encoded_query.temp_intent.confidence
            target_grams = encoded_query.pack_spec.grams
            if target_grams is not None and target_grams > 0.0 and proto.pack_grams > 0.0:
                rel_diff = abs(proto.pack_grams - target_grams) / max(target_grams, proto.pack_grams)
                if rel_diff <= 0.25:
                    intent_boost += config.pack_match_bonus * (1.0 - rel_diff)

        fused_score = 0.72 * scaled_rrf + 0.28 * prob_weighted + intent_boost
        fused_list.append(
            FusedCandidate(
                sku_id=proto.sku_id,
                lot_id=proto.lot_id,
                depot_id=proto.depot_id,
                title=proto.title,
                temp_zone=proto.temp_zone,
                fused_score=fused_score,
                rrf_component=scaled_rrf,
                lse_calibrated_prob=prob_weighted,
                channel_ranks=sku_ranks,
                channel_calibrated_scores=sku_cal_scores,
                pack_grams=proto.pack_grams,
                unit_weight_kg=proto.unit_weight_kg,
                base_margin=proto.base_margin,
                relevance_grade=proto.relevance_grade,
            )
        )

    fused_list.sort(key=lambda item: (-item.fused_score, -len(item.channel_ranks), item.sku_id))
    diagnostics = FusionDiagnostics(
        total_raw_records=len(candidates),
        unique_sku_count=len(fused_list),
        active_channels=active_channels,
        channel_max_raw=channel_max_raw,
        channel_min_raw=channel_min_raw,
        stabilized_lse_anchors=lse_anchors,
        non_finite_sanitized=total_sanitized,
    )
    return FusionBatchResult(candidates=tuple(fused_list), diagnostics=diagnostics)
