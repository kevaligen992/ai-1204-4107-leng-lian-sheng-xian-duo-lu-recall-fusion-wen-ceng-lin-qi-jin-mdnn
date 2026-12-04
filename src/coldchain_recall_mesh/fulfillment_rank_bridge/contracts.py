"""M6 履约重排桥接与端到端召回管线数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from coldchain_recall_mesh.fresh_query_encoder.contracts import EncodedFreshQuery
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusionDiagnostics
from coldchain_recall_mesh.recall_drop_ledger.contracts import FunnelAttributionSnapshot

# 批次归并时点：M4 按批裁决完成之后、M5 仓容过滤之前
MERGE_STAGE_AFTER_BATCH_GATE = "after_expiry_embargo_gate_before_depot_capacity_filter"
# 同一 SKU 多批次通过禁售/保质期门禁时的确定性替补选择规则
LOT_SELECTION_RULE = "max_freshness_ratio__then_max_remaining_seconds__then_lot_id_asc"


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

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FulfillmentRankItem":
        return cls(
            rank=int(payload.get("rank", 0)),
            sku_id=str(payload.get("sku_id", "")),
            lot_id=str(payload.get("lot_id", "")),
            depot_id=str(payload.get("depot_id", "")),
            title=str(payload.get("title", "")),
            temp_zone=str(payload.get("temp_zone", "")),
            final_score=float(payload.get("final_score", 0.0)),
            fused_score=float(payload.get("fused_score", 0.0)),
            freshness_ratio=float(payload.get("freshness_ratio", 0.0)),
            thermal_margin_score=float(payload.get("thermal_margin_score", 0.0)),
            depot_headroom_score=float(payload.get("depot_headroom_score", 0.0)),
            remaining_seconds=int(payload.get("remaining_seconds", 0)),
            requires_insulated_pack=bool(payload.get("requires_insulated_pack", False)),
            relevance_grade=int(payload.get("relevance_grade", 0)),
            channel_ranks={str(k): int(v) for k, v in dict(payload.get("channel_ranks", {})).items()},
        )


@dataclass(frozen=True)
class LotMergeDecision:
    """同一 SKU 多批次归并时点的裁定记录。

    同仓同一生鲜品会同时出现“临期旧批”与“新鲜替补批”。按商品合并能稳住融合秩，
    但若在禁售裁决前合并，旧批被禁后整 SKU 会连同新鲜替补批一起消失。因此系统在
    M4 按批裁决之后、M5 仓容过滤之前归并：每个 SKU 保留一个代表批次，其余通过门禁
    的批次记为“被归并/替补”，其可履约能力由代表批次承载。
    """

    sku_id: str
    depot_id: str
    selected_lot_id: str
    selected_freshness_ratio: float
    merged_lot_ids: tuple[str, ...] = field(default_factory=tuple)
    blocked_lot_ids: tuple[str, ...] = field(default_factory=tuple)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "depot_id": self.depot_id,
            "selected_lot_id": self.selected_lot_id,
            "selected_freshness_ratio": round(self.selected_freshness_ratio, 4),
            "merged_lot_ids": list(self.merged_lot_ids),
            "blocked_lot_ids": list(self.blocked_lot_ids),
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "LotMergeDecision":
        return cls(
            sku_id=str(payload.get("sku_id", "")),
            depot_id=str(payload.get("depot_id", "")),
            selected_lot_id=str(payload.get("selected_lot_id", "")),
            selected_freshness_ratio=float(payload.get("selected_freshness_ratio", 0.0)),
            merged_lot_ids=tuple(str(x) for x in payload.get("merged_lot_ids", ())),
            blocked_lot_ids=tuple(str(x) for x in payload.get("blocked_lot_ids", ())),
            rationale=str(payload.get("rationale", "")),
        )


@dataclass(frozen=True)
class BatchMergeDiagnostics:
    """一次召回的批次归并诊断：归并时点、选择规则与逐 SKU 裁定依据。"""

    merge_stage: str
    lot_selection_rule: str
    batch_candidates_before_merge: int
    sku_candidates_after_merge: int
    substitute_recovered_sku_count: int
    decisions: tuple[LotMergeDecision, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "merge_stage": self.merge_stage,
            "lot_selection_rule": self.lot_selection_rule,
            "batch_candidates_before_merge": self.batch_candidates_before_merge,
            "sku_candidates_after_merge": self.sku_candidates_after_merge,
            "substitute_recovered_sku_count": self.substitute_recovered_sku_count,
            "decisions": [d.to_dict() for d in self.decisions],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BatchMergeDiagnostics":
        return cls(
            merge_stage=str(payload.get("merge_stage", MERGE_STAGE_AFTER_BATCH_GATE)),
            lot_selection_rule=str(payload.get("lot_selection_rule", LOT_SELECTION_RULE)),
            batch_candidates_before_merge=int(payload.get("batch_candidates_before_merge", 0)),
            sku_candidates_after_merge=int(payload.get("sku_candidates_after_merge", 0)),
            substitute_recovered_sku_count=int(payload.get("substitute_recovered_sku_count", 0)),
            decisions=tuple(
                LotMergeDecision.from_dict(dict(d)) for d in payload.get("decisions", ())
            ),
        )


@dataclass(frozen=True)
class FulfillmentReceipt:
    """可履约回执：由现有召回请求确定性生成，同一 request_id 重试幂等。

    `receipt_digest` 对“生效状态校验和 + 策略哈希 + 归并后可履约批次集”做确定性摘要，
    供调用方核验该回执对应的是同一生效状态与同一可履约结果。
    """

    request_id: str
    request_fingerprint: str
    status: str
    embargo_checksum: str
    policy_hash: str
    fulfillable_lot_ids: tuple[str, ...]
    receipt_digest: str
    idempotent_reuse: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "request_fingerprint": self.request_fingerprint,
            "status": self.status,
            "embargo_checksum": self.embargo_checksum,
            "policy_hash": self.policy_hash,
            "fulfillable_lot_ids": list(self.fulfillable_lot_ids),
            "receipt_digest": self.receipt_digest,
            "idempotent_reuse": self.idempotent_reuse,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FulfillmentReceipt":
        return cls(
            request_id=str(payload.get("request_id", "")),
            request_fingerprint=str(payload.get("request_fingerprint", "")),
            status=str(payload.get("status", "")),
            embargo_checksum=str(payload.get("embargo_checksum", "")),
            policy_hash=str(payload.get("policy_hash", "")),
            fulfillable_lot_ids=tuple(str(x) for x in payload.get("fulfillable_lot_ids", ())),
            receipt_digest=str(payload.get("receipt_digest", "")),
            idempotent_reuse=bool(payload.get("idempotent_reuse", False)),
        )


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

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FulfillmentQualityMetrics":
        return cls(
            total_candidates=int(payload.get("total_candidates", 0)),
            fulfillable_count=int(payload.get("fulfillable_count", 0)),
            fulfillable_ratio=float(payload.get("fulfillable_ratio", 0.0)),
            ndcg_at_k=float(payload.get("ndcg_at_k", 0.0)),
            mrr=float(payload.get("mrr", 0.0)),
            avg_freshness_ratio=float(payload.get("avg_freshness_ratio", 0.0)),
            avg_thermal_margin=float(payload.get("avg_thermal_margin", 0.0)),
            zero_fulfillable=bool(payload.get("zero_fulfillable", False)),
            degraded_reason=str(payload.get("degraded_reason", "NONE")),
        )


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
    batch_merge_diagnostics: BatchMergeDiagnostics
    receipt: FulfillmentReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "encoded_query": self.encoded_query.to_dict(),
            "fusion_diagnostics": self.fusion_diagnostics.to_dict(),
            "fulfillable_items": [item.to_dict() for item in self.fulfillable_items],
            "metrics": self.metrics.to_dict(),
            "funnel_attribution": self.funnel_attribution.to_dict(),
            "batch_merge_diagnostics": self.batch_merge_diagnostics.to_dict(),
            "receipt": self.receipt.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "PipelineRecallResponse":
        return cls(
            request_id=str(payload.get("request_id", "")),
            encoded_query=EncodedFreshQuery.from_dict(dict(payload.get("encoded_query", {}))),
            fusion_diagnostics=FusionDiagnostics.from_dict(
                dict(payload.get("fusion_diagnostics", {}))
            ),
            fulfillable_items=tuple(
                FulfillmentRankItem.from_dict(dict(i))
                for i in payload.get("fulfillable_items", ())
            ),
            metrics=FulfillmentQualityMetrics.from_dict(dict(payload.get("metrics", {}))),
            funnel_attribution=FunnelAttributionSnapshot.from_dict(
                dict(payload.get("funnel_attribution", {}))
            ),
            batch_merge_diagnostics=BatchMergeDiagnostics.from_dict(
                dict(payload.get("batch_merge_diagnostics", {}))
            ),
            receipt=FulfillmentReceipt.from_dict(dict(payload.get("receipt", {}))),
        )
