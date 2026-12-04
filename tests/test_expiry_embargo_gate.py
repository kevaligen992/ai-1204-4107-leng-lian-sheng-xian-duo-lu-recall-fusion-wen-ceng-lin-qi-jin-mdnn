"""M4 半开保质期窗口 [mfg, exp)（TRAP-23）与 SQLite WAL 临期禁售门禁单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.expiry_embargo_gate.contracts import BatchLotRecord, EmbargoDirective
from coldchain_recall_mesh.expiry_embargo_gate.service import ExpiryEmbargoGateService
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate


def _cand(sku_id: str, lot_id: str, temp_zone: str = "chilled") -> FusedCandidate:
    return FusedCandidate(
        sku_id=sku_id,
        lot_id=lot_id,
        depot_id="depot-1",
        title=sku_id,
        temp_zone=temp_zone,
        fused_score=0.80,
        rrf_component=0.75,
        lse_calibrated_prob=0.50,
        channel_ranks={"bm25": 1},
        channel_calibrated_scores={"bm25": 0.50},
        pack_grams=500.0,
        unit_weight_kg=0.5,
        base_margin=0.25,
        relevance_grade=2,
    )


class TestExpiryEmbargoGate(unittest.TestCase):
    """验证半开鲜度时间窗边界语义与 SQLite WAL 批次禁售持久化。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_embargo_")
        self.db_path = Path(self._tmp.name) / "mesh.sqlite3"
        self.db = MeshStateDB(self.db_path)
        self.service = ExpiryEmbargoGateService(
            state_db=self.db,
            buffer_by_zone={"frozen": 21600, "chilled": 14400, "ambient": 7200},
        )
        self.service.register_lots(
            [
                {"lot_id": "LOT-FRESH", "sku_id": "SKU-FRESH", "temp_zone": "chilled", "mfg_ts": 100000, "exp_ts": 200000},
                {"lot_id": "LOT-EXACT-EXP", "sku_id": "SKU-EXP", "temp_zone": "ambient", "mfg_ts": 100000, "exp_ts": 150000},
                {"lot_id": "LOT-PRE-MFG", "sku_id": "SKU-PRE", "temp_zone": "chilled", "mfg_ts": 160000, "exp_ts": 220000},
                {"lot_id": "LOT-NEAR", "sku_id": "SKU-NEAR", "temp_zone": "chilled", "mfg_ts": 100000, "exp_ts": 160000},
            ]
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_open_window_rejects_exact_expiry_and_pre_mfg_trap_23(self) -> None:
        """TRAP-23：半开区间 [mfg_ts, exp_ts) 在 now_ts == mfg_ts 可售，now_ts == exp_ts 必须拦截。"""
        # 精确命中 mfg_ts 左闭边界（余量 100000s > 14400s）-> 放行
        res_left = self.service.evaluate_candidates([_cand("SKU-FRESH", "LOT-FRESH")], now_ts=100000)
        self.assertEqual(len(res_left.passed_verdicts), 1)
        self.assertEqual(res_left.passed_verdicts[0].reason_code, "FRESHNESS_OK")

        # 精确命中 exp_ts 右开边界（now_ts == exp_ts == 150000）-> 严格过期拦截
        res_right = self.service.evaluate_candidates([_cand("SKU-EXP", "LOT-EXACT-EXP", "ambient")], now_ts=150000)
        self.assertEqual(len(res_right.rejected_verdicts), 1)
        self.assertEqual(res_right.rejected_verdicts[0].reason_code, "EXPIRED_BOUNDARY")

        # 早于 mfg_ts（now_ts=150000 < mfg_ts=160000）-> 尚未到达起售窗拦截
        res_pre = self.service.evaluate_candidates([_cand("SKU-PRE", "LOT-PRE-MFG")], now_ts=150000)
        self.assertEqual(len(res_pre.rejected_verdicts), 1)
        self.assertEqual(res_pre.rejected_verdicts[0].reason_code, "PRE_MFG_NOT_RELEASED")

    def test_near_expiry_buffer_blocks_within_zone_threshold(self) -> None:
        """距到期不足冷藏 14400 秒临期缓冲带时触发 NEAR_EXPIRY_BUFFER。"""
        # exp_ts=160000, now_ts=150000 -> remaining=10000 <= 14400
        summary = self.service.evaluate_candidates([_cand("SKU-NEAR", "LOT-NEAR")], now_ts=150000)
        self.assertEqual(len(summary.rejected_verdicts), 1)
        self.assertEqual(summary.rejected_verdicts[0].reason_code, "NEAR_EXPIRY_BUFFER")

    def test_publish_and_lift_embargo_persists_in_sqlite_wal_and_updates_checksum(self) -> None:
        """发布与解除批次禁售会写入 SQLite WAL 并改变版本校验和，即时反映在评估中。"""
        self.assertEqual(self.db.get_journal_mode(), "wal")
        initial_ck = self.service.current_embargo_checksum()

        ck_after_pub = self.service.publish_embargo(
            EmbargoDirective(
                lot_id="LOT-FRESH",
                sku_id="SKU-FRESH",
                reason_code="BATCH_EMBARGO_LOCK",
                severity="CRITICAL",
                issued_at=140000,
                notes="质检抽检异味",
            )
        )
        self.assertNotEqual(initial_ck, ck_after_pub)

        blocked = self.service.evaluate_candidates([_cand("SKU-FRESH", "LOT-FRESH")], now_ts=150000)
        self.assertEqual(len(blocked.rejected_verdicts), 1)
        self.assertTrue(blocked.rejected_verdicts[0].embargo_matched)
        self.assertEqual(blocked.embargo_checksum, ck_after_pub)

        ck_after_lift = self.service.lift_embargo("LOT-FRESH", updated_at=150500)
        self.assertEqual(ck_after_lift, initial_ck)
        unblocked = self.service.evaluate_candidates([_cand("SKU-FRESH", "LOT-FRESH")], now_ts=150500)
        self.assertEqual(len(unblocked.passed_verdicts), 1)

    def test_wildcard_sku_embargo_blocks_all_lots_of_sku(self) -> None:
        """lot_id='*' 的全局 SKU 禁售指令可封锁该 SKU 下任意批次。"""
        self.service.publish_embargo(
            EmbargoDirective(
                lot_id="*",
                sku_id="SKU-FRESH",
                reason_code="SKU_GLOBAL_RECALL",
                severity="CRITICAL",
                issued_at=145000,
            )
        )
        res = self.service.evaluate_candidates([_cand("SKU-FRESH", "LOT-FRESH")], now_ts=150000)
        self.assertEqual(len(res.rejected_verdicts), 1)
        self.assertEqual(res.rejected_verdicts[0].reason_code, "SKU_GLOBAL_RECALL")

    def test_invalid_shelf_window_and_missing_lot_rejected(self) -> None:
        """exp_ts <= mfg_ts 的异常空窗或未登记批次号必须安全拦截。"""
        bad_lot = BatchLotRecord("LOT-BAD", "SKU-BAD", "chilled", mfg_ts=200000, exp_ts=190000)
        res = self.service.evaluate_candidates(
            [_cand("SKU-BAD", "LOT-BAD"), _cand("SKU-MISS", "LOT-NOT-FOUND")],
            now_ts=195000,
            override_lots={"LOT-BAD": bad_lot},
        )
        codes = {v.sku_id: v.reason_code for v in res.rejected_verdicts}
        self.assertEqual(codes["SKU-BAD"], "INVALID_SHELF_WINDOW")
        self.assertEqual(codes["SKU-MISS"], "LOT_METADATA_MISSING")


if __name__ == "__main__":
    unittest.main()
