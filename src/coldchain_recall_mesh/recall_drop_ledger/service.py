"""M7 漏斗折损归因台账公开服务门面。"""

from __future__ import annotations

from typing import Any

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotGateVerdict
from coldchain_recall_mesh.expiry_embargo_gate.contracts import FreshnessVerdict
from coldchain_recall_mesh.recall_drop_ledger.contracts import (
    FunnelAttributionSnapshot,
    LedgerAuditSummary,
    LedgerQueryFilter,
    StageDropRecord,
)
from coldchain_recall_mesh.recall_drop_ledger.funnel_drop_store import (
    build_funnel_snapshot,
    compute_ledger_audit_summary,
    convert_cross_module_rejections,
    fetch_drop_records,
    persist_drop_records,
)
from coldchain_recall_mesh.temp_zone_validator.contracts import ThermalDecision


class RecallDropLedgerService:
    """记录并审计跨温层、临期禁售、仓配容量三阶段的召回折损归因。"""

    def __init__(self, state_db: MeshStateDB) -> None:
        self._db = state_db

    def record_stage_drops(
        self,
        request_id: str,
        query_text: str,
        total_fused_input: int,
        survived_count: int,
        thermal_rejects: tuple[ThermalDecision, ...] | list[ThermalDecision],
        expiry_rejects: tuple[FreshnessVerdict, ...] | list[FreshnessVerdict],
        depot_rejects: tuple[DepotGateVerdict, ...] | list[DepotGateVerdict],
        embargo_checksum: str,
        policy_hash: str,
        recorded_at: int,
    ) -> FunnelAttributionSnapshot:
        """将三阶段拦截原因写入 SQLite WAL 并返回本次请求的漏斗归因快照。"""
        records = convert_cross_module_rejections(
            request_id=request_id,
            query_text=query_text,
            thermal_rejects=thermal_rejects,
            expiry_rejects=expiry_rejects,
            depot_rejects=depot_rejects,
            embargo_checksum=embargo_checksum,
            policy_hash=policy_hash,
            recorded_at=recorded_at,
        )
        persist_drop_records(self._db, records)
        return build_funnel_snapshot(
            request_id=request_id,
            total_fused_input=total_fused_input,
            survived_count=survived_count,
            records=records,
            embargo_checksum=embargo_checksum,
            policy_hash=policy_hash,
        )

    def query_drops(
        self,
        request_id: str | None = None,
        stage_name: str | None = None,
        reason_code: str | None = None,
        depot_id: str | None = None,
        sku_id: str | None = None,
        limit: int = 100,
    ) -> list[StageDropRecord]:
        """按条件检索折损归因明细记录。"""
        flt = LedgerQueryFilter(
            request_id=request_id,
            stage_name=stage_name,
            reason_code=reason_code,
            depot_id=depot_id,
            sku_id=sku_id,
            limit=limit,
        )
        return fetch_drop_records(self._db, flt)

    def summarize_funnel(self) -> LedgerAuditSummary:
        """汇总全库各阶段与原因码的折损分布及版本校验摘要。"""
        return compute_ledger_audit_summary(self._db)

    def verify_ledger_integrity(self) -> dict[str, Any]:
        """校核当前 SQLite WAL 折损台账与生效禁售版本的一致性。"""
        summary = compute_ledger_audit_summary(self._db)
        live_checksum = self._db.compute_embargo_checksum()
        return {
            "journal_mode": self._db.get_journal_mode(),
            "total_records": summary.total_records,
            "distinct_requests": summary.distinct_requests,
            "live_embargo_checksum": live_checksum,
            "latest_ledger_embargo_checksum": summary.latest_embargo_checksum,
            "checksum_aligned": summary.latest_embargo_checksum == live_checksum,
            "ledger_digest": summary.ledger_digest,
        }
