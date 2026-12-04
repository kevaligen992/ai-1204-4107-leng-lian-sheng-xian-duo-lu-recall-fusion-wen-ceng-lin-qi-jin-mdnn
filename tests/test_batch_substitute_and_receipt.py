"""批次替补归并、提交生效状态一致性与回执幂等单元测试。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState, VehicleColdPolicy
from coldchain_recall_mesh.depot_capacity_filter.service import DepotCapacityFilterService
from coldchain_recall_mesh.expiry_embargo_gate.contracts import EmbargoDirective
from coldchain_recall_mesh.expiry_embargo_gate.service import ExpiryEmbargoGateService
from coldchain_recall_mesh.fresh_query_encoder.service import FreshQueryEncoderService
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import (
    PipelineRecallRequest,
    RerankWeights,
)
from coldchain_recall_mesh.fulfillment_rank_bridge.service import FulfillmentRankBridgeService
from coldchain_recall_mesh.multi_channel_fusion.contracts import ChannelCandidate
from coldchain_recall_mesh.multi_channel_fusion.service import MultiChannelFusionService
from coldchain_recall_mesh.recall_drop_ledger.service import RecallDropLedgerService
from coldchain_recall_mesh.temp_zone_validator.service import TempZoneValidatorService


class TestBatchSubstituteAndConsistency(unittest.TestCase):
    """覆盖旧批禁售下的新鲜替补批可履约、并发生效状态一致与重试幂等。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_batch_substitute_")
        self.db = MeshStateDB(Path(self._tmp.name) / "mesh.sqlite3")
        self.bridge = FulfillmentRankBridgeService(
            query_encoder=FreshQueryEncoderService(),
            channel_fusion=MultiChannelFusionService(),
            thermal_validator=TempZoneValidatorService(),
            expiry_gate=ExpiryEmbargoGateService(
                self.db, buffer_by_zone={"frozen": 21600, "chilled": 14400, "ambient": 7200}
            ),
            depot_filter=DepotCapacityFilterService(self.db, VehicleColdPolicy()),
            drop_ledger=RecallDropLedgerService(self.db),
            rerank_weights=RerankWeights(0.55, 0.20, 0.15, 0.10),
            state_db=self.db,
        )
        self.bridge.bootstrap_scenario(
            {
                "as_of_ts": 1733290000,
                "corpus_docs": [
                    {"doc_id": "d1", "sku_id": "SKU-SHRIMP", "title": "冷冻黑虎虾仁 500g", "temp_zone": "frozen", "indexed_at": 1733200000},
                ],
                "thermal_mesh_nodes": [
                    {
                        "depot_id": "depot-1",
                        "supported_zones": ["frozen", "chilled", "ambient"],
                        "insulated_pack_available": True,
                        "estimated_transit_min": 20.0,
                        "ambient_temp_c": 23.0,
                    }
                ],
                "thermal_rules": [],
                "batch_lots": [
                    # 临期旧批：剩余 12000s，落入冷藏 21600s 缓冲带
                    {"lot_id": "LOT-OLD", "sku_id": "SKU-SHRIMP", "temp_zone": "frozen", "mfg_ts": 1732900000, "exp_ts": 1733302000},
                    # 新鲜替补批：充足余量
                    {"lot_id": "LOT-FRESH", "sku_id": "SKU-SHRIMP", "temp_zone": "frozen", "mfg_ts": 1733200000, "exp_ts": 1735000000},
                ],
                "depot_slots": [
                    {"depot_id": "depot-1", "temp_zone": "frozen", "max_slots": 10, "used_slots": 2, "coldpack_capacity_kg": 16.0, "coldpack_used_kg": 2.0},
                ],
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _shrimp_candidates(self) -> list[ChannelCandidate]:
        # 同一 SKU 同仓两条候选：临期旧批与新鲜替补批
        return [
            ChannelCandidate("SKU-SHRIMP", "LOT-OLD", "depot-1", "冷冻黑虎虾仁 500g", "frozen", "bm25", 25.0, relevance_grade=3),
            ChannelCandidate("SKU-SHRIMP", "LOT-FRESH", "depot-1", "冷冻黑虎虾仁 500g", "frozen", "bm25", 24.0, relevance_grade=3),
        ]

    def test_near_expiry_old_lot_blocked_but_fresh_substitute_still_fulfillable(self) -> None:
        """临期旧批被 M4 拦截，新鲜替补批仍可履约，且融合秩仍按商品稳定（单条输出）。"""
        resp = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-sub", "冷冻黑虎虾仁 500g", 1733290000, "depot-1", top_k=5),
            self._shrimp_candidates(),
            replay_cached_receipt=False,
        )
        lots = [item.lot_id for item in resp.fulfillable_items]
        self.assertEqual(lots, ["LOT-FRESH"])
        self.assertEqual(len(lots), 1)

        diag = resp.batch_merge_diagnostics
        self.assertEqual(diag.merge_stage, "after_expiry_embargo_gate_before_depot_capacity_filter")
        self.assertEqual(diag.batch_candidates_before_merge, 2)
        self.assertEqual(diag.sku_candidates_after_merge, 1)
        self.assertEqual(diag.substitute_recovered_sku_count, 1)
        decision = diag.decisions[0]
        self.assertEqual(decision.selected_lot_id, "LOT-FRESH")
        self.assertIn("LOT-OLD", decision.blocked_lot_ids)
        self.assertIn("SUBSTITUTE_RECOVERED", decision.rationale)
        self.assertIn("NEAR_EXPIRY_BUFFER", resp.funnel_attribution.drops_by_reason)

    def test_embargo_old_lot_only_leaves_fresh_substitute_fulfillable(self) -> None:
        """禁售旧批后，替补助新批仍通过并被选为代表批次。"""
        self.bridge.expiry_gate.publish_embargo(
            EmbargoDirective("LOT-OLD", "SKU-SHRIMP", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733290000)
        )
        resp = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-emb-sub", "冷冻黑虎虾仁 500g", 1733290100, "depot-1"),
            self._shrimp_candidates(),
            replay_cached_receipt=False,
        )
        self.assertEqual([i.lot_id for i in resp.fulfillable_items], ["LOT-FRESH"])
        self.assertIn("BATCH_EMBARGO_LOCK", resp.funnel_attribution.drops_by_reason)
        self.assertIn("SUBSTITUTE_RECOVERED", resp.batch_merge_diagnostics.decisions[0].rationale)

    def test_all_lots_blocked_sku_disappears_with_reason(self) -> None:
        """整 SKU 通配禁售会封锁全部批次，该 SKU 从可履约集消失并合并诊断标注全批拦截。"""
        self.bridge.expiry_gate.publish_embargo(
            EmbargoDirective("*", "SKU-SHRIMP", "SKU_GLOBAL_EMBARGO_LOCK", "CRITICAL", 1733290000)
        )
        resp = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-all-block", "冷冻黑虎虾仁 500g", 1733290100, "depot-1"),
            self._shrimp_candidates(),
            replay_cached_receipt=False,
        )
        self.assertEqual(resp.fulfillable_items, ())
        decision = resp.batch_merge_diagnostics.decisions[0]
        self.assertEqual(decision.selected_lot_id, "")
        self.assertEqual(set(decision.blocked_lot_ids), {"LOT-OLD", "LOT-FRESH"})
        self.assertEqual(decision.rationale, "ALL_LOTS_BLOCKED_BY_BATCH_GATE")

    def test_published_embargo_uses_single_effective_state_for_whole_request(self) -> None:
        """请求入口读取的生效快照贯穿整条漏斗：清单与校验和同源，结果不半新半旧。"""
        snapshot = self.bridge.expiry_gate.read_effective_state()
        self.assertEqual(snapshot.embargo_checksum, self.db.compute_embargo_checksum())

        self.bridge.expiry_gate.publish_embargo(
            EmbargoDirective("LOT-OLD", "SKU-SHRIMP", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733290000)
        )
        resp = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-one-state", "冷冻黑虎虾仁 500g", 1733290100, "depot-1"),
            self._shrimp_candidates(),
            replay_cached_receipt=False,
        )
        # 本次结果回执中的校验和必须与 M4 裁决所用快照一致
        self.assertEqual(resp.receipt.embargo_checksum, resp.funnel_attribution.embargo_checksum)
        self.assertEqual(resp.receipt.embargo_checksum, self.db.compute_embargo_checksum())

    def test_retry_same_request_id_reuses_receipt_without_new_ledger_records(self) -> None:
        """同一 request_id 重试返回同一回执且不新增拦截记录。"""
        req = PipelineRecallRequest("req-retry", "冷冻黑虎虾仁 500g", 1733290100, "depot-1")
        self.bridge.expiry_gate.publish_embargo(
            EmbargoDirective("LOT-OLD", "SKU-SHRIMP", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733290000)
        )
        first = self.bridge.execute_recall_pipeline(req, self._shrimp_candidates())
        ledger_after_first = self.bridge.drop_ledger.summarize_funnel().total_records

        second = self.bridge.execute_recall_pipeline(req, self._shrimp_candidates())
        self.assertTrue(second.receipt.idempotent_reuse)
        self.assertEqual(second.receipt.receipt_digest, first.receipt.receipt_digest)
        self.assertEqual(second.receipt.request_fingerprint, first.receipt.request_fingerprint)
        self.assertEqual(
            [i.lot_id for i in second.fulfillable_items],
            [i.lot_id for i in first.fulfillable_items],
        )
        self.assertEqual(
            self.bridge.drop_ledger.summarize_funnel().total_records,
            ledger_after_first,
        )

    def test_reused_request_id_with_different_payload_is_rejected(self) -> None:
        """同一 request_id 携带不同请求内容时拒绝返回错配回执。"""
        req = PipelineRecallRequest("req-conflict", "冷冻黑虎虾仁 500g", 1733290100, "depot-1")
        self.bridge.execute_recall_pipeline(req, self._shrimp_candidates())
        other = PipelineRecallRequest("req-conflict", "冰鲜三文鱼 300g", 1733290100, "depot-1")
        with self.assertRaises(ValueError):
            self.bridge.execute_recall_pipeline(other, self._shrimp_candidates())

    def test_receipt_persisted_and_queryable(self) -> None:
        """回执落库后可按 request_id 查询，内容与响应一致。"""
        req = PipelineRecallRequest("req-receipt", "冷冻黑虎虾仁 500g", 1733290100, "depot-1")
        resp = self.bridge.execute_recall_pipeline(req, self._shrimp_candidates())
        record = self.db.get_recall_receipt("req-receipt")
        self.assertIsNotNone(record)
        self.assertEqual(record.receipt_digest, resp.receipt.receipt_digest)
        self.assertEqual(record.embargo_checksum, resp.receipt.embargo_checksum)
        replay = json.loads(record.response_json)
        self.assertEqual(replay["receipt"]["status"], "FULFILLABLE")
        self.assertEqual(replay["receipt"]["fulfillable_lot_ids"], ["LOT-FRESH"])

    def test_concurrent_retries_write_drop_records_only_once(self) -> None:
        """多个线程并发以同一 request_id 调用时，仅一次执行管线，台账只记一次拦截。"""
        self.bridge.expiry_gate.publish_embargo(
            EmbargoDirective("LOT-OLD", "SKU-SHRIMP", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733290000)
        )
        req = PipelineRecallRequest("req-concurrent", "冷冻黑虎虾仁 500g", 1733290100, "depot-1")
        results: list[object] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(6)

        def worker() -> None:
            barrier.wait()
            try:
                results.append(self.bridge.execute_recall_pipeline(req, self._shrimp_candidates()))
            except BaseException as exc:  # pragma: no cover - 记录并发异常
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 6)
        digests = {r.receipt.receipt_digest for r in results}
        self.assertEqual(len(digests), 1)
        self.assertEqual(sum(1 for r in results if not r.receipt.idempotent_reuse), 1)

        ledger = self.bridge.drop_ledger.query_drops(request_id="req-concurrent")
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0].reason_code, "BATCH_EMBARGO_LOCK")


if __name__ == "__main__":
    unittest.main()
