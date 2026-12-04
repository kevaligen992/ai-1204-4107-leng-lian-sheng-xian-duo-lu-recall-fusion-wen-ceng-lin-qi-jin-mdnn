"""M5 前置仓冷链容量过滤公开服务门面（SQLite WAL 持久化 + 策略哈希缓存）。"""

from __future__ import annotations

from typing import Any

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import (
    DepotFilterSummary,
    DepotGateVerdict,
    DepotSlotState,
    VehicleColdPolicy,
)
from coldchain_recall_mesh.depot_capacity_filter.slot_capacity_cache import (
    PolicyVersionedSlotCache,
    evaluate_candidate_depot_capacity,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate


class DepotCapacityFilterService:
    """持久化管理前置仓温层槽位与冷媒载重状态，并执行策略版本化缓存过滤。"""

    def __init__(
        self,
        state_db: MeshStateDB,
        policy: VehicleColdPolicy | None = None,
    ) -> None:
        self._db = state_db
        self._policy = policy or VehicleColdPolicy()
        self._cache = PolicyVersionedSlotCache()

    @classmethod
    def from_mesh_config(
        cls,
        state_db: MeshStateDB,
        mesh_cfg: dict[str, Any],
    ) -> "DepotCapacityFilterService":
        raw_policy = dict(mesh_cfg.get("default_vehicle_policy", {}))
        policy = VehicleColdPolicy.from_dict(raw_policy) if raw_policy else VehicleColdPolicy()
        return cls(state_db=state_db, policy=policy)

    @property
    def current_policy(self) -> VehicleColdPolicy:
        return self._policy

    def update_policy(self, new_policy: VehicleColdPolicy) -> str:
        """更新配送冷媒策略；新 policy_hash 自动触发后续查询失效旧缓存（TRAP-54）。"""
        self._policy = new_policy
        return self._policy.compute_policy_hash()

    def upsert_depot_slot(self, slot: DepotSlotState, updated_at: int) -> DepotSlotState:
        """写入或更新前置仓温层槽位状态，自动递增 state_version 并失效对应缓存。"""
        zone = slot.temp_zone.lower()
        with self._db.transaction() as conn:
            existing = conn.execute(
                """
                SELECT state_version FROM depot_zone_slots
                WHERE depot_id = ? AND temp_zone = ?
                """,
                (slot.depot_id, zone),
            ).fetchone()
            next_version = (int(existing["state_version"]) + 1) if existing else max(1, slot.state_version)
            conn.execute(
                """
                INSERT INTO depot_zone_slots (
                    depot_id, temp_zone, max_slots, used_slots,
                    coldpack_capacity_kg, coldpack_used_kg, ambient_temp_c,
                    state_version, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(depot_id, temp_zone) DO UPDATE SET
                    max_slots = excluded.max_slots,
                    used_slots = excluded.used_slots,
                    coldpack_capacity_kg = excluded.coldpack_capacity_kg,
                    coldpack_used_kg = excluded.coldpack_used_kg,
                    ambient_temp_c = excluded.ambient_temp_c,
                    state_version = excluded.state_version,
                    updated_at = excluded.updated_at
                """,
                (
                    slot.depot_id,
                    zone,
                    int(slot.max_slots),
                    int(slot.used_slots),
                    float(slot.coldpack_capacity_kg),
                    float(slot.coldpack_used_kg),
                    float(slot.ambient_temp_c),
                    next_version,
                    int(updated_at),
                ),
            )
        self._cache.invalidate_depot_zone(slot.depot_id, zone)
        return DepotSlotState(
            depot_id=slot.depot_id,
            temp_zone=zone,
            max_slots=slot.max_slots,
            used_slots=slot.used_slots,
            coldpack_capacity_kg=slot.coldpack_capacity_kg,
            coldpack_used_kg=slot.coldpack_used_kg,
            ambient_temp_c=slot.ambient_temp_c,
            state_version=next_version,
            updated_at=int(updated_at),
        )

    def get_depot_statuses(self, depot_id: str | None = None) -> list[DepotSlotState]:
        """从 SQLite WAL 读取前置仓各温层实时槽位与冷媒负载状态。"""
        with self._db.readonly() as conn:
            if depot_id:
                rows = conn.execute(
                    """
                    SELECT depot_id, temp_zone, max_slots, used_slots,
                           coldpack_capacity_kg, coldpack_used_kg, ambient_temp_c,
                           state_version, updated_at
                    FROM depot_zone_slots
                    WHERE depot_id = ?
                    ORDER BY temp_zone ASC
                    """,
                    (depot_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT depot_id, temp_zone, max_slots, used_slots,
                           coldpack_capacity_kg, coldpack_used_kg, ambient_temp_c,
                           state_version, updated_at
                    FROM depot_zone_slots
                    ORDER BY depot_id ASC, temp_zone ASC
                    """
                ).fetchall()
        return [
            DepotSlotState(
                depot_id=str(r["depot_id"]),
                temp_zone=str(r["temp_zone"]),
                max_slots=int(r["max_slots"]),
                used_slots=int(r["used_slots"]),
                coldpack_capacity_kg=float(r["coldpack_capacity_kg"]),
                coldpack_used_kg=float(r["coldpack_used_kg"]),
                ambient_temp_c=float(r["ambient_temp_c"]),
                state_version=int(r["state_version"]),
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]

    def filter_by_depot_capacity(
        self,
        candidates: list[FusedCandidate],
        override_policy: VehicleColdPolicy | None = None,
    ) -> DepotFilterSummary:
        """按当前 SQLite WAL 仓配槽位与冷媒车厢策略批量过滤候选。"""
        active_policy = override_policy or self._policy
        slots_by_key = {
            (item.depot_id, item.temp_zone): item for item in self.get_depot_statuses()
        }
        passed: list[DepotGateVerdict] = []
        rejected: list[DepotGateVerdict] = []
        hits = 0
        misses = 0

        for cand in candidates:
            slot_state = slots_by_key.get((cand.depot_id, cand.temp_zone.lower()))
            verdict = evaluate_candidate_depot_capacity(
                candidate=cand,
                slot_state=slot_state,
                policy=active_policy,
                cache=self._cache,
            )
            if verdict.cache_hit:
                hits += 1
            else:
                misses += 1
            if verdict.passed:
                passed.append(verdict)
            else:
                rejected.append(verdict)

        return DepotFilterSummary(
            passed_verdicts=tuple(passed),
            rejected_verdicts=tuple(rejected),
            policy_hash=active_policy.compute_policy_hash(),
            cache_hits=hits,
            cache_misses=misses,
        )

    def cache_stats(self) -> dict[str, int]:
        """返回容量评估缓存命中与失效统计。"""
        return self._cache.stats()
