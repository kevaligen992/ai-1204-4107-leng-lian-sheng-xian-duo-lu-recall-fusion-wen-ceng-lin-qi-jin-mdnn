"""跨三阶段门禁拦截归因转换器与 SQLite WAL 漏斗折损台账存储实现。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotGateVerdict
from coldchain_recall_mesh.expiry_embargo_gate.contracts import FreshnessVerdict
from coldchain_recall_mesh.recall_drop_ledger.contracts import (
    FunnelAttributionSnapshot,
    LedgerAuditSummary,
    LedgerQueryFilter,
    StageDropRecord,
)
from coldchain_recall_mesh.temp_zone_validator.contracts import ThermalDecision


def convert_cross_module_rejections(
    request_id: str,
    query_text: str,
    thermal_rejects: tuple[ThermalDecision, ...] | list[ThermalDecision],
    expiry_rejects: tuple[FreshnessVerdict, ...] | list[FreshnessVerdict],
    depot_rejects: tuple[DepotGateVerdict, ...] | list[DepotGateVerdict],
    embargo_checksum: str,
    policy_hash: str,
    recorded_at: int,
) -> list[StageDropRecord]:
    """将 M3 温层校验、M4 临期禁售、M5 仓配容量三模块的拦截对象归并成统一台账记录。"""
    records: list[StageDropRecord] = []

    for dec in thermal_rejects:
        records.append(
            StageDropRecord(
                request_id=request_id,
                query_text=query_text,
                sku_id=dec.sku_id,
                lot_id=dec.lot_id,
                depot_id=dec.depot_id,
                stage_name="temp_zone_validator",
                reason_code=dec.reason_code,
                detail={
                    "required_zone": dec.required_zone,
                    "winning_rule_id": dec.winning_rule_id,
                    "winning_priority": dec.winning_priority,
                    "matched_rule_ids": list(dec.matched_rule_ids),
                },
                embargo_checksum=embargo_checksum,
                policy_hash=policy_hash,
                recorded_at=recorded_at,
            )
        )

    for verdict in expiry_rejects:
        records.append(
            StageDropRecord(
                request_id=request_id,
                query_text=query_text,
                sku_id=verdict.sku_id,
                lot_id=verdict.lot_id,
                depot_id=verdict.depot_id,
                stage_name="expiry_embargo_gate",
                reason_code=verdict.reason_code,
                detail={
                    "remaining_seconds": verdict.remaining_seconds,
                    "freshness_ratio": round(verdict.freshness_ratio, 4),
                    "embargo_matched": verdict.embargo_matched,
                },
                embargo_checksum=verdict.embargo_checksum or embargo_checksum,
                policy_hash=policy_hash,
                recorded_at=recorded_at,
            )
        )

    for depot_v in depot_rejects:
        records.append(
            StageDropRecord(
                request_id=request_id,
                query_text=query_text,
                sku_id=depot_v.sku_id,
                lot_id=depot_v.lot_id,
                depot_id=depot_v.depot_id,
                stage_name="depot_capacity_filter",
                reason_code=depot_v.reason_code,
                detail={
                    "temp_zone": depot_v.temp_zone,
                    "remaining_slots": depot_v.remaining_slots,
                    "remaining_coldpack_kg": round(depot_v.remaining_coldpack_kg, 3),
                    "state_version": depot_v.state_version,
                    "cache_hit": depot_v.cache_hit,
                },
                embargo_checksum=embargo_checksum,
                policy_hash=depot_v.policy_hash or policy_hash,
                recorded_at=recorded_at,
            )
        )

    return records


def persist_drop_records(state_db: MeshStateDB, records: list[StageDropRecord]) -> int:
    """在单个 SQLite WAL 事务中批量写入漏斗折损归因记录。"""
    if not records:
        return 0
    rows = [
        (
            r.request_id,
            r.query_text,
            r.sku_id,
            r.lot_id,
            r.depot_id,
            r.stage_name,
            r.reason_code,
            json.dumps(r.detail, ensure_ascii=False, sort_keys=True),
            r.embargo_checksum,
            r.policy_hash,
            int(r.recorded_at),
        )
        for r in records
    ]
    with state_db.transaction() as conn:
        conn.executemany(
            """
            INSERT INTO funnel_drop_ledger (
                request_id, query_text, sku_id, lot_id, depot_id,
                stage_name, reason_code, detail_json,
                embargo_checksum, policy_hash, recorded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def fetch_drop_records(
    state_db: MeshStateDB,
    query_filter: LedgerQueryFilter,
) -> list[StageDropRecord]:
    """按多维过滤条件检索 SQLite WAL 中的折损台账明细。"""
    clauses: list[str] = []
    params: list[object] = []

    if query_filter.request_id:
        clauses.append("request_id = ?")
        params.append(query_filter.request_id)
    if query_filter.stage_name:
        clauses.append("stage_name = ?")
        params.append(query_filter.stage_name)
    if query_filter.reason_code:
        clauses.append("reason_code = ?")
        params.append(query_filter.reason_code)
    if query_filter.depot_id:
        clauses.append("depot_id = ?")
        params.append(query_filter.depot_id)
    if query_filter.sku_id:
        clauses.append("sku_id = ?")
        params.append(query_filter.sku_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_val = max(1, min(int(query_filter.limit), 500))
    params.append(limit_val)

    sql = f"""
        SELECT request_id, query_text, sku_id, lot_id, depot_id,
               stage_name, reason_code, detail_json,
               embargo_checksum, policy_hash, recorded_at
        FROM funnel_drop_ledger
        {where_sql}
        ORDER BY id DESC
        LIMIT ?
    """
    with state_db.readonly() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()

    result: list[StageDropRecord] = []
    for row in rows:
        try:
            detail_obj = json.loads(str(row["detail_json"]))
        except json.JSONDecodeError:
            detail_obj = {"raw": str(row["detail_json"])}
        result.append(
            StageDropRecord(
                request_id=str(row["request_id"]),
                query_text=str(row["query_text"]),
                sku_id=str(row["sku_id"]),
                lot_id=str(row["lot_id"]),
                depot_id=str(row["depot_id"]),
                stage_name=str(row["stage_name"]),
                reason_code=str(row["reason_code"]),
                detail=detail_obj if isinstance(detail_obj, dict) else {},
                embargo_checksum=str(row["embargo_checksum"]),
                policy_hash=str(row["policy_hash"]),
                recorded_at=int(row["recorded_at"]),
            )
        )
    return result


def build_funnel_snapshot(
    request_id: str,
    total_fused_input: int,
    survived_count: int,
    records: list[StageDropRecord],
    embargo_checksum: str,
    policy_hash: str,
) -> FunnelAttributionSnapshot:
    """构建单次召回漏斗折损快照，聚合各阶段与原因码计数。"""
    stage_counter = Counter(r.stage_name for r in records)
    reason_counter = Counter(r.reason_code for r in records)
    return FunnelAttributionSnapshot(
        request_id=request_id,
        total_fused_input=total_fused_input,
        survived_count=survived_count,
        total_dropped=len(records),
        drops_by_stage=dict(sorted(stage_counter.items())),
        drops_by_reason=dict(sorted(reason_counter.items())),
        embargo_checksum=embargo_checksum,
        policy_hash=policy_hash,
        records=tuple(records),
    )


def compute_ledger_audit_summary(state_db: MeshStateDB) -> LedgerAuditSummary:
    """汇总台账全量折损分布并计算确定性完整性摘要。"""
    with state_db.readonly() as conn:
        rows = conn.execute(
            """
            SELECT request_id, sku_id, lot_id, depot_id, stage_name,
                   reason_code, embargo_checksum, policy_hash, recorded_at
            FROM funnel_drop_ledger
            ORDER BY id ASC
            """
        ).fetchall()

    stage_counter: Counter[str] = Counter()
    reason_counter: Counter[str] = Counter()
    depot_counter: Counter[str] = Counter()
    requests: set[str] = set()
    checksums: list[str] = []
    hasher = hashlib.sha256()

    for r in rows:
        requests.add(str(r["request_id"]))
        stage_counter[str(r["stage_name"])] += 1
        reason_counter[str(r["reason_code"])] += 1
        depot_counter[str(r["depot_id"])] += 1
        ck = str(r["embargo_checksum"])
        if ck not in checksums:
            checksums.append(ck)
        line = (
            f"{r['request_id']}|{r['sku_id']}|{r['lot_id']}|{r['stage_name']}|"
            f"{r['reason_code']}|{ck}|{r['policy_hash']}|{r['recorded_at']}\n"
        )
        hasher.update(line.encode("utf-8"))

    latest_checksum = checksums[-1] if checksums else state_db.compute_embargo_checksum()
    return LedgerAuditSummary(
        total_records=len(rows),
        distinct_requests=len(requests),
        by_stage=dict(sorted(stage_counter.items())),
        by_reason=dict(sorted(reason_counter.items())),
        by_depot=dict(sorted(depot_counter.items())),
        latest_embargo_checksum=latest_checksum,
        distinct_embargo_checksums=tuple(checksums),
        ledger_digest=hasher.hexdigest()[:16],
    )
