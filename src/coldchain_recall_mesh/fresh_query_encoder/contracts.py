"""M1 生鲜搜索查询编码器的输入输出数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CorpusDocSnapshot:
    """带入库时间戳的商品词袋历史文档快照，用于点时刻 IDF 计算。"""

    doc_id: str
    sku_id: str
    title: str
    category: str
    temp_zone: str
    indexed_at: int
    tags: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CorpusDocSnapshot":
        return cls(
            doc_id=str(payload["doc_id"]),
            sku_id=str(payload["sku_id"]),
            title=str(payload["title"]),
            category=str(payload.get("category", "fresh")),
            temp_zone=str(payload.get("temp_zone", "chilled")),
            indexed_at=int(payload["indexed_at"]),
            tags=tuple(str(t) for t in payload.get("tags", ())),
        )


@dataclass(frozen=True)
class PackSpec:
    """从生鲜查询文本解析出的重量或计数规格约束。"""

    raw_match: str
    grams: float | None = None
    count: int | None = None
    unit_kind: str = "unspecified"

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_match": self.raw_match,
            "grams": self.grams,
            "count": self.count,
            "unit_kind": self.unit_kind,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "PackSpec":
        return cls(
            raw_match=str(payload.get("raw_match", "")),
            grams=payload.get("grams"),
            count=payload.get("count"),
            unit_kind=str(payload.get("unit_kind", "unspecified")),
        )


@dataclass(frozen=True)
class TempIntentHint:
    """查询文本携带的温层偏好意图与置信度。"""

    preferred_zone: str
    confidence: float
    matched_cues: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "preferred_zone": self.preferred_zone,
            "confidence": round(self.confidence, 4),
            "matched_cues": list(self.matched_cues),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TempIntentHint":
        return cls(
            preferred_zone=str(payload.get("preferred_zone", "chilled")),
            confidence=float(payload.get("confidence", 0.0)),
            matched_cues=tuple(str(c) for c in payload.get("matched_cues", ())),
        )


@dataclass(frozen=True)
class FreshQueryRequest:
    """生鲜搜索召回查询请求。"""

    request_id: str
    query_text: str
    as_of_ts: int
    depot_id: str
    user_tier: str = "standard"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FreshQueryRequest":
        return cls(
            request_id=str(payload.get("request_id", "req-default")),
            query_text=str(payload["query_text"]),
            as_of_ts=int(payload["as_of_ts"]),
            depot_id=str(payload["depot_id"]),
            user_tier=str(payload.get("user_tier", "standard")),
        )


@dataclass(frozen=True)
class EncodedFreshQuery:
    """经点时刻 IDF 加权、温层与规格解析后的查询特征向量。"""

    request_id: str
    normalized_query: str
    as_of_ts: int
    tokens: tuple[str, ...]
    term_idf_weights: dict[str, float]
    temp_intent: TempIntentHint
    pack_spec: PackSpec
    eligible_doc_count: int
    excluded_future_doc_count: int
    feature_hash: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "normalized_query": self.normalized_query,
            "as_of_ts": self.as_of_ts,
            "tokens": list(self.tokens),
            "term_idf_weights": {k: round(v, 6) for k, v in self.term_idf_weights.items()},
            "temp_intent": self.temp_intent.to_dict(),
            "pack_spec": self.pack_spec.to_dict(),
            "eligible_doc_count": self.eligible_doc_count,
            "excluded_future_doc_count": self.excluded_future_doc_count,
            "feature_hash": self.feature_hash,
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "EncodedFreshQuery":
        return cls(
            request_id=str(payload.get("request_id", "")),
            normalized_query=str(payload.get("normalized_query", "")),
            as_of_ts=int(payload.get("as_of_ts", 0)),
            tokens=tuple(str(t) for t in payload.get("tokens", ())),
            term_idf_weights={
                str(k): float(v) for k, v in dict(payload.get("term_idf_weights", {})).items()
            },
            temp_intent=TempIntentHint.from_dict(dict(payload.get("temp_intent", {}))),
            pack_spec=PackSpec.from_dict(dict(payload.get("pack_spec", {}))),
            eligible_doc_count=int(payload.get("eligible_doc_count", 0)),
            excluded_future_doc_count=int(payload.get("excluded_future_doc_count", 0)),
            feature_hash=str(payload.get("feature_hash", "")),
            warnings=tuple(str(w) for w in payload.get("warnings", ())),
        )
