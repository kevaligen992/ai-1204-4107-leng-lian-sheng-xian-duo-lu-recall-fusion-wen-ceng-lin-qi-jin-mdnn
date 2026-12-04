"""M4 临期禁售与批次保质期门禁公开服务门面（SQLite WAL 持久化）。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from coldchain_recall_mesh.core.mesh_state_db import (
    EmbargoStateError,
    EmbargoStateSnapshot as PersistedEmbargoSnapshot,
    MeshStateDB,
)
from coldchain_recall_mesh.expiry_embargo_gate.contracts import (
    BatchLotRecord,
    EmbargoDirective,
    EmbargoGateSummary,
    EmbargoStateSnapshot,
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

    def read_effective_state(self) -> EmbargoStateSnapshot:
        """读取单一生效状态快照（生效禁售集合与校验和同源同事务）。"""
        raw: PersistedEmbargoSnapshot = self._db.read_embargo_state_snapshot()
        directives = tuple(
            EmbargoDirective(
                lot_id=str(item["lot_id"]),
                sku_id=str(item["sku_id"]),
                reason_code=str(item["reason_code"]),
                severity=str(item["severity"]),
                issued_at=int(item["issued_at"]),
                expires_at=(
                    int(item["expires_at"]) if item.get("expires_at") is not None else None
                ),
                active=bool(item.get("active", True)),
                notes=str(item.get("notes", "")),
            )
            for item in raw.directives
        )
        return EmbargoStateSnapshot(
            directives=directives,
            embargo_checksum=raw.embargo_checksum,
        )

    def list_active_embargoes(self) -> list[EmbargoDirective]:
        """读取 SQLite WAL 中当前所有生效中的批次禁售指令。"""
        return list(self.read_effective_state().directives)

    def current_embargo_checksum(self) -> str:
        """获取当前生效禁售快照的确定性版本校验和。"""
        return self._db.compute_embargo_checksum()

    def evaluate_candidates(
        self,
        candidates: list[FusedCandidate],
        now_ts: int,
        override_lots: dict[str, BatchLotRecord] | None = None,
        embargo_snapshot: EmbargoStateSnapshot | None = None,
    ) -> EmbargoGateSummary:
        """基于 SQLite WAL 实时禁售指令与半开保质期窗批量裁决候选。

        当传入 `embargo_snapshot` 时，整批候选严格使用该快照内的生效集与校验和裁决，
        保证一次召回不会一半按旧单放行、一半按新禁售拦截。未传入时在方法内部一次性
        读取一致快照（避免“读列表”与“算校验和”分属不同事务的竞态）。
        """
        snapshot = embargo_snapshot or self.read_effective_state()
        active_list = list(snapshot.directives)
        checksum = snapshot.embargo_checksum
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
