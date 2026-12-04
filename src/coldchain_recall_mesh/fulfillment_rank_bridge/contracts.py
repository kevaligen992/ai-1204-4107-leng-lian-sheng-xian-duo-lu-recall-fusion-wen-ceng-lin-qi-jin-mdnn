"""M6 履约重排桥接与端到端召回管线数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from coldchain_recall_mesh.fresh_query_encoder.contracts import EncodedFreshQuery
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusionDiagnostics
from coldchain_recall_mesh.recall_drop_ledger.contracts import FunnelAttributionSnapshot


@dataclass(frozen=True)
class RerankWeights:
    """履约感知重排打分权重配置。"""

    fusion_score: float = 0.55
    freshness_margin: float = 0.20
    thermal_margin: float = 0.15
    depot_headroom: float = 0.10

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RerankWeights":
        return cls(
            fusion_score=float(payload.get("fusion_score", 0.55)),
            freshness_margin=float(payload.get("freshness_margin", 0.20)),
            thermal_margin=float(payload.get("thermal_margin", 0.15)),
            depot_headroom=float(payload.get("depot_headroom", 0.10)),
        )


@dataclass(frozen=True)
class FulfillmentRankItem:
    """通过全部冷链门禁并完成履约重排后的最终可履约生鲜召回条目。"""

    rank: int
    sku_id: str
    lot_id: str
    depot_id: str
    title: str
    temp_zone: str
    final_score: float
    fused_score: float
    freshness_ratio: float
    thermal_margin_score: float
    depot_headroom_score: float
    remaining_seconds: int
    requires_insulated_pack: bool
    relevance_grade: int
    channel_ranks: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "depot_id": self.depot_id,
            "title": self.title,
            "temp_zone": self.temp_zone,
            "final_score": round(self.final_score, 6),
            "fused_score": round(self.fused_score, 6),
            "freshness_ratio": round(self.freshness_ratio, 4),
            "thermal_margin_score": round(self.thermal_margin_score, 4),
            "depot_headroom_score": round(self.depot_headroom_score, 4),
            "remaining_seconds": self.remaining_seconds,
            "requires_insulated_pack": self.requires_insulated_pack,
            "relevance_grade": self.relevance_grade,
            "channel_ranks": dict(self.channel_ranks),
        }


@dataclass(frozen=True)
class FulfillmentQualityMetrics:
    """可履约召回集离线/在线质量与退化保护指标（TRAP-43）。"""

    total_candidates: int
    fulfillable_count: int
    fulfillable_ratio: float
    ndcg_at_k: float
    mrr: float
    avg_freshness_ratio: float
    avg_thermal_margin: float
    zero_fulfillable: bool
    degraded_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_candidates": self.total_candidates,
            "fulfillable_count": self.fulfillable_count,
            "fulfillable_ratio": round(self.fulfillable_ratio, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr": round(self.mrr, 6),
            "avg_freshness_ratio": round(self.avg_freshness_ratio, 6),
            "avg_thermal_margin": round(self.avg_thermal_margin, 6),
            "zero_fulfillable": self.zero_fulfillable,
            "degraded_reason": self.degraded_reason,
        }


@dataclass(frozen=True)
class PipelineRecallRequest:
    """端到端冷链生鲜召回请求。"""

    request_id: str
    query_text: str
    as_of_ts: int
    depot_id: str
    top_k: int = 10
    user_tier: str = "standard"


@dataclass(frozen=True)
class PipelineRecallResponse:
    """端到端可履约生鲜召回集与全链路诊断响应。"""

    request_id: str
    encoded_query: EncodedFreshQuery
    fusion_diagnostics: FusionDiagnostics
    fulfillable_items: tuple[FulfillmentRankItem, ...]
    metrics: FulfillmentQualityMetrics
    funnel_attribution: FunnelAttributionSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "encoded_query": self.encoded_query.to_dict(),
            "fusion_diagnostics": self.fusion_diagnostics.to_dict(),
            "fulfillable_items": [item.to_dict() for item in self.fulfillable_items],
            "metrics": self.metrics.to_dict(),
            "funnel_attribution": self.funnel_attribution.to_dict(),
        }
