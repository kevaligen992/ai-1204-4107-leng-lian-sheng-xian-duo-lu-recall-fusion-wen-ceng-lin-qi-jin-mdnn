"""M3 温层履约网格校验与冲突仲裁契约定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ThermalZone(str, Enum):
    """社区生鲜标准三温层分类。"""

    FROZEN = "frozen"
    CHILLED = "chilled"
    AMBIENT = "ambient"

    @classmethod
    def parse(cls, value: str) -> "ThermalZone":
        cleaned = str(value).strip().lower()
        for zone in cls:
            if zone.value == cleaned:
                return zone
        raise ValueError(f"未知温层标识: {value}")


@dataclass(frozen=True)
class ThermalMeshNode:
    """前置仓与配送网格节点的温层履约能力档案。"""

    depot_id: str
    supported_zones: tuple[str, ...]
    insulated_pack_available: bool
    estimated_transit_min: float
    ambient_temp_c: float = 24.0
    max_insulated_transit_min: float = 40.0

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ThermalMeshNode":
        return cls(
            depot_id=str(payload["depot_id"]),
            supported_zones=tuple(str(z).lower() for z in payload.get("supported_zones", ("ambient",))),
            insulated_pack_available=bool(payload.get("insulated_pack_available", True)),
            estimated_transit_min=float(payload.get("estimated_transit_min", 30.0)),
            ambient_temp_c=float(payload.get("ambient_temp_c", 24.0)),
            max_insulated_transit_min=float(payload.get("max_insulated_transit_min", 40.0)),
        )


@dataclass(frozen=True)
class ThermalRuleSpec:
    """作用于指定 SKU 或温层的履约干预规则，用于多规则冲突优先级仲裁。"""

    rule_id: str
    rule_kind: str
    action: str  # "BLOCK" | "ALLOW_WITH_INSULATION" | "ALLOW"
    target_sku_id: str | None = None
    target_zone: str | None = None
    min_ambient_temp_c: float | None = None
    max_transit_min: float | None = None
    reason_code: str = "THERMAL_RULE_TRIGGERED"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ThermalRuleSpec":
        return cls(
            rule_id=str(payload["rule_id"]),
            rule_kind=str(payload["rule_kind"]),
            action=str(payload["action"]).upper(),
            target_sku_id=payload.get("target_sku_id"),
            target_zone=payload.get("target_zone"),
            min_ambient_temp_c=(
                float(payload["min_ambient_temp_c"])
                if payload.get("min_ambient_temp_c") is not None
                else None
            ),
            max_transit_min=(
                float(payload["max_transit_min"])
                if payload.get("max_transit_min") is not None
                else None
            ),
            reason_code=str(payload.get("reason_code", "THERMAL_RULE_TRIGGERED")),
        )


@dataclass(frozen=True)
class ThermalDecision:
    """单个候选 SKU 经过温层网格兼容与规则仲裁后的裁决结果。"""

    sku_id: str
    lot_id: str
    depot_id: str
    required_zone: str
    passed: bool
    reason_code: str
    winning_rule_id: str
    winning_priority: int
    thermal_margin_score: float
    matched_rule_ids: tuple[str, ...] = field(default_factory=tuple)
    requires_insulated_pack: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "depot_id": self.depot_id,
            "required_zone": self.required_zone,
            "passed": self.passed,
            "reason_code": self.reason_code,
            "winning_rule_id": self.winning_rule_id,
            "winning_priority": self.winning_priority,
            "thermal_margin_score": round(self.thermal_margin_score, 4),
            "matched_rule_ids": list(self.matched_rule_ids),
            "requires_insulated_pack": self.requires_insulated_pack,
        }


@dataclass(frozen=True)
class ThermalBatchReport:
    """批量温层网格校验汇总。"""

    passed_decisions: tuple[ThermalDecision, ...]
    rejected_decisions: tuple[ThermalDecision, ...]
    conflict_arbitrations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed_count": len(self.passed_decisions),
            "rejected_count": len(self.rejected_decisions),
            "conflict_arbitrations": self.conflict_arbitrations,
            "passed": [d.to_dict() for d in self.passed_decisions],
            "rejected": [d.to_dict() for d in self.rejected_decisions],
        }
