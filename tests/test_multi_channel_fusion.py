"""M2 异构多路召回校准、RRF 秩融合（TRAP-50）与 Log-Sum-Exp 稳定化（TRAP-31）单元测试。"""

from __future__ import annotations

import math
import unittest

from coldchain_recall_mesh.fresh_query_encoder.contracts import (
    EncodedFreshQuery,
    PackSpec,
    TempIntentHint,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import ChannelCandidate, ChannelConfig
from coldchain_recall_mesh.multi_channel_fusion.service import MultiChannelFusionService


class TestMultiChannelFusion(unittest.TestCase):
    """验证多路异构分数校准、RRF 融合与极端 logit 数值稳定性。"""

    def setUp(self) -> None:
        self.service = MultiChannelFusionService(
            config=ChannelConfig(
                rrf_k=60.0,
                attention_temperature=1.0,
                channel_weights={"bm25": 0.45, "collab": 0.35, "hot_item": 0.20},
            )
        )

    def test_heterogeneous_scale_rrf_prevents_large_logit_domination_trap_50(self) -> None:
        """TRAP-50：热门通道高量纲分数不得淹没 BM25 与协同过滤双路高秩候选。"""
        candidates = [
            # SKU-MULTI 在 BM25 与 collab 均为第 1 名，热门榜第 2 名
            ChannelCandidate("SKU-MULTI", "LOT-1", "d1", "黑虎虾仁", "frozen", "bm25", 24.0),
            ChannelCandidate("SKU-MULTI", "LOT-1", "d1", "黑虎虾仁", "frozen", "collab", 0.94),
            ChannelCandidate("SKU-MULTI", "LOT-1", "d1", "黑虎虾仁", "frozen", "hot_item", 110.0),
            # SKU-HOTONLY 仅靠热门通道超大原始分数 9500.0，但在 BM25/collab 未召回
            ChannelCandidate("SKU-HOTONLY", "LOT-2", "d1", "爆款冰淇淋", "frozen", "hot_item", 9500.0),
            # SKU-BM25ONLY 仅在 BM25 第 2 名
            ChannelCandidate("SKU-BM25ONLY", "LOT-3", "d1", "普通虾仁", "frozen", "bm25", 14.0),
        ]
        result = self.service.fuse_channels(candidates)
        ordered_skus = [c.sku_id for c in result.candidates]
        self.assertEqual(ordered_skus[0], "SKU-MULTI")
        self.assertGreater(result.candidates[0].rrf_component, result.candidates[1].rrf_component)
        self.assertEqual(result.candidates[0].channel_ranks["bm25"], 1)
        self.assertEqual(result.candidates[0].channel_ranks["collab"], 1)

    def test_log_sum_exp_handles_extreme_channel_logits_without_overflow_trap_31(self) -> None:
        """TRAP-31：极端 ±420 通道 logit 经 log-sum-exp 锚点平移后无 OverflowError 且概率和为 1。"""
        attention = self.service.compute_channel_attention(
            {"bm25": 420.0, "collab": 419.0, "hot_item": -415.0},
            temperature=0.5,
        )
        probs = attention["weights"]
        self.assertTrue(math.isfinite(attention["lse_value"]))
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=5)
        self.assertGreater(probs["bm25"], probs["collab"])
        self.assertEqual(probs["hot_item"], 0.0)

        extreme_cands = [
            ChannelCandidate("SKU-HI", "L1", "d1", "极值高分品", "frozen", "hot_item", 420.0),
            ChannelCandidate("SKU-LO", "L2", "d1", "极值低分品", "chilled", "hot_item", -415.0),
        ]
        fused = self.service.fuse_channels(extreme_cands)
        for item in fused.candidates:
            self.assertTrue(math.isfinite(item.fused_score))
            self.assertTrue(math.isfinite(item.lse_calibrated_prob))
        self.assertEqual(fused.candidates[0].sku_id, "SKU-HI")

    def test_non_finite_scores_are_sanitized_cleanly(self) -> None:
        """NaN 与 Inf 脏通道分值被清洗并计入诊断计数，不污染融合结果。"""
        candidates = [
            ChannelCandidate("SKU-NAN", "L1", "d1", "异常分值品", "chilled", "bm25", float("nan")),
            ChannelCandidate("SKU-INF", "L2", "d1", "正无穷品", "chilled", "bm25", float("inf")),
            ChannelCandidate("SKU-OK", "L3", "d1", "正常品", "chilled", "bm25", 12.5),
        ]
        result = self.service.fuse_channels(candidates)
        self.assertEqual(result.diagnostics.non_finite_sanitized, 2)
        for item in result.candidates:
            self.assertTrue(math.isfinite(item.fused_score))

    def test_deterministic_tie_breaking_on_equal_channel_scores(self) -> None:
        """同通道等分候选按 sku_id 字典序确定性破平，避免输入排列敏感。"""
        cands_a = [
            ChannelCandidate("SKU-B", "LB", "d1", "品B", "chilled", "bm25", 15.0),
            ChannelCandidate("SKU-A", "LA", "d1", "品A", "chilled", "bm25", 15.0),
        ]
        cands_b = list(reversed(cands_a))
        res_a = self.service.fuse_channels(cands_a)
        res_b = self.service.fuse_channels(cands_b)
        self.assertEqual([c.sku_id for c in res_a.candidates], ["SKU-A", "SKU-B"])
        self.assertEqual([c.sku_id for c in res_b.candidates], ["SKU-A", "SKU-B"])

    def test_encoded_query_temp_and_pack_boost_reorders_close_candidates(self) -> None:
        """命中查询温层意图与目标规格克重的候选获得轻量加分。"""
        cands = [
            ChannelCandidate("SKU-A", "LA", "d1", "常温1000g", "ambient", "bm25", 20.0, pack_grams=1000.0),
            ChannelCandidate("SKU-B", "LB", "d1", "冷冻500g", "frozen", "bm25", 19.8, pack_grams=500.0),
            ChannelCandidate("SKU-C", "LC", "d1", "低分底噪品", "ambient", "bm25", 4.0, pack_grams=1000.0),
        ]
        query = EncodedFreshQuery(
            request_id="q-boost",
            normalized_query="冷冻虾仁 500g",
            as_of_ts=1733290000,
            tokens=("冷冻", "虾仁", "500g"),
            term_idf_weights={"冷冻": 0.6, "虾仁": 0.8},
            temp_intent=TempIntentHint("frozen", 0.92, ("冷冻", "虾仁")),
            pack_spec=PackSpec("500g", grams=500.0, count=None, unit_kind="weight"),
            eligible_doc_count=5,
            excluded_future_doc_count=0,
        )
        res = self.service.fuse_channels(cands, encoded_query=query)
        self.assertEqual(res.candidates[0].sku_id, "SKU-B")

    def test_calibrate_channel_scores_single_item_is_well_defined(self) -> None:
        """单候选通道标准差为 0 时校准概率严格为 1.0，不触发除零。"""
        single = [ChannelCandidate("SKU-SOLO", "L1", "d1", "独苗品", "chilled", "collab", 0.77)]
        cal = self.service.calibrate_channel_scores(single)
        self.assertEqual(cal["ranks"]["SKU-SOLO"], 1)
        self.assertAlmostEqual(cal["calibrated_probs"]["SKU-SOLO"], 1.0, places=5)


if __name__ == "__main__":
    unittest.main()
