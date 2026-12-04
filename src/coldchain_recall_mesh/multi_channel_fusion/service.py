"""M2 多路召回融合公开服务门面。"""

from __future__ import annotations

from typing import Any

from coldchain_recall_mesh.fresh_query_encoder.contracts import EncodedFreshQuery
from coldchain_recall_mesh.multi_channel_fusion.contracts import (
    ChannelCandidate,
    ChannelConfig,
    FusionBatchResult,
)
from coldchain_recall_mesh.multi_channel_fusion.rrf_calibrator import (
    calibrate_heterogeneous_channel,
    fuse_multi_channel_candidates,
    log_sum_exp_stable,
    softmax_stable,
)


class MultiChannelFusionService:
    """协调异构通道校准、LSE 数值稳定加权与 RRF 秩融合。"""

    def __init__(self, config: ChannelConfig | None = None) -> None:
        self._config = config or ChannelConfig()

    @classmethod
    def from_mesh_config(cls, mesh_cfg: dict[str, Any]) -> "MultiChannelFusionService":
        channel_weights = {
            str(k): float(v) for k, v in dict(mesh_cfg.get("channel_weights", {})).items()
        }
        cfg = ChannelConfig(
            rrf_k=float(mesh_cfg.get("rrf_k", 60.0)),
            attention_temperature=float(mesh_cfg.get("attention_temperature", 1.0)),
            channel_weights=channel_weights or {"bm25": 0.45, "collab": 0.35, "hot_item": 0.20},
        )
        return cls(config=cfg)

    def fuse_channels(
        self,
        candidates: list[ChannelCandidate],
        encoded_query: EncodedFreshQuery | None = None,
        override_config: ChannelConfig | None = None,
    ) -> FusionBatchResult:
        """执行多路异构候选的校准与 RRF 秩融合。"""
        active_cfg = override_config or self._config
        return fuse_multi_channel_candidates(
            candidates=candidates,
            config=active_cfg,
            encoded_query=encoded_query,
        )

    def calibrate_channel_scores(
        self,
        records: list[ChannelCandidate],
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """独立暴露单通道校准结果，便于离线诊断分数分布与极值稳定性。"""
        temp = self._config.attention_temperature if temperature is None else temperature
        ranks, probs, percentiles, anchor, sanitized = calibrate_heterogeneous_channel(
            records=records,
            temperature=temp,
        )
        return {
            "ranks": ranks,
            "calibrated_probs": {k: round(v, 6) for k, v in probs.items()},
            "rank_percentiles": {k: round(v, 6) for k, v in percentiles.items()},
            "lse_anchor": round(anchor, 6),
            "non_finite_sanitized": sanitized,
        }

    def compute_channel_attention(
        self,
        channel_logits: dict[str, float],
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """使用 log-sum-exp 稳定计算多通道注意力权重，防极大/极小 logit 溢出。"""
        ordered_keys = sorted(channel_logits.keys())
        logits = [float(channel_logits[k]) for k in ordered_keys]
        temp = self._config.attention_temperature if temperature is None else temperature
        lse_val, anchor = log_sum_exp_stable([v / max(temp, 1e-6) for v in logits])
        probs, _ = softmax_stable(logits, temperature=temp)
        return {
            "weights": {k: round(p, 6) for k, p in zip(ordered_keys, probs)},
            "lse_value": round(lse_val, 6),
            "anchor": round(anchor, 6),
        }
