"""M5 前置仓冷链槽位负载过滤与策略哈希缓存失效（TRAP-54）单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState, VehicleColdPolicy
from coldchain_recall_mesh.depot_capacity_filter.service import DepotCapacityFilterService
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate


def _fused(sku_id: str, temp_zone: str, weight_kg: float = 0.5, depot_id: str = "depot-1") -> FusedCandidate:
    return FusedCandidate(
        sku_id=sku_id,
        lot_id=f"LOT-{sku_id}",
        depot_id=depot_id,
        title=sku_id,
        temp_zone=temp_zone,
        fused_score=0.82,
        rrf_component=0.79,
        lse_calibrated_prob=0.55,
        channel_ranks={"bm25": 1},
        channel_calibrated_scores={"bm25": 0.55},
        pack_grams=weight_kg * 1000.0,
        unit_weight_kg=weight_kg,
        base_margin=0.25,
        relevance_grade=2,
    )


class TestDepotCapacityFilter(unittest.TestCase):
    """验证前置仓槽位门禁、冷媒载重限制与策略哈希/版本缓存失效。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_depot_")
        self.db = MeshStateDB(Path(self._tmp.name) / "depot.sqlite3")
        self.policy = VehicleColdPolicy(
            policy_id="coldpack-v2",
            max_coldpack_kg=18.0,
            max_frozen_ratio=0.65,
            reserved_slot_floor=1,
            summer_surge_active=False,
        )
        self.service = DepotCapacityFilterService(state_db=self.db, policy=self.policy)
        self.service.upsert_depot_slot(
            DepotSlotState(
                depot_id="depot-1",
                temp_zone="frozen",
                max_slots=10,
                used_slots=7,
                coldpack_capacity_kg=16.0,
                coldpack_used_kg=5.0,
                ambient_temp_c=37.0,
            ),
            updated_at=1733290000,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_policy_hash_change_invalidates_stale_cache_immediately_trap_54(self) -> None:
        """TRAP-54：策略参数变化产生新 policy_hash，旧缓存立刻失效并重新裁决。"""
        cand = _fused("SKU-SHRIMP", "frozen", weight_kg=0.8)

        first = self.service.filter_by_depot_capacity([cand])
        self.assertEqual(len(first.passed_verdicts), 1)
        self.assertEqual(first.cache_misses, 1)
        old_hash = first.policy_hash

        # 相同策略和版本二次评估命中缓存
        second = self.service.filter_by_depot_capacity([cand])
        self.assertEqual(second.cache_hits, 1)

        # 切换为高温高峰限流策略（reserved_slot_floor=2 且 summer_surge_active=True）
        strict_policy = VehicleColdPolicy(
            policy_id="coldpack-v2",
            max_coldpack_kg=18.0,
            max_frozen_ratio=0.65,
            reserved_slot_floor=2,
            summer_surge_active=True,
        )
        new_hash = self.service.update_policy(strict_policy)
        self.assertNotEqual(old_hash, new_hash)

        third = self.service.filter_by_depot_capacity([cand])
        self.assertEqual(third.cache_hits, 0)
        self.assertEqual(third.cache_misses, 1)
        self.assertEqual(len(third.rejected_verdicts), 1)
        self.assertEqual(third.rejected_verdicts[0].reason_code, "SUMMER_COLD_SURGE_LIMIT")
        self.assertGreaterEqual(self.service.cache_stats()["invalidations"], 1)

    def test_slot_upsert_bumps_state_version_and_blocks_overloaded_depot(self) -> None:
        """更新 SQLite WAL 槽位负载后 state_version 递增，旧通过缓存失效并立即拦截满载仓。"""
        cand = _fused("SKU-STEAK", "frozen", weight_kg=0.5)
        before = self.service.filter_by_depot_capacity([cand])
        self.assertEqual(len(before.passed_verdicts), 1)
        self.assertEqual(before.passed_verdicts[0].state_version, 1)

        updated = self.service.upsert_depot_slot(
            DepotSlotState(
                depot_id="depot-1",
                temp_zone="frozen",
                max_slots=10,
                used_slots=9,  # reserved_slot_floor=1 -> usable=9 -> remaining=0
                coldpack_capacity_kg=16.0,
                coldpack_used_kg=5.0,
                ambient_temp_c=24.0,
            ),
            updated_at=1733290100,
        )
        self.assertEqual(updated.state_version, 2)

        after = self.service.filter_by_depot_capacity([cand])
        self.assertEqual(len(after.rejected_verdicts), 1)
        self.assertEqual(after.rejected_verdicts[0].reason_code, "DEPOT_SLOT_FULL")
        self.assertEqual(after.rejected_verdicts[0].state_version, 2)

    def test_heavy_frozen_item_exceeding_remaining_coldpack_weight_rejected(self) -> None:
        """冻品附带 1.25x 冰袋等效载重超过剩余冷媒额度时触发 VEHICLE_COLD_CAP。"""
        # effective frozen cap = min(16.0, 18.0 * 0.65 = 11.7) = 11.7; used=5.0 -> remaining=6.7kg
        heavy_cand = _fused("SKU-BULK-MEAT", "frozen", weight_kg=6.0)  # 6.0 * 1.25 = 7.5 > 6.7
        res = self.service.filter_by_depot_capacity([heavy_cand])
        self.assertEqual(len(res.rejected_verdicts), 1)
        self.assertEqual(res.rejected_verdicts[0].reason_code, "VEHICLE_COLD_CAP")

    def test_unconfigured_depot_zone_is_safely_rejected(self) -> None:
        """未在 SQLite WAL 中登记的仓配温区被标记为 DEPOT_ZONE_UNCONFIGURED。"""
        missing = _fused("SKU-AMBIENT", "ambient", weight_kg=0.5, depot_id="depot-unconfigured")
        res = self.service.filter_by_depot_capacity([missing])
        self.assertEqual(len(res.rejected_verdicts), 1)
        self.assertEqual(res.rejected_verdicts[0].reason_code, "DEPOT_ZONE_UNCONFIGURED")

    def test_get_depot_statuses_filters_by_depot_id(self) -> None:
        """支持按 depot_id 过滤读取 SQLite WAL 前置仓槽位状态。"""
        self.service.upsert_depot_slot(
            DepotSlotState("depot-2", "chilled", 12, 3, 15.0, 2.0, 22.0),
            updated_at=1733290200,
        )
        all_rows = self.service.get_depot_statuses()
        only_d2 = self.service.get_depot_statuses(depot_id="depot-2")
        self.assertEqual(len(all_rows), 2)
        self.assertEqual(len(only_d2), 1)
        self.assertEqual(only_d2[0].depot_id, "depot-2")


if __name__ == "__main__":
    unittest.main()
