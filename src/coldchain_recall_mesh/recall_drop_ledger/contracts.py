"""M7 漏斗折损归因台账数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class StageDropRecord:
    """单个候选 SKU 在指定门禁阶段被拦截的归因记录。"""

    request_id: str
    query_text: str
    sku_id: str
    lot_id: str
    depot_id: str
    stage_name: str  # "temp_zone_validator" | "expiry_embargo_gate" | "depot_capacity_filter"
    reason_code: str
    detail: dict[str, Any]
    embargo_checksum: str
    policy_hash: str
    recorded_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "query_text": self.query_text,
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "depot_id": self.depot_id,
            "stage_name": self.stage_name,
            "reason_code": self.reason_code,
            "detail": dict(self.detail),
            "embargo_checksum": self.embargo_checksum,
            "policy_hash": self.policy_hash,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class LedgerQueryFilter:
    """漏斗折损归因台账查询过滤条件。"""

    request_id: str | None = None
    stage_name: str | None = None
    reason_code: str | None = None
    depot_id: str | None = None
    sku_id: str | None = None
    limit: int = 100


@dataclass(frozen=True)
class FunnelAttributionSnapshot:
    """单次召回请求跨温层、临期禁售与仓配容量三阶段的漏斗折损快照。"""

    request_id: str
    total_fused_input: int
    survived_count: int
    total_dropped: int
    drops_by_stage: dict[str, int]
    drops_by_reason: dict[str, int]
    embargo_checksum: str
    policy_hash: str
    records: tuple[StageDropRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "total_fused_input": self.total_fused_input,
            "survived_count": self.survived_count,
            "total_dropped": self.total_dropped,
            "drops_by_stage": dict(self.drops_by_stage),
            "drops_by_reason": dict(self.drops_by_reason),
            "embargo_checksum": self.embargo_checksum,
            "policy_hash": self.policy_hash,
            "records": [r.to_dict() for r in self.records],
        }


@dataclass(frozen=True)
class LedgerAuditSummary:
    """全库漏斗折损归因台账聚合统计与完整性摘要。"""

    total_records: int
    distinct_requests: int
    by_stage: dict[str, int]
    by_reason: dict[str, int]
    by_depot: dict[str, int]
    latest_embargo_checksum: str
    distinct_embargo_checksums: tuple[str, ...]
    ledger_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_records": self.total_records,
            "distinct_requests": self.distinct_requests,
            "by_stage": dict(self.by_stage),
            "by_reason": dict(self.by_reason),
            "by_depot": dict(self.by_depot),
            "latest_embargo_checksum": self.latest_embargo_checksum,
            "distinct_embargo_checksums": list(self.distinct_embargo_checksums),
            "ledger_digest": self.ledger_digest,
        }
