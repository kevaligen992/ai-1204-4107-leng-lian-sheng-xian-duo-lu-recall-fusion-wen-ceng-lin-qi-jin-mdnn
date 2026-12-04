"""M1 生鲜搜索意图编码与点时刻历史 IDF 防泄漏单元测试（TRAP-42）。"""

from __future__ import annotations

import unittest

from coldchain_recall_mesh.fresh_query_encoder.contracts import (
    CorpusDocSnapshot,
    FreshQueryRequest,
)
from coldchain_recall_mesh.fresh_query_encoder.service import FreshQueryEncoderService


class TestFreshQueryEncoder(unittest.TestCase):
    """验证生鲜查询分词、温层意图、规格换算与点时刻历史 IDF 无未来泄漏。"""

    def setUp(self) -> None:
        self.base_docs = [
            CorpusDocSnapshot("d1", "SKU-1", "冷冻黑虎虾仁 500g", "冻品海鲜", "frozen", 1000, ("冷冻", "虾仁")),
            CorpusDocSnapshot("d2", "SKU-2", "巴氏鲜牛奶 950ml 冷藏", "低温乳品", "chilled", 1100, ("巴氏", "鲜奶")),
            CorpusDocSnapshot("d3", "SKU-3", "烟台红富士苹果 2斤 常温", "常温果蔬", "ambient", 1200, ("常温", "苹果")),
            CorpusDocSnapshot("d4", "SKU-4", "冰鲜三文鱼刺身 300g", "冰鲜水产", "chilled", 1300, ("冰鲜", "三文鱼")),
        ]
        self.service = FreshQueryEncoderService(initial_corpus=self.base_docs)

    def test_pit_idf_excludes_future_documents_trap_42(self) -> None:
        """TRAP-42：在 as_of_ts 之后入库的文档不得影响点时刻 IDF 词项权重。"""
        req = FreshQueryRequest("q-pit-1", "冷冻黑虎虾仁 500g", as_of_ts=1250, depot_id="d1")
        encoded_without_future = self.service.encode_query(req)

        future_docs = [
            CorpusDocSnapshot("df1", "SKU-F1", "未来黑虎虾仁特惠装 500g", "冻品", "frozen", 1500, ("黑虎虾", "虾仁")),
            CorpusDocSnapshot("df2", "SKU-F2", "未来黑虎虾仁礼盒 1kg", "冻品", "frozen", 1600, ("黑虎虾", "虾仁")),
            CorpusDocSnapshot("df3", "SKU-F3", "未来黑虎虾仁家庭装", "冻品", "frozen", 1700, ("黑虎虾", "虾仁")),
        ]
        service_with_future = FreshQueryEncoderService(initial_corpus=self.base_docs + future_docs)
        encoded_with_future = service_with_future.encode_query(req)

        self.assertEqual(encoded_without_future.eligible_doc_count, 3)
        self.assertEqual(encoded_with_future.eligible_doc_count, 3)
        self.assertEqual(encoded_with_future.excluded_future_doc_count, 4)
        self.assertEqual(encoded_without_future.term_idf_weights, encoded_with_future.term_idf_weights)
        self.assertEqual(encoded_without_future.feature_hash, encoded_with_future.feature_hash)

    def test_pack_spec_parses_weight_and_count_units(self) -> None:
        """验证斤、千克、克与计数规格统一归一化换算。"""
        req_jin = FreshQueryRequest("q-pack-1", "烟台红富士苹果 2斤", as_of_ts=1500, depot_id="d1")
        enc_jin = self.service.encode_query(req_jin)
        self.assertEqual(enc_jin.pack_spec.grams, 1000.0)
        self.assertEqual(enc_jin.pack_spec.unit_kind, "weight")

        req_cnt = FreshQueryRequest("q-pack-2", "散养土鸡蛋 12枚", as_of_ts=1500, depot_id="d1")
        enc_cnt = self.service.encode_query(req_cnt)
        self.assertEqual(enc_cnt.pack_spec.count, 12)
        self.assertEqual(enc_cnt.pack_spec.unit_kind, "count")

    def test_temp_intent_inference_prefers_cold_safety_on_tie(self) -> None:
        """验证冷冻、冷藏、常温温层线索识别及平局时优先保护更低温层。"""
        req_frozen = FreshQueryRequest("q-temp-1", "速冻安格斯牛排 400g", as_of_ts=1500, depot_id="d1")
        enc_frozen = self.service.encode_query(req_frozen)
        self.assertEqual(enc_frozen.temp_intent.preferred_zone, "frozen")
        self.assertGreater(enc_frozen.temp_intent.confidence, 0.7)

        req_tie = FreshQueryRequest("q-temp-2", "虾仁 苹果", as_of_ts=1500, depot_id="d1")
        enc_tie = self.service.encode_query(req_tie)
        self.assertEqual(enc_tie.temp_intent.preferred_zone, "frozen")

    def test_empty_historical_corpus_before_as_of_ts_emits_warning(self) -> None:
        """当 as_of_ts 早于所有历史文档时安全降级并记录告警。"""
        req_early = FreshQueryRequest("q-early", "巴氏鲜奶", as_of_ts=500, depot_id="d1")
        encoded = self.service.encode_query(req_early)
        self.assertEqual(encoded.eligible_doc_count, 0)
        self.assertEqual(encoded.excluded_future_doc_count, 4)
        self.assertIn("NO_HISTORICAL_CORPUS_BEFORE_AS_OF_TS", encoded.warnings)
        self.assertTrue(encoded.term_idf_weights)

    def test_explain_leakage_guard_reports_future_term_drift(self) -> None:
        """验证防泄漏诊断接口准确报告点时刻未出现但未来出现的词项漂移。"""
        self.service.add_corpus_snapshot(
            CorpusDocSnapshot("df-99", "SKU-99", "未来上架帝王蟹冻品", "海鲜", "frozen", 5000, ("帝王蟹",))
        )
        report = self.service.explain_leakage_guard("帝王蟹 虾仁", as_of_ts=1500)
        self.assertEqual(report["pit_doc_count"], 4)
        self.assertEqual(report["future_excluded_count"], 1)
        self.assertIn("虾仁", report["term_drift"])
        self.assertTrue(report["term_drift"]["虾仁"]["seen_at_pit"])
        self.assertFalse(report["term_drift"]["帝王"]["seen_at_pit"])


if __name__ == "__main__":
    unittest.main()
