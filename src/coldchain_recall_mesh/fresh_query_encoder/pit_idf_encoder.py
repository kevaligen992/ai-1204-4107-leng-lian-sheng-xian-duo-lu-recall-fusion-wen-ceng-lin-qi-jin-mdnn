"""点时刻历史 IDF 索引与生鲜温层/包装规格特征提取核心算法（TRAP-42）。"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter

from coldchain_recall_mesh.fresh_query_encoder.contracts import (
    CorpusDocSnapshot,
    EncodedFreshQuery,
    FreshQueryRequest,
    PackSpec,
    TempIntentHint,
)

# 温层线索词表：按冷冻、冷藏、常温三档区分生鲜履约温层意图
FROZEN_CUES: tuple[str, ...] = (
    "冷冻", "速冻", "冻品", "雪糕", "冰淇淋", "虾仁", "牛排", "肥牛", "水饺", "汤圆", "冻带鱼", "冷鲜冻",
)
CHILLED_CUES: tuple[str, ...] = (
    "冷藏", "鲜奶", "巴氏", "酸奶", "冷鲜", "冰鲜", "三文鱼", "刺身", "沙拉", "鲜肉", "鲜排骨", "草莓", "车厘子", "鲜切",
)
AMBIENT_CUES: tuple[str, ...] = (
    "常温", "土豆", "洋葱", "红薯", "大蒜", "苹果", "脐橙", "干货", "木耳", "大米", "鸡蛋", "杂粮",
)

# 生鲜常见词组短语，优先做最长匹配再回退 2-gram 切分
FRESH_LEXICON: tuple[str, ...] = tuple(
    sorted(
        set(
            FROZEN_CUES
            + CHILLED_CUES
            + AMBIENT_CUES
            + (
                "黑虎虾", "北极甜虾", "基围虾", "安格斯", "原切", "谷饲", "有机",
                "鲜牛奶", "无抗", "散养", "青菜", "生菜", "西兰花", "蓝莓", "榴莲",
                "鸡胸肉", "猪肋排", "羔羊肉", "带皮", "去骨", "即食", "净菜",
            )
        ),
        key=len,
        reverse=True,
    )
)

WEIGHT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|g|千克|公斤|克|斤|两|ml|l|升|毫升)", re.IGNORECASE)
COUNT_PATTERN = re.compile(r"(\d+)\s*(枚|个|盒|袋|瓶|包|只|条|听|根)")
ALNUM_PATTERN = re.compile(r"[a-z0-9]+")
CJK_RUN_PATTERN = re.compile(r"[\u4e00-\u9fff]+")


def normalize_fresh_query(raw_query: str) -> str:
    """规范化生鲜搜索文本：统一全角空白、转小写并折叠连续分隔符。"""
    cleaned = raw_query.replace("\u3000", " ").replace("，", " ").replace(",", " ").strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def tokenize_fresh_text(text: str) -> tuple[str, ...]:
    """面向生鲜商品名的混合分词器：词典正向最大匹配 + 英文数字词元 + CJK 二元组。"""
    norm = normalize_fresh_query(text)
    if not norm:
        return ()
    tokens: list[str] = []
    for match in ALNUM_PATTERN.finditer(norm):
        tok = match.group(0)
        if len(tok) >= 1:
            tokens.append(tok)

    for run_match in CJK_RUN_PATTERN.finditer(norm):
        segment = run_match.group(0)
        idx = 0
        seg_len = len(segment)
        while idx < seg_len:
            matched_word = ""
            for lex in FRESH_LEXICON:
                if segment.startswith(lex, idx):
                    matched_word = lex
                    break
            if matched_word:
                tokens.append(matched_word)
                idx += len(matched_word)
            elif idx + 2 <= seg_len:
                tokens.append(segment[idx : idx + 2])
                idx += 1
            else:
                if seg_len == 1:
                    tokens.append(segment[idx])
                idx += 1
    dedup_ordered: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            dedup_ordered.append(tok)
    return tuple(dedup_ordered)


def parse_pack_spec(raw_query: str) -> PackSpec:
    """解析重量或计数规格，统一折算克重（1斤=500g，1两=50g，1kg=1000g）。"""
    norm = normalize_fresh_query(raw_query)
    weight_match = WEIGHT_PATTERN.search(norm)
    if weight_match:
        val = float(weight_match.group(1))
        unit = weight_match.group(2).lower()
        multiplier_map = {
            "g": 1.0,
            "克": 1.0,
            "kg": 1000.0,
            "千克": 1000.0,
            "公斤": 1000.0,
            "斤": 500.0,
            "两": 50.0,
            "ml": 1.0,
            "毫升": 1.0,
            "l": 1000.0,
            "升": 1000.0,
        }
        grams = round(val * multiplier_map[unit], 2)
        kind = "volume" if unit in {"ml", "毫升", "l", "升"} else "weight"
        return PackSpec(raw_match=weight_match.group(0), grams=grams, count=None, unit_kind=kind)

    count_match = COUNT_PATTERN.search(norm)
    if count_match:
        return PackSpec(
            raw_match=count_match.group(0),
            grams=None,
            count=int(count_match.group(1)),
            unit_kind="count",
        )
    return PackSpec(raw_match="", grams=None, count=None, unit_kind="unspecified")


def infer_temp_intent(raw_query: str, tokens: tuple[str, ...]) -> TempIntentHint:
    """结合词表线索与温层权重推断查询主温层意图。"""
    norm = normalize_fresh_query(raw_query)
    token_set = set(tokens)
    scores: dict[str, float] = {"frozen": 0.0, "chilled": 0.0, "ambient": 0.0}
    matched: dict[str, list[str]] = {"frozen": [], "chilled": [], "ambient": []}

    for zone, cues in (
        ("frozen", FROZEN_CUES),
        ("chilled", CHILLED_CUES),
        ("ambient", AMBIENT_CUES),
    ):
        for cue in cues:
            if cue in token_set or cue in norm:
                weight = 1.6 if cue in {"冷冻", "速冻", "冷藏", "冰鲜", "常温"} else 1.0
                scores[zone] += weight
                matched[zone].append(cue)

    total = sum(scores.values())
    if total <= 0.0:
        return TempIntentHint(preferred_zone="chilled", confidence=0.35, matched_cues=())

    # 确定性平局裁决：冷链安全优先 frozen > chilled > ambient
    zone_priority = {"frozen": 3, "chilled": 2, "ambient": 1}
    best_zone = max(scores.keys(), key=lambda z: (scores[z], zone_priority[z]))
    confidence = min(0.98, round(0.45 + 0.50 * (scores[best_zone] / total), 4))
    return TempIntentHint(
        preferred_zone=best_zone,
        confidence=confidence,
        matched_cues=tuple(sorted(set(matched[best_zone]))),
    )


def compute_pit_idf_table(
    corpus_docs: list[CorpusDocSnapshot],
    as_of_ts: int,
) -> tuple[dict[str, float], int, int]:
    """按点时刻 as_of_ts 严格截断语料并计算平滑 IDF，防止未来商品词频泄漏（TRAP-42）。

    仅纳入 `doc.indexed_at <= as_of_ts` 的历史文档快照；严格排除任何 `indexed_at > as_of_ts` 的文档。
    """
    eligible_docs = [doc for doc in corpus_docs if doc.indexed_at <= as_of_ts]
    excluded_future = len(corpus_docs) - len(eligible_docs)
    n_docs = len(eligible_docs)
    if n_docs == 0:
        return {}, 0, excluded_future

    doc_freq: Counter[str] = Counter()
    for doc in eligible_docs:
        doc_text = " ".join((doc.title, doc.category, " ".join(doc.tags)))
        doc_tokens = set(tokenize_fresh_text(doc_text))
        for tok in doc_tokens:
            doc_freq[tok] += 1

    idf_table: dict[str, float] = {}
    for tok, df in doc_freq.items():
        # BM25/Robertson 平滑 IDF，严格正值且单调递减
        idf_table[tok] = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
    return idf_table, n_docs, excluded_future


def encode_fresh_query(
    request: FreshQueryRequest,
    corpus_docs: list[CorpusDocSnapshot],
) -> EncodedFreshQuery:
    """端到端编码生鲜查询：分词、规格解析、温层意图与点时刻 IDF 权重向量。"""
    norm_query = normalize_fresh_query(request.query_text)
    tokens = tokenize_fresh_text(norm_query)
    pack_spec = parse_pack_spec(norm_query)
    temp_intent = infer_temp_intent(norm_query, tokens)
    idf_table, eligible_cnt, excluded_cnt = compute_pit_idf_table(corpus_docs, request.as_of_ts)

    warnings: list[str] = []
    if eligible_cnt == 0:
        warnings.append("NO_HISTORICAL_CORPUS_BEFORE_AS_OF_TS")
    if not tokens:
        warnings.append("EMPTY_QUERY_TOKENS")

    oov_idf = math.log(1.0 + (eligible_cnt + 0.5) / 0.5) if eligible_cnt > 0 else 1.0
    raw_weights: dict[str, float] = {}
    for tok in tokens:
        base_idf = idf_table.get(tok, oov_idf)
        if tok in temp_intent.matched_cues:
            base_idf *= 1.15
        raw_weights[tok] = base_idf

    norm_denom = math.sqrt(sum(v * v for v in raw_weights.values()))
    if norm_denom > 0.0:
        term_weights = {tok: round(val / norm_denom, 6) for tok, val in raw_weights.items()}
    else:
        term_weights = {}

    hash_src = (
        f"{norm_query}|{request.as_of_ts}|{temp_intent.preferred_zone}|"
        f"{pack_spec.grams}|{pack_spec.count}|{eligible_cnt}"
    )
    feature_hash = hashlib.sha256(hash_src.encode("utf-8")).hexdigest()[:16]
    return EncodedFreshQuery(
        request_id=request.request_id,
        normalized_query=norm_query,
        as_of_ts=request.as_of_ts,
        tokens=tokens,
        term_idf_weights=term_weights,
        temp_intent=temp_intent,
        pack_spec=pack_spec,
        eligible_doc_count=eligible_cnt,
        excluded_future_doc_count=excluded_cnt,
        feature_hash=feature_hash,
        warnings=tuple(warnings),
    )
