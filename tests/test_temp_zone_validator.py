"""M3 温层履约网格兼容性与多规则冲突优先级仲裁单元测试（TRAP-19）。"""

from __future__ import annotations

import unittest

from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate
from coldchain_recall_mesh.temp_zone_validator.contracts import ThermalMeshNode, ThermalRuleSpec
from coldchain_recall_mesh.temp_zone_validator.service import TempZoneValidatorService


def _make_fused(sku_id: str, temp_zone: str, depot_id: str = "depot-1") -> FusedCandidate:
    return FusedCandidate(
        sku_id=sku_id,
        lot_id=f"LOT-{sku_id}",
        depot_id=depot_id,
        title=sku_id,
        temp_zone=temp_zone,
        fused_score=0.85,
        rrf_component=0.82,
        lse_calibrated_prob=0.60,
        channel_ranks={"bm25": 1},
        channel_calibrated_scores={"bm25": 0.60},
        pack_grams=500.0,
        unit_weight_kg=0.5,
        base_margin=0.28,
        relevance_grade=2,
    )


class TestTempZoneValidator(unittest.TestCase):
    """验证三温层网格兼容矩阵与多规则冲突确定性优先级仲裁。"""

    def setUp(self) -> None:
        self.node_full = ThermalMeshNode(
            depot_id="depot-1",
            supported_zones=("frozen", "chilled", "ambient"),
            insulated_pack_available=True,
            estimated_transit_min=20.0,
            ambient_temp_c=24.0,
            max_insulated_transit_min=35.0,
        )
        self.node_ambient_only = ThermalMeshNode(
            depot_id="depot-amb",
            supported_zones=("ambient",),
            insulated_pack_available=True,
            estimated_transit_min=25.0,
            ambient_temp_c=26.0,
            max_insulated_transit_min=35.0,
        )
        self.service = TempZoneValidatorService(
            mesh_nodes={"depot-1": self.node_full, "depot-amb": self.node_ambient_only}
        )

    def test_multi_rule_conflict_priority_is_order_invariant_trap_19(self) -> None:
        """TRAP-19：无论冲突规则以何种顺序注册，高优先级安全拦截恒压倒低优先级放行。"""
        cand = _make_fused("SKU-PASTE", "frozen", "depot-1")
        rule_allow = ThermalRuleSpec(
            rule_id="R-ALLOW-01",
            rule_kind="AMBIENT_TOLERANT_OVERRIDE",
            action="ALLOW",
            target_sku_id="SKU-PASTE",
            reason_code="ALLOW_OVERRIDE",
        )
        rule_block = ThermalRuleSpec(
            rule_id="R-HAZARD-99",
            rule_kind="MANDATORY_HAZARD_LOCK",
            action="BLOCK",
            target_sku_id="SKU-PASTE",
            reason_code="THERMAL_HAZARD_LOCK",
        )

        dec_forward = self.service.arbitrate_sku_rules(cand, override_rules=[rule_allow, rule_block])
        dec_reverse = self.service.arbitrate_sku_rules(cand, override_rules=[rule_block, rule_allow])

        self.assertFalse(dec_forward.passed)
        self.assertFalse(dec_reverse.passed)
        self.assertEqual(dec_forward.winning_rule_id, "R-HAZARD-99")
        self.assertEqual(dec_reverse.winning_rule_id, "R-HAZARD-99")
        self.assertEqual(dec_forward.reason_code, "THERMAL_HAZARD_LOCK")
        self.assertEqual(dec_forward.winning_priority, 100)

    def test_frozen_rejected_on_ambient_only_depot_even_with_insulation(self) -> None:
        """冻品在仅有常温区的仓配节点上不可降级放行，必须触发断链拦截。"""
        cand = _make_fused("SKU-ICE", "frozen", "depot-amb")
        dec = self.service.arbitrate_sku_rules(cand)
        self.assertFalse(dec.passed)
        self.assertEqual(dec.reason_code, "THERMAL_ZONE_UNSUPPORTED")

    def test_chilled_allows_insulated_fallback_within_transit_cap(self) -> None:
        """冷藏品在具备冰袋保温箱且在途时长受控的常温节点可走保温降级履约。"""
        cand = _make_fused("SKU-MILK", "chilled", "depot-amb")
        dec = self.service.arbitrate_sku_rules(cand)
        self.assertTrue(dec.passed)
        self.assertTrue(dec.requires_insulated_pack)
        self.assertEqual(dec.reason_code, "THERMAL_INSULATED_FALLBACK")
        self.assertGreater(dec.thermal_margin_score, 0.0)

    def test_transit_sla_timeout_blocks_long_haul_frozen_item(self) -> None:
        """在途配送时长超过冻品温控时限时被 TRANSIT_SLA_GUARD 拦截。"""
        slow_node = ThermalMeshNode(
            depot_id="depot-slow",
            supported_zones=("frozen", "chilled", "ambient"),
            insulated_pack_available=True,
            estimated_transit_min=58.0,
            ambient_temp_c=25.0,
        )
        cand = _make_fused("SKU-STEAK", "frozen", "depot-slow")
        dec = self.service.arbitrate_sku_rules(cand, mesh_node=slow_node)
        self.assertFalse(dec.passed)
        self.assertEqual(dec.reason_code, "THERMAL_TRANSIT_TIMEOUT")

    def test_batch_evaluation_counts_conflict_arbitrations_and_missing_node(self) -> None:
        """批量校验同时统计规则冲突仲裁次数并拦截缺失温层档案的仓库。"""
        self.service.register_rules(
            [
                {
                    "rule_id": "R-SUMMER-LOCK",
                    "rule_kind": "SUMMER_AMBIENT_SURGE_GUARD",
                    "action": "BLOCK",
                    "target_zone": "frozen",
                    "min_ambient_temp_c": 22.0,
                    "reason_code": "THERMAL_SUMMER_SURGE",
                }
            ]
        )
        cands = [
            _make_fused("SKU-OK-CHILLED", "chilled", "depot-1"),
            _make_fused("SKU-CONFLICT-FROZEN", "frozen", "depot-1"),
            _make_fused("SKU-UNKNOWN-DEPOT", "ambient", "depot-missing"),
        ]
        report = self.service.evaluate_thermal_mesh(cands)
        self.assertEqual(len(report.passed_decisions), 1)
        self.assertEqual(len(report.rejected_decisions), 2)
        self.assertEqual(report.conflict_arbitrations, 1)


if __name__ == "__main__":
    unittest.main()
