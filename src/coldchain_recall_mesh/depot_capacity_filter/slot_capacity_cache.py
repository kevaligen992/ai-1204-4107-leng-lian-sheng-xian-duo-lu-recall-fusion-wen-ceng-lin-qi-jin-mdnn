"""前置仓温层槽位与冷媒车厢载重评估器及策略哈希缓存失效算法（TRAP-54）。"""

from __future__ import annotations

from dataclasses import dataclass

from coldchain_recall_mesh.depot_capacity_filter.contracts import (
    DepotGateVerdict,
    DepotSlotState,
    VehicleColdPolicy,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate


@dataclass(frozen=True)
class ZoneEligibilitySnapshot:
    """按 (depot_id, temp_zone, policy_hash, state_version) 缓存的温层槽位准入基线。"""

    depot_id: str
    temp_zone: str
    policy_hash: str
    state_version: int
    slot_available: bool
    remaining_slots: int
    effective_coldpack_remaining_kg: float
    slot_headroom_ratio: float
    surge_block: bool
    base_reason: str


class PolicyVersionedSlotCache:
    """基于 policy_hash + state_version 复合键的容量评估缓存（TRAP-54）。

    当策略参数变化（导致 policy_hash 变更）或仓库槽位更新（导致 state_version 递增）时，
    旧缓存条目自动失效并被清理，彻底杜绝过期容量判断放行满载仓或误杀已扩容仓。
    """

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max(16, int(max_entries))
        self._entries: dict[tuple[str, str, str, int], ZoneEligibilitySnapshot] = {}
        self.hits = 0
        self.misses = 0
        self.invalidations = 0

    def _evict_stale_for_depot_zone(
        self,
        depot_id: str,
        temp_zone: str,
        current_policy_hash: str,
        current_version: int,
    ) -> None:
        stale_keys = [
            key
            for key in self._entries
            if key[0] == depot_id
            and key[1] == temp_zone
            and (key[2] != current_policy_hash or key[3] != current_version)
        ]
        for key in stale_keys:
            del self._entries[key]
            self.invalidations += 1

    def get_or_compute(
        self,
        slot_state: DepotSlotState,
        policy: VehicleColdPolicy,
    ) -> tuple[ZoneEligibilitySnapshot, bool]:
        policy_hash = policy.compute_policy_hash()
        self._evict_stale_for_depot_zone(
            depot_id=slot_state.depot_id,
            temp_zone=slot_state.temp_zone,
            current_policy_hash=policy_hash,
            current_version=slot_state.state_version,
        )
        cache_key = (
            slot_state.depot_id,
            slot_state.temp_zone,
            policy_hash,
            slot_state.state_version,
        )
        cached = self._entries.get(cache_key)
        if cached is not None:
            self.hits += 1
            return cached, True

        self.misses += 1
        snapshot = compute_zone_eligibility_snapshot(slot_state, policy, policy_hash)
        if len(self._entries) >= self._max_entries:
            oldest_key = next(iter(self._entries))
            del self._entries[oldest_key]
        self._entries[cache_key] = snapshot
        return snapshot, False

    def invalidate_depot_zone(self, depot_id: str, temp_zone: str) -> int:
        """主动失效指定前置仓与温层的全部缓存项。"""
        keys = [k for k in self._entries if k[0] == depot_id and k[1] == temp_zone]
        for key in keys:
            del self._entries[key]
            self.invalidations += 1
        return len(keys)

    def stats(self) -> dict[str, int]:
        return {
            "entries": len(self._entries),
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
        }


def compute_zone_eligibility_snapshot(
    slot_state: DepotSlotState,
    policy: VehicleColdPolicy,
    policy_hash: str,
) -> ZoneEligibilitySnapshot:
    """计算前置仓单温层在当前策略与实时负载下的可用槽位、冷媒余量及高温限流标记。"""
    reserved = max(0, int(policy.reserved_slot_floor))
    if policy.summer_surge_active and slot_state.temp_zone in {"frozen", "chilled"}:
        # 高温高峰期间额外保留 1 个冷链应急补冰槽位
        reserved += 1

    usable_slots = max(0, slot_state.max_slots - reserved)
    remaining_slots = usable_slots - slot_state.used_slots

    effective_cap_kg = min(slot_state.coldpack_capacity_kg, policy.max_coldpack_kg)
    if slot_state.temp_zone == "frozen":
        effective_cap_kg = min(
            slot_state.coldpack_capacity_kg,
            policy.max_coldpack_kg * max(0.1, min(1.0, policy.max_frozen_ratio)),
        )
    remaining_kg = round(effective_cap_kg - slot_state.coldpack_used_kg, 4)

    surge_block = (
        policy.summer_surge_active
        and slot_state.temp_zone == "frozen"
        and slot_state.ambient_temp_c >= 36.0
        and remaining_slots <= 1
    )

    if surge_block:
        base_reason = "SUMMER_COLD_SURGE_LIMIT"
        slot_ok = False
    elif remaining_slots <= 0:
        base_reason = "DEPOT_SLOT_FULL"
        slot_ok = False
    elif remaining_kg <= 0.0:
        base_reason = "VEHICLE_COLD_CAP"
        slot_ok = False
    else:
        base_reason = "DEPOT_CAPACITY_OK"
        slot_ok = True

    denom = max(usable_slots, 1)
    headroom_ratio = max(0.0, min(1.0, remaining_slots / float(denom)))
    return ZoneEligibilitySnapshot(
        depot_id=slot_state.depot_id,
        temp_zone=slot_state.temp_zone,
        policy_hash=policy_hash,
        state_version=slot_state.state_version,
        slot_available=slot_ok,
        remaining_slots=remaining_slots,
        effective_coldpack_remaining_kg=remaining_kg,
        slot_headroom_ratio=headroom_ratio,
        surge_block=surge_block,
        base_reason=base_reason,
    )


def evaluate_candidate_depot_capacity(
    candidate: FusedCandidate,
    slot_state: DepotSlotState | None,
    policy: VehicleColdPolicy,
    cache: PolicyVersionedSlotCache,
) -> DepotGateVerdict:
    """结合策略版本化缓存与单品重量校核前置仓及冷媒车厢运力。"""
    policy_hash = policy.compute_policy_hash()
    if slot_state is None:
        return DepotGateVerdict(
            sku_id=candidate.sku_id,
            lot_id=candidate.lot_id,
            depot_id=candidate.depot_id,
            temp_zone=candidate.temp_zone,
            passed=False,
            reason_code="DEPOT_ZONE_UNCONFIGURED",
            headroom_score=0.0,
            remaining_slots=0,
            remaining_coldpack_kg=0.0,
            policy_hash=policy_hash,
            state_version=0,
            cache_hit=False,
        )

    snap, cache_hit = cache.get_or_compute(slot_state=slot_state, policy=policy)
    if not snap.slot_available:
        return DepotGateVerdict(
            sku_id=candidate.sku_id,
            lot_id=candidate.lot_id,
            depot_id=candidate.depot_id,
            temp_zone=candidate.temp_zone,
            passed=False,
            reason_code=snap.base_reason,
            headroom_score=0.0,
            remaining_slots=snap.remaining_slots,
            remaining_coldpack_kg=snap.effective_coldpack_remaining_kg,
            policy_hash=snap.policy_hash,
            state_version=snap.state_version,
            cache_hit=cache_hit,
        )

    # 冻品/冷藏品计入单件冷媒包等效载重（冻品需附带 1.25x 冰袋配重）
    weight_factor = 1.25 if candidate.temp_zone == "frozen" else (1.10 if candidate.temp_zone == "chilled" else 1.0)
    required_coldpack_kg = max(0.05, candidate.unit_weight_kg * weight_factor)
    if required_coldpack_kg > snap.effective_coldpack_remaining_kg:
        return DepotGateVerdict(
            sku_id=candidate.sku_id,
            lot_id=candidate.lot_id,
            depot_id=candidate.depot_id,
            temp_zone=candidate.temp_zone,
            passed=False,
            reason_code="VEHICLE_COLD_CAP",
            headroom_score=0.0,
            remaining_slots=snap.remaining_slots,
            remaining_coldpack_kg=snap.effective_coldpack_remaining_kg,
            policy_hash=snap.policy_hash,
            state_version=snap.state_version,
            cache_hit=cache_hit,
        )

    weight_headroom = max(
        0.0,
        min(
            1.0,
            (snap.effective_coldpack_remaining_kg - required_coldpack_kg)
            / max(policy.max_coldpack_kg, 1.0),
        ),
    )
    headroom_score = round(0.6 * snap.slot_headroom_ratio + 0.4 * weight_headroom, 4)
    return DepotGateVerdict(
        sku_id=candidate.sku_id,
        lot_id=candidate.lot_id,
        depot_id=candidate.depot_id,
        temp_zone=candidate.temp_zone,
        passed=True,
        reason_code="DEPOT_CAPACITY_OK",
        headroom_score=headroom_score,
        remaining_slots=snap.remaining_slots,
        remaining_coldpack_kg=round(snap.effective_coldpack_remaining_kg - required_coldpack_kg, 4),
        policy_hash=snap.policy_hash,
        state_version=snap.state_version,
        cache_hit=cache_hit,
    )
