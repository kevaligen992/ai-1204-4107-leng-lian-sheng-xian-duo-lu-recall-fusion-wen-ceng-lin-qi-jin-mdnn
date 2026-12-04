"""M1 生鲜查询编码公开服务门面。"""

from __future__ import annotations

from typing import Any

from coldchain_recall_mesh.fresh_query_encoder.contracts import (
    CorpusDocSnapshot,
    EncodedFreshQuery,
    FreshQueryRequest,
)
from coldchain_recall_mesh.fresh_query_encoder.pit_idf_encoder import (
    compute_pit_idf_table,
    encode_fresh_query,
    tokenize_fresh_text,
)


class FreshQueryEncoderService:
    """封装点时刻生鲜语料管理与查询特征编码服务。"""

    def __init__(self, initial_corpus: list[CorpusDocSnapshot] | None = None) -> None:
        self._corpus: list[CorpusDocSnapshot] = list(initial_corpus or [])

    def load_corpus_dicts(self, raw_docs: list[dict[str, Any]]) -> int:
        """从原始字典列表加载带入库时间戳的商品语料快照。"""
        parsed = [CorpusDocSnapshot.from_dict(item) for item in raw_docs]
        self._corpus = parsed
        return len(self._corpus)

    def add_corpus_snapshot(self, doc: CorpusDocSnapshot) -> None:
        """追加单条商品文档快照到历史语料池。"""
        self._corpus.append(doc)

    def encode_query(
        self,
        request: FreshQueryRequest,
        override_corpus: list[CorpusDocSnapshot] | None = None,
    ) -> EncodedFreshQuery:
        """对单次生鲜查询执行无未来泄漏的点时刻特征编码。"""
        docs = self._corpus if override_corpus is None else override_corpus
        return encode_fresh_query(request=request, corpus_docs=docs)

    def build_corpus_snapshot(self, as_of_ts: int) -> dict[str, Any]:
        """返回指定截断时刻的词表统计摘要，供离线审计与回归校验。"""
        idf_table, eligible_cnt, excluded_cnt = compute_pit_idf_table(self._corpus, as_of_ts)
        top_rare = sorted(idf_table.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        return {
            "as_of_ts": as_of_ts,
            "eligible_doc_count": eligible_cnt,
            "excluded_future_doc_count": excluded_cnt,
            "vocab_size": len(idf_table),
            "top_rare_terms": [{"term": t, "idf": round(v, 6)} for t, v in top_rare],
        }

    def explain_leakage_guard(self, query_text: str, as_of_ts: int) -> dict[str, Any]:
        """对比点时刻截断与全量语料的词项差异，量化潜在未来词频泄漏风险。"""
        tokens = tokenize_fresh_text(query_text)
        pit_idf, pit_docs, excluded = compute_pit_idf_table(self._corpus, as_of_ts)
        max_ts = max((doc.indexed_at for doc in self._corpus), default=as_of_ts)
        full_idf, full_docs, _ = compute_pit_idf_table(self._corpus, max(max_ts, as_of_ts))

        drift_by_term: dict[str, dict[str, float | bool]] = {}
        for tok in tokens:
            pit_val = pit_idf.get(tok)
            full_val = full_idf.get(tok)
            drift_by_term[tok] = {
                "seen_at_pit": pit_val is not None,
                "pit_idf": round(pit_val, 6) if pit_val is not None else -1.0,
                "future_full_idf": round(full_val, 6) if full_val is not None else -1.0,
            }
        return {
            "as_of_ts": as_of_ts,
            "pit_doc_count": pit_docs,
            "future_excluded_count": excluded,
            "full_doc_count": full_docs,
            "term_drift": drift_by_term,
        }
