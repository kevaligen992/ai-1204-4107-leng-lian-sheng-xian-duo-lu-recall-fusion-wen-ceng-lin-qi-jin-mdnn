"""M7 跨阶段召回漏斗折损归因台账（SQLite WAL）单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotGateVerdict
from coldchain_recall_mesh.expiry_embargo_gate.contracts import EmbargoDirective, FreshnessVerdict
from coldchain_recall_mesh.expiry_embargo_gate.service import ExpiryEmbargoGateService
from coldchain_recall_mesh.recall_drop_ledger.service import RecallDropLedgerService
from coldchain_recall_mesh.temp_zone_validator.contracts import ThermalDecision


class TestRecallDropLedger(unittest.TestCase):
    """验证跨 M3/M4/M5 三阶段拦截原因写入、多维查询与版本校验和审计。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_ledger_")
        self.db = MeshStateDB(Path(self._tmp.name) / "ledger.sqlite3")
        self.embargo_svc = ExpiryEmbargoGateService(self.db)
        self.ledger = RecallDropLedgerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sample_rejects(self, checksum: str, policy_hash: str):
        t_rej = [
            ThermalDecision(
                sku_id="SKU-T1",
                lot_id="LOT-T1",
                depot_id="depot-1",
                required_zone="frozen",
                passed=False,
                reason_code="THERMAL_HAZARD_CONFLICT_BLOCK",
                winning_rule_id="R-HAZARD",
                winning_priority=100,
                thermal_margin_score=0.0,
                matched_rule_ids=("R-HAZARD", "R-ALLOW"),
            )
        ]
        e_rej = [
            FreshnessVerdict(
                sku_id="SKU-E1",
                lot_id="LOT-E1",
                depot_id="depot-1",
                passed=False,
                reason_code="BATCH_EMBARGO_LOCK",
                remaining_seconds=0,
                freshness_ratio=0.0,
                embargo_matched=True,
                embargo_checksum=checksum,
            )
        ]
        d_rej = [
            DepotGateVerdict(
                sku_id="SKU-D1",
                lot_id="LOT-D1",
                depot_id="depot-2",
                temp_zone="chilled",
                passed=False,
                reason_code="DEPOT_SLOT_FULL",
                headroom_score=0.0,
                remaining_slots=0,
                remaining_coldpack_kg=1.2,
                policy_hash=policy_hash,
                state_version=3,
                cache_hit=False,
            )
        ]
        return t_rej, e_rej, d_rej

    def test_records_drops_across_three_gate_modules_into_sqlite_wal(self) -> None:
        """一次记录写入涵盖 M3 温层、M4 禁售、M5 仓容三模块拦截明细。"""
        ck = self.embargo_svc.current_embargo_checksum()
        t_rej, e_rej, d_rej = self._sample_rejects(ck, "pol-hash-001")
        snap = self.ledger.record_stage_drops(
            request_id="req-led-1",
            query_text="冷冻虾仁",
            total_fused_input=6,
            survived_count=3,
            thermal_rejects=t_rej,
            expiry_rejects=e_rej,
            depot_rejects=d_rej,
            embargo_checksum=ck,
            policy_hash="pol-hash-001",
            recorded_at=1733290000,
        )
        self.assertEqual(snap.total_dropped, 3)
        self.assertEqual(snap.drops_by_stage["temp_zone_validator"], 1)
        self.assertEqual(snap.drops_by_stage["expiry_embargo_gate"], 1)
        self.assertEqual(snap.drops_by_stage["depot_capacity_filter"], 1)

    def test_query_drops_filters_by_stage_reason_and_depot(self) -> None:
        """支持按 stage_name、reason_code、depot_id 与 sku_id 组合过滤。"""
        ck = self.embargo_svc.current_embargo_checksum()
        t_rej, e_rej, d_rej = self._sample_rejects(ck, "pol-hash-002")
        self.ledger.record_stage_drops(
            "req-q1", "三文鱼", 5, 2, t_rej, e_rej, d_rej, ck, "pol-hash-002", 1733290010
        )

        only_depot2 = self.ledger.query_drops(depot_id="depot-2")
        self.assertEqual(len(only_depot2), 1)
        self.assertEqual(only_depot2[0].reason_code, "DEPOT_SLOT_FULL")

        only_embargo = self.ledger.query_drops(stage_name="expiry_embargo_gate", reason_code="BATCH_EMBARGO_LOCK")
        self.assertEqual(len(only_embargo), 1)
        self.assertEqual(only_embargo[0].sku_id, "SKU-E1")

    def test_summarize_funnel_aggregates_multiple_requests_and_checksums(self) -> None:
        """多次请求跨禁售版本变更后，台账汇总完整记录所有不同版本校验和。"""
        ck1 = self.embargo_svc.current_embargo_checksum()
        t1, e1, d1 = self._sample_rejects(ck1, "pol-1")
        self.ledger.record_stage_drops("req-1", "q1", 4, 1, t1, e1, d1, ck1, "pol-1", 1733290100)

        ck2 = self.embargo_svc.publish_embargo(
            EmbargoDirective("LOT-NEW", "SKU-NEW", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733290200)
        )
        t2, e2, d2 = self._sample_rejects(ck2, "pol-2")
        self.ledger.record_stage_drops("req-2", "q2", 4, 1, t2, e2, d2, ck2, "pol-2", 1733290300)

        summary = self.ledger.summarize_funnel()
        self.assertEqual(summary.total_records, 6)
        self.assertEqual(summary.distinct_requests, 2)
        self.assertEqual(summary.latest_embargo_checksum, ck2)
        self.assertEqual(len(summary.distinct_embargo_checksums), 2)

    def test_verify_ledger_integrity_detects_checksum_alignment_and_drift(self) -> None:
        """当台账最新记录与当前生效禁售校验和一致时 checksum_aligned=True，变更禁售后检测漂移。"""
        ck1 = self.embargo_svc.current_embargo_checksum()
        t1, e1, d1 = self._sample_rejects(ck1, "pol-1")
        self.ledger.record_stage_drops("req-int", "q", 4, 1, t1, e1, d1, ck1, "pol-1", 1733290400)

        aligned = self.ledger.verify_ledger_integrity()
        self.assertEqual(aligned["journal_mode"], "wal")
        self.assertTrue(aligned["checksum_aligned"])

        self.embargo_svc.publish_embargo(
            EmbargoDirective("LOT-DRIFT", "SKU-DRIFT", "BATCH_EMBARGO_LOCK", "HIGH", 1733290500)
        )
        drifted = self.ledger.verify_ledger_integrity()
        self.assertFalse(drifted["checksum_aligned"])

    def test_empty_drops_record_produces_zero_total_dropped_snapshot(self) -> None:
        """全部候选均通过门禁时，写入空折损列表返回 total_dropped=0 且不插入冗余行。"""
        ck = self.embargo_svc.current_embargo_checksum()
        snap = self.ledger.record_stage_drops(
            "req-clean", "苹果", 3, 3, (), (), (), ck, "pol-clean", 1733290600
        )
        self.assertEqual(snap.total_dropped, 0)
        self.assertEqual(self.ledger.summarize_funnel().total_records, 0)


if __name__ == "__main__":
    unittest.main()
