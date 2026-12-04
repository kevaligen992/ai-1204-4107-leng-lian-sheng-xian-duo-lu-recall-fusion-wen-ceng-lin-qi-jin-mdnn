"""M4 临期禁售与批次保质期门禁公开服务门面（SQLite WAL 持久化）。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from coldchain_recall_mesh.core.mesh_state_db import EmbargoStateError, MeshStateDB
from coldchain_recall_mesh.expiry_embargo_gate.contracts import (
    BatchLotRecord,
    EmbargoDirective,
    EmbargoGateSummary,
    FreshnessVerdict,
)
from coldchain_recall_mesh.expiry_embargo_gate.freshness_window_gate import (
    DEFAULT_NEAR_EXPIRY_BUFFERS,
    evaluate_candidate_expiry_and_embargo,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate


class ExpiryEmbargoGateService:
    """持久化管理批次禁售指令，并结合半开鲜度窗实时拦截不可售候选。"""

    def __init__(
        self,
        state_db: MeshStateDB,
        buffer_by_zone: dict[str, int] | None = None,
        lots: dict[str, BatchLotRecord] | None = None,
    ) -> None:
        self._db = state_db
        self._buffers = dict(buffer_by_zone or DEFAULT_NEAR_EXPIRY_BUFFERS)
        self._lots: dict[str, BatchLotRecord] = dict(lots or {})

    @classmethod
    def from_mesh_config(
        cls,
        state_db: MeshStateDB,
        mesh_cfg: dict[str, Any],
    ) -> "ExpiryEmbargoGateService":
        buffers = {
            str(k).lower(): int(v)
            for k, v in dict(mesh_cfg.get("near_expiry_buffer_seconds", {})).items()
        }
        return cls(state_db=state_db, buffer_by_zone=buffers or DEFAULT_NEAR_EXPIRY_BUFFERS)

    def register_lots(self, raw_lots: list[dict[str, Any]]) -> int:
        """批量注册内存中的批次生产/到期时间档案。"""
        for item in raw_lots:
            rec = BatchLotRecord.from_dict(item)
            self._lots[rec.lot_id] = rec
        return len(self._lots)

    def publish_embargo(self, directive: EmbargoDirective) -> str:
        """写入或激活批次禁售指令至 SQLite WAL，并返回更新后的禁售版本摘要。"""
        if not directive.lot_id or not directive.sku_id:
            raise EmbargoStateError("禁售指令必须指定有效的 lot_id 与 sku_id")
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO lot_embargoes (
                    lot_id, sku_id, reason_code, severity, issued_at, expires_at, active, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lot_id) DO UPDATE SET
                    sku_id = excluded.sku_id,
                    reason_code = excluded.reason_code,
                    severity = excluded.severity,
                    issued_at = excluded.issued_at,
                    expires_at = excluded.expires_at,
                    active = excluded.active,
                    notes = excluded.notes
                """,
                (
                    directive.lot_id,
                    directive.sku_id,
                    directive.reason_code,
                    directive.severity,
                    int(directive.issued_at),
                    directive.expires_at,
                    1 if directive.active else 0,
                    directive.notes,
                ),
            )
        checksum = self._db.compute_embargo_checksum()
        self._db.set_meta("embargo_checksum", checksum, int(directive.issued_at))
        return checksum

    def lift_embargo(self, lot_id: str, updated_at: int) -> str:
        """解除指定批次的禁售锁定，并刷新禁售版本摘要。"""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE lot_embargoes SET active = 0 WHERE lot_id = ?",
                (lot_id,),
            )
        checksum = self._db.compute_embargo_checksum()
        self._db.set_meta("embargo_checksum", checksum, int(updated_at))
        return checksum

    def list_active_embargoes(self) -> list[EmbargoDirective]:
        """读取 SQLite WAL 中当前所有生效中的批次禁售指令。"""
        with self._db.readonly() as conn:
            rows = conn.execute(
                """
                SELECT lot_id, sku_id, reason_code, severity, issued_at, expires_at, active, notes
                FROM lot_embargoes
                WHERE active = 1
                ORDER BY issued_at DESC, lot_id ASC
                """
            ).fetchall()
        return [
            EmbargoDirective(
                lot_id=str(r["lot_id"]),
                sku_id=str(r["sku_id"]),
                reason_code=str(r["reason_code"]),
                severity=str(r["severity"]),
                issued_at=int(r["issued_at"]),
                expires_at=int(r["expires_at"]) if r["expires_at"] is not None else None,
                active=bool(r["active"]),
                notes=str(r["notes"]),
            )
            for r in rows
        ]

    def current_embargo_checksum(self) -> str:
        """获取当前生效禁售快照的确定性版本校验和。"""
        return self._db.compute_embargo_checksum()

    def evaluate_candidates(
        self,
        candidates: list[FusedCandidate],
        now_ts: int,
        override_lots: dict[str, BatchLotRecord] | None = None,
    ) -> EmbargoGateSummary:
        """基于 SQLite WAL 实时禁售指令与半开保质期窗批量裁决候选。"""
        active_list = self.list_active_embargoes()
        checksum = self.current_embargo_checksum()
        by_lot: dict[str, EmbargoDirective] = {d.lot_id: d for d in active_list}
        by_sku: dict[str, list[EmbargoDirective]] = defaultdict(list)
        for item in active_list:
            by_sku[item.sku_id].append(item)

        lots = self._lots if override_lots is None else override_lots
        passed: list[FreshnessVerdict] = []
        rejected: list[FreshnessVerdict] = []

        for cand in candidates:
            verdict = evaluate_candidate_expiry_and_embargo(
                candidate=cand,
                lot_registry=lots,
                active_embargoes_by_lot=by_lot,
                active_embargoes_by_sku=by_sku,
                now_ts=now_ts,
                embargo_checksum=checksum,
                buffer_by_zone=self._buffers,
            )
            if verdict.passed:
                passed.append(verdict)
            else:
                rejected.append(verdict)

        return EmbargoGateSummary(
            passed_verdicts=tuple(passed),
            rejected_verdicts=tuple(rejected),
            embargo_checksum=checksum,
            active_embargo_count=len(active_list),
        )
