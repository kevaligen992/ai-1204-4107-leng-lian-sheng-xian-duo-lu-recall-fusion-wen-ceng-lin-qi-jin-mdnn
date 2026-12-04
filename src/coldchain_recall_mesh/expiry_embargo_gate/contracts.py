"""M4 保质期窗口与批次禁售门禁数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BatchLotRecord:
    """生鲜商品批次的生产与到期时间窗档案（采用半开区间 [mfg_ts, exp_ts)）。"""

    lot_id: str
    sku_id: str
    temp_zone: str
    mfg_ts: int
    exp_ts: int
    origin_batch_code: str = ""

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BatchLotRecord":
        return cls(
            lot_id=str(payload["lot_id"]),
            sku_id=str(payload["sku_id"]),
            temp_zone=str(payload.get("temp_zone", "chilled")).lower(),
            mfg_ts=int(payload["mfg_ts"]),
            exp_ts=int(payload["exp_ts"]),
            origin_batch_code=str(payload.get("origin_batch_code", "")),
        )


@dataclass(frozen=True)
class EmbargoDirective:
    """持久化于 SQLite WAL 的临期或质检批次禁售指令。"""

    lot_id: str
    sku_id: str
    reason_code: str
    severity: str
    issued_at: int
    expires_at: int | None = None
    active: bool = True
    notes: str = ""

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "EmbargoDirective":
        exp_val = payload.get("expires_at")
        return cls(
            lot_id=str(payload["lot_id"]),
            sku_id=str(payload["sku_id"]),
            reason_code=str(payload.get("reason_code", "BATCH_EMBARGO_LOCK")),
            severity=str(payload.get("severity", "CRITICAL")).upper(),
            issued_at=int(payload["issued_at"]),
            expires_at=int(exp_val) if exp_val is not None else None,
            active=bool(payload.get("active", True)),
            notes=str(payload.get("notes", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "sku_id": self.sku_id,
            "reason_code": self.reason_code,
            "severity": self.severity,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "active": self.active,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class FreshnessVerdict:
    """单候选 SKU 的保质期窗口与禁售裁决结果。"""

    sku_id: str
    lot_id: str
    depot_id: str
    passed: bool
    reason_code: str
    remaining_seconds: int
    freshness_ratio: float
    embargo_matched: bool
    embargo_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "depot_id": self.depot_id,
            "passed": self.passed,
            "reason_code": self.reason_code,
            "remaining_seconds": self.remaining_seconds,
            "freshness_ratio": round(self.freshness_ratio, 4),
            "embargo_matched": self.embargo_matched,
            "embargo_checksum": self.embargo_checksum,
        }


@dataclass(frozen=True)
class EmbargoStateSnapshot:
    """单一生效状态快照：生效禁售指令集合与其同源校验和。

    召回请求在开始时读取一份快照，后续 M3/M4/M5/M6 全部按该快照裁决，
    保证禁售变更与召回请求并发提交时，本次结果完全按同一生效状态产出。
    """

    directives: tuple[EmbargoDirective, ...]
    embargo_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "embargo_checksum": self.embargo_checksum,
            "active_count": len(self.directives),
            "directives": [d.to_dict() for d in self.directives],
        }


@dataclass(frozen=True)
class EmbargoGateSummary:
    """批量保质期与临期禁售门禁裁决汇总。"""

    passed_verdicts: tuple[FreshnessVerdict, ...]
    rejected_verdicts: tuple[FreshnessVerdict, ...]
    embargo_checksum: str
    active_embargo_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed_count": len(self.passed_verdicts),
            "rejected_count": len(self.rejected_verdicts),
            "embargo_checksum": self.embargo_checksum,
            "active_embargo_count": self.active_embargo_count,
            "passed": [v.to_dict() for v in self.passed_verdicts],
            "rejected": [v.to_dict() for v in self.rejected_verdicts],
        }
