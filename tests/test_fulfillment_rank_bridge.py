"""M6 履约感知重排与零可履约/空候选集安全指标（TRAP-43）单元测试。"""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState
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


class TestFulfillmentRankBridge(unittest.TestCase):
    """验证履约重排桥接、跨门禁联动以及空/全过滤场景安全指标。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_bridge_")
        self.db = MeshStateDB(Path(self._tmp.name) / "bridge.sqlite3")
        self.encoder = FreshQueryEncoderService()
        self.fusion = MultiChannelFusionService()
        self.thermal = TempZoneValidatorService()
        self.expiry = ExpiryEmbargoGateService(self.db)
        self.depot = DepotCapacityFilterService(self.db)
        self.ledger = RecallDropLedgerService(self.db)
        self.bridge = FulfillmentRankBridgeService(
            query_encoder=self.encoder,
            channel_fusion=self.fusion,
            thermal_validator=self.thermal,
            expiry_gate=self.expiry,
            depot_filter=self.depot,
            drop_ledger=self.ledger,
            rerank_weights=RerankWeights(0.55, 0.20, 0.15, 0.10),
        )
        self.bridge.bootstrap_scenario(
            {
                "as_of_ts": 1733290000,
                "corpus_docs": [
                    {"doc_id": "d1", "sku_id": "SKU-A", "title": "冷冻黑虎虾仁 500g", "temp_zone": "frozen", "indexed_at": 1733200000},
                    {"doc_id": "d2", "sku_id": "SKU-B", "title": "冰鲜三文鱼 300g", "temp_zone": "chilled", "indexed_at": 1733210000},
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
                    {"lot_id": "LOT-A", "sku_id": "SKU-A", "temp_zone": "frozen", "mfg_ts": 1733000000, "exp_ts": 1735000000},
                    {"lot_id": "LOT-B", "sku_id": "SKU-B", "temp_zone": "chilled", "mfg_ts": 1733200000, "exp_ts": 1733500000},
                ],
                "depot_slots": [
                    {"depot_id": "depot-1", "temp_zone": "frozen", "max_slots": 10, "used_slots": 2, "coldpack_capacity_kg": 16.0, "coldpack_used_kg": 2.0},
                    {"depot_id": "depot-1", "temp_zone": "chilled", "max_slots": 10, "used_slots": 2, "coldpack_capacity_kg": 16.0, "coldpack_used_kg": 2.0},
                ],
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empty_candidate_pool_returns_zero_fulfillable_safe_metrics_trap_43(self) -> None:
        """TRAP-43：空候选池安全返回全零有限指标，无 ZeroDivisionError 与 NaN。"""
        req = PipelineRecallRequest("req-empty", "冷冻黑虎虾仁 500g", 1733290000, "depot-1", top_k=5)
        resp = self.bridge.execute_recall_pipeline(req, raw_candidates=[])

        self.assertEqual(len(resp.fulfillable_items), 0)
        self.assertTrue(resp.metrics.zero_fulfillable)
        self.assertEqual(resp.metrics.degraded_reason, "EMPTY_CANDIDATE_POOL")
        self.assertEqual(resp.metrics.ndcg_at_k, 0.0)
        self.assertEqual(resp.metrics.mrr, 0.0)
        self.assertTrue(math.isfinite(resp.metrics.fulfillable_ratio))

    def test_all_filtered_zero_fulfillable_returns_safe_metrics_trap_43(self) -> None:
        """TRAP-43：候选非空但全部被禁售/满载拦截时，安全返回 zero_fulfillable=True 与 0.0 指标。"""
        self.expiry.publish_embargo(
            EmbargoDirective("LOT-A", "SKU-A", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733289000)
        )
        self.depot.upsert_depot_slot(
            DepotSlotState("depot-1", "chilled", 10, 10, 16.0, 16.0, 25.0),
            updated_at=1733289500,
        )
        cands = [
            ChannelCandidate("SKU-A", "LOT-A", "depot-1", "冷冻黑虎虾仁", "frozen", "bm25", 22.0, relevance_grade=3),
            ChannelCandidate("SKU-B", "LOT-B", "depot-1", "冰鲜三文鱼", "chilled", "collab", 0.90, relevance_grade=2),
        ]
        req = PipelineRecallRequest("req-all-drop", "冷冻黑虎虾仁", 1733290000, "depot-1", top_k=5)
        resp = self.bridge.execute_recall_pipeline(req, raw_candidates=cands)

        self.assertEqual(resp.metrics.total_candidates, 2)
        self.assertEqual(resp.metrics.fulfillable_count, 0)
        self.assertTrue(resp.metrics.zero_fulfillable)
        self.assertEqual(resp.metrics.degraded_reason, "ALL_CANDIDATES_FILTERED_OUT")
        self.assertEqual(resp.metrics.ndcg_at_k, 0.0)
        self.assertEqual(resp.metrics.mrr, 0.0)
        self.assertEqual(resp.funnel_attribution.total_dropped, 2)

    def test_freshness_and_depot_headroom_participate_in_reranking(self) -> None:
        """融合分相近的两个候选，更高鲜度与仓容裕度的候选重排后居前。"""
        cands = [
            ChannelCandidate("SKU-A", "LOT-A", "depot-1", "冷冻黑虎虾仁", "frozen", "bm25", 20.0, relevance_grade=3),
            ChannelCandidate("SKU-B", "LOT-B", "depot-1", "冰鲜三文鱼", "chilled", "bm25", 20.0, relevance_grade=2),
        ]
        req = PipelineRecallRequest("req-rerank", "黑虎虾仁 三文鱼", 1733290000, "depot-1", top_k=5)
        resp = self.bridge.execute_recall_pipeline(req, raw_candidates=cands)
        self.assertEqual(len(resp.fulfillable_items), 2)
        self.assertEqual(resp.fulfillable_items[0].rank, 1)
        self.assertGreater(resp.fulfillable_items[0].final_score, resp.fulfillable_items[1].final_score)
        self.assertGreater(resp.metrics.ndcg_at_k, 0.0)
        self.assertEqual(resp.metrics.mrr, 1.0)

    def test_embargo_published_after_first_recall_blocks_sku_in_second_recall(self) -> None:
        """发布批次禁售后，同一桥接服务下一次召回立即将该 SKU 从结果集剔除并写入归因。"""
        cands = [
            ChannelCandidate("SKU-A", "LOT-A", "depot-1", "冷冻黑虎虾仁", "frozen", "bm25", 25.0, relevance_grade=3),
            ChannelCandidate("SKU-B", "LOT-B", "depot-1", "冰鲜三文鱼", "chilled", "collab", 0.85, relevance_grade=2),
        ]
        r1 = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-before", "黑虎虾仁", 1733290000, "depot-1", top_k=5), cands
        )
        self.assertIn("SKU-A", [i.sku_id for i in r1.fulfillable_items])

        self.expiry.publish_embargo(
            EmbargoDirective("LOT-A", "SKU-A", "BATCH_EMBARGO_LOCK", "CRITICAL", 1733290100)
        )
        r2 = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-after", "黑虎虾仁", 1733290200, "depot-1", top_k=5), cands
        )
        self.assertNotIn("SKU-A", [i.sku_id for i in r2.fulfillable_items])
        self.assertEqual([i.sku_id for i in r2.fulfillable_items], ["SKU-B"])
        self.assertEqual(r2.funnel_attribution.drops_by_reason.get("BATCH_EMBARGO_LOCK"), 1)

    def test_top_k_truncation_respects_requested_limit(self) -> None:
        """top_k 参数正确截断最终可履约输出条目并保持秩次连续。"""
        cands = [
            ChannelCandidate("SKU-A", "LOT-A", "depot-1", "冷冻黑虎虾仁", "frozen", "bm25", 25.0, relevance_grade=3),
            ChannelCandidate("SKU-B", "LOT-B", "depot-1", "冰鲜三文鱼", "chilled", "bm25", 18.0, relevance_grade=2),
        ]
        resp = self.bridge.execute_recall_pipeline(
            PipelineRecallRequest("req-topk", "冷冻黑虎虾仁", 1733290000, "depot-1", top_k=1), cands
        )
        self.assertEqual(len(resp.fulfillable_items), 1)
        self.assertEqual(resp.fulfillable_items[0].rank, 1)


if __name__ == "__main__":
    unittest.main()
