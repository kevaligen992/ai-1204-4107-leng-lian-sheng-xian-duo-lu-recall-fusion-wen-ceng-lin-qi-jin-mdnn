"""M2 多路召回秩融合输入输出契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ChannelCandidate:
    """单路召回产出的生鲜 SKU 候选记录。"""

    sku_id: str
    lot_id: str
    depot_id: str
    title: str
    temp_zone: str
    channel: str
    raw_score: float
    pack_grams: float = 500.0
    unit_weight_kg: float = 0.5
    base_margin: float = 0.25
    relevance_grade: int = 1
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ChannelCandidate":
        return cls(
            sku_id=str(payload["sku_id"]),
            lot_id=str(payload["lot_id"]),
            depot_id=str(payload["depot_id"]),
            title=str(payload.get("title", payload["sku_id"])),
            temp_zone=str(payload.get("temp_zone", "chilled")),
            channel=str(payload["channel"]),
            raw_score=float(payload["raw_score"]),
            pack_grams=float(payload.get("pack_grams", 500.0)),
            unit_weight_kg=float(payload.get("unit_weight_kg", 0.5)),
            base_margin=float(payload.get("base_margin", 0.25)),
            relevance_grade=int(payload.get("relevance_grade", 1)),
            meta=dict(payload.get("meta", {})),
        )


@dataclass(frozen=True)
class ChannelConfig:
    """多路召回融合超参数配置。"""

    rrf_k: float = 60.0
    attention_temperature: float = 1.0
    channel_weights: dict[str, float] = field(
        default_factory=lambda: {"bm25": 0.45, "collab": 0.35, "hot_item": 0.20}
    )
    temp_intent_bonus: float = 0.08
    pack_match_bonus: float = 0.05


@dataclass(frozen=True)
class FusedCandidate:
    """经异构校准与 RRF 融合后的统一生鲜候选对象。"""

    sku_id: str
    lot_id: str
    depot_id: str
    title: str
    temp_zone: str
    fused_score: float
    rrf_component: float
    lse_calibrated_prob: float
    channel_ranks: dict[str, int]
    channel_calibrated_scores: dict[str, float]
    pack_grams: float
    unit_weight_kg: float
    base_margin: float
    relevance_grade: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "depot_id": self.depot_id,
            "title": self.title,
            "temp_zone": self.temp_zone,
            "fused_score": round(self.fused_score, 6),
            "rrf_component": round(self.rrf_component, 6),
            "lse_calibrated_prob": round(self.lse_calibrated_prob, 6),
            "channel_ranks": dict(self.channel_ranks),
            "channel_calibrated_scores": {
                k: round(v, 6) for k, v in self.channel_calibrated_scores.items()
            },
            "pack_grams": self.pack_grams,
            "unit_weight_kg": self.unit_weight_kg,
            "base_margin": round(self.base_margin, 4),
            "relevance_grade": self.relevance_grade,
        }


@dataclass(frozen=True)
class FusionDiagnostics:
    """多路融合过程数值稳定与通道覆盖诊断信息。"""

    total_raw_records: int
    unique_sku_count: int
    active_channels: tuple[str, ...]
    channel_max_raw: dict[str, float]
    channel_min_raw: dict[str, float]
    stabilized_lse_anchors: dict[str, float]
    non_finite_sanitized: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_raw_records": self.total_raw_records,
            "unique_sku_count": self.unique_sku_count,
            "active_channels": list(self.active_channels),
            "channel_max_raw": {k: round(v, 4) for k, v in self.channel_max_raw.items()},
            "channel_min_raw": {k: round(v, 4) for k, v in self.channel_min_raw.items()},
            "stabilized_lse_anchors": {
                k: round(v, 4) for k, v in self.stabilized_lse_anchors.items()
            },
            "non_finite_sanitized": self.non_finite_sanitized,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FusionDiagnostics":
        return cls(
            total_raw_records=int(payload.get("total_raw_records", 0)),
            unique_sku_count=int(payload.get("unique_sku_count", 0)),
            active_channels=tuple(str(c) for c in payload.get("active_channels", ())),
            channel_max_raw={
                str(k): float(v) for k, v in dict(payload.get("channel_max_raw", {})).items()
            },
            channel_min_raw={
                str(k): float(v) for k, v in dict(payload.get("channel_min_raw", {})).items()
            },
            stabilized_lse_anchors={
                str(k): float(v)
                for k, v in dict(payload.get("stabilized_lse_anchors", {})).items()
            },
            non_finite_sanitized=int(payload.get("non_finite_sanitized", 0)),
        )


@dataclass(frozen=True)
class FusionBatchResult:
    """单次多路融合输出。"""

    candidates: tuple[FusedCandidate, ...]
    diagnostics: FusionDiagnostics

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates": [item.to_dict() for item in self.candidates],
            "diagnostics": self.diagnostics.to_dict(),
        }
