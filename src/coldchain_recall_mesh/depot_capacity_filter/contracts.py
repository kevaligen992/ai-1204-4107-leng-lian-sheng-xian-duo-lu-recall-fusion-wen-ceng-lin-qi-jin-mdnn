"""M5 前置仓冷链槽位与运力策略契约定义。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DepotSlotState:
    """前置仓单温层的实时槽位与冷媒载重状态（持久化于 SQLite WAL）。"""

    depot_id: str
    temp_zone: str
    max_slots: int
    used_slots: int
    coldpack_capacity_kg: float
    coldpack_used_kg: float
    ambient_temp_c: float = 24.0
    state_version: int = 1
    updated_at: int = 0

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DepotSlotState":
        return cls(
            depot_id=str(payload["depot_id"]),
            temp_zone=str(payload["temp_zone"]).lower(),
            max_slots=int(payload["max_slots"]),
            used_slots=int(payload["used_slots"]),
            coldpack_capacity_kg=float(payload["coldpack_capacity_kg"]),
            coldpack_used_kg=float(payload["coldpack_used_kg"]),
            ambient_temp_c=float(payload.get("ambient_temp_c", 24.0)),
            state_version=int(payload.get("state_version", 1)),
            updated_at=int(payload.get("updated_at", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "depot_id": self.depot_id,
            "temp_zone": self.temp_zone,
            "max_slots": self.max_slots,
            "used_slots": self.used_slots,
            "coldpack_capacity_kg": round(self.coldpack_capacity_kg, 3),
            "coldpack_used_kg": round(self.coldpack_used_kg, 3),
            "ambient_temp_c": round(self.ambient_temp_c, 2),
            "state_version": self.state_version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class VehicleColdPolicy:
    """配送车厢冷媒载重、冻品占比与保留槽位底线策略。"""

    policy_id: str = "coldpack-v2"
    max_coldpack_kg: float = 18.0
    max_frozen_ratio: float = 0.65
    reserved_slot_floor: int = 1
    summer_surge_active: bool = False

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "VehicleColdPolicy":
        return cls(
            policy_id=str(payload.get("policy_id", "coldpack-v2")),
            max_coldpack_kg=float(payload.get("max_coldpack_kg", 18.0)),
            max_frozen_ratio=float(payload.get("max_frozen_ratio", 0.65)),
            reserved_slot_floor=int(payload.get("reserved_slot_floor", 1)),
            summer_surge_active=bool(payload.get("summer_surge_active", False)),
        )

    def compute_policy_hash(self) -> str:
        """基于所有影响门禁裁决的策略字段生成确定性 SHA-256 策略哈希（TRAP-54）。"""
        canonical = json.dumps(
            {
                "policy_id": self.policy_id,
                "max_coldpack_kg": round(self.max_coldpack_kg, 4),
                "max_frozen_ratio": round(self.max_frozen_ratio, 4),
                "reserved_slot_floor": self.reserved_slot_floor,
                "summer_surge_active": self.summer_surge_active,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class DepotGateVerdict:
    """单候选 SKU 在前置仓槽位与冷媒运力门禁下的裁决结果。"""

    sku_id: str
    lot_id: str
    depot_id: str
    temp_zone: str
    passed: bool
    reason_code: str
    headroom_score: float
    remaining_slots: int
    remaining_coldpack_kg: float
    policy_hash: str
    state_version: int
    cache_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "depot_id": self.depot_id,
            "temp_zone": self.temp_zone,
            "passed": self.passed,
            "reason_code": self.reason_code,
            "headroom_score": round(self.headroom_score, 4),
            "remaining_slots": self.remaining_slots,
            "remaining_coldpack_kg": round(self.remaining_coldpack_kg, 3),
            "policy_hash": self.policy_hash,
            "state_version": self.state_version,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class DepotFilterSummary:
    """批量前置仓容量过滤汇总。"""

    passed_verdicts: tuple[DepotGateVerdict, ...]
    rejected_verdicts: tuple[DepotGateVerdict, ...]
    policy_hash: str
    cache_hits: int
    cache_misses: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed_count": len(self.passed_verdicts),
            "rejected_count": len(self.rejected_verdicts),
            "policy_hash": self.policy_hash,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "passed": [v.to_dict() for v in self.passed_verdicts],
            "rejected": [v.to_dict() for v in self.rejected_verdicts],
        }
