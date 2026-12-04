"""SQLite WAL 冷链状态库与原子配置读写工具。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


class ColdchainMeshError(Exception):
    """冷链召回网格基础领域异常。"""


class ConfigValidationError(ColdchainMeshError):
    """冷链网格配置校验失败异常。"""


class EmbargoStateError(ColdchainMeshError):
    """批次禁售状态读写异常。"""


@dataclass(frozen=True)
class EmbargoStateSnapshot:
    """单一生效状态快照：与校验和同源读取的生效禁售指令集合。"""

    directives: tuple[dict[str, Any], ...]
    embargo_checksum: str


@dataclass(frozen=True)
class RecallReceiptRecord:
    """已持久化的可履约回执（按 request_id 幂等）。"""

    request_id: str
    request_fingerprint: str
    response_json: str
    receipt_digest: str
    embargo_checksum: str
    policy_hash: str
    created_at: int


@dataclass(frozen=True)
class ReceiptWriteOutcome:
    """回执落库结果：`created=False` 表示命中既有幂等回执，本次未新写。"""

    record: RecallReceiptRecord
    created: bool


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lot_embargoes (
    lot_id TEXT PRIMARY KEY,
    sku_id TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    severity TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_lot_embargoes_sku_active
    ON lot_embargoes (sku_id, active);

CREATE TABLE IF NOT EXISTS depot_zone_slots (
    depot_id TEXT NOT NULL,
    temp_zone TEXT NOT NULL,
    max_slots INTEGER NOT NULL,
    used_slots INTEGER NOT NULL,
    coldpack_capacity_kg REAL NOT NULL,
    coldpack_used_kg REAL NOT NULL,
    ambient_temp_c REAL NOT NULL DEFAULT 24.0,
    state_version INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (depot_id, temp_zone)
);

CREATE TABLE IF NOT EXISTS funnel_drop_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    query_text TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    depot_id TEXT NOT NULL,
    stage_name TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    embargo_checksum TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    recorded_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_funnel_drop_req
    ON funnel_drop_ledger (request_id, stage_name);

CREATE INDEX IF NOT EXISTS idx_funnel_drop_reason
    ON funnel_drop_ledger (reason_code, recorded_at);

CREATE TABLE IF NOT EXISTS mesh_meta (
    meta_key TEXT PRIMARY KEY,
    meta_val TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- 可履约回执表：以 request_id 为幂等主键，保证同一请求重试返回同一回执且不重复落台账
CREATE TABLE IF NOT EXISTS recall_receipts (
    request_id TEXT PRIMARY KEY,
    request_fingerprint TEXT NOT NULL,
    response_json TEXT NOT NULL,
    receipt_digest TEXT NOT NULL,
    embargo_checksum TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_recall_receipts_digest
    ON recall_receipts (receipt_digest, created_at);
"""


def compute_embargo_checksum_from_rows(rows: list[Any]) -> str:
    """按给定生效禁售行集合生成确定性 SHA-256 前 16 位摘要。

    行可为 sqlite3.Row 或 dict，必须包含 lot_id / sku_id / reason_code /
    severity / issued_at 字段，expires_at 允许为 NULL。用于让“读取生效集”
    与“计算校验和”发生在同一快照读事务内，避免禁售变更与召回并发时出现
    半新半旧的混合裁决。
    """
    payload: list[str] = []
    for r in rows:
        exp = r["expires_at"]
        exp_val = -1 if exp is None else int(exp)
        payload.append(
            f"{r['lot_id']}|{r['sku_id']}|{r['reason_code']}|"
            f"{r['severity']}|{int(r['issued_at'])}|{exp_val}"
        )
    raw = "\n".join(payload).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


EMBARGO_SNAPSHOT_SQL = """
SELECT lot_id, sku_id, reason_code, severity, issued_at, expires_at
FROM lot_embargoes
WHERE active = 1
ORDER BY lot_id ASC
"""


def _checksum_from_open_conn(conn: sqlite3.Connection) -> str:
    """在调用方已开启的事务/读连接内计算禁售校验和。"""
    rows = conn.execute(EMBARGO_SNAPSHOT_SQL).fetchall()
    return compute_embargo_checksum_from_rows(list(rows))


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """以临时文件写入后原子替换目标 JSON，防止半写损坏。"""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mesh_tmp_", suffix=".json", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return dest


def load_mesh_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """读取并校验冷链网格默认运行配置。"""
    resolved = Path(
        config_path
        or os.environ.get("COLDCHAIN_CONFIG_PATH")
        or Path(__file__).resolve().parents[3] / "configs" / "coldchain_mesh.json"
    )
    if not resolved.is_file():
        raise ConfigValidationError(f"配置文件不存在: {resolved}")
    with resolved.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ConfigValidationError("配置文件根节点必须为 JSON 对象")
    required_keys = (
        "rrf_k",
        "channel_weights",
        "near_expiry_buffer_seconds",
        "thermal_transit_limits_min",
        "default_vehicle_policy",
        "rerank_weights",
    )
    missing = [key for key in required_keys if key not in data]
    if missing:
        raise ConfigValidationError(f"配置文件缺少关键字段: {', '.join(missing)}")
    if float(data["rrf_k"]) <= 0.0:
        raise ConfigValidationError("rrf_k 必须为正数")
    return data


class MeshStateDB:
    """基于 SQLite WAL 的冷链网格跨模块共享状态管理器。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._bootstrap()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _bootstrap(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def get_journal_mode(self) -> str:
        with self.readonly() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def compute_embargo_checksum(self) -> str:
        """按当前生效禁售指令集合生成确定性 SHA-256 摘要。"""
        with self.readonly() as conn:
            return _checksum_from_open_conn(conn)

    def read_embargo_state_snapshot(self, write_lock: bool = False) -> "EmbargoStateSnapshot":
        """在同一连接与同一读事务内一次性读取生效禁售集合及其校验和。

        `write_lock=True` 时以 BEGIN IMMEDIATE 获取写锁，使“读取生效集—计算校验和”
        与并发禁售发布串行化：召回要么看到变更前的整份旧生效集，要么看到整份新生效集，
        绝不出现列表已含新批次而校验和仍按旧集计算的半新半旧竞态。
        """
        with self._lock:
            conn = self._connect()
            try:
                if write_lock:
                    conn.execute("BEGIN IMMEDIATE;")
                else:
                    conn.execute("BEGIN;")
                rows = conn.execute(
                    """
                    SELECT lot_id, sku_id, reason_code, severity, issued_at, expires_at, active, notes
                    FROM lot_embargoes
                    WHERE active = 1
                    ORDER BY issued_at DESC, lot_id ASC
                    """
                ).fetchall()
                checksum = compute_embargo_checksum_from_rows(list(rows))
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()
        return EmbargoStateSnapshot(
            directives=tuple(dict(r) for r in rows),
            embargo_checksum=checksum,
        )

    def get_meta(self, key: str, default: str = "") -> str:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT meta_val FROM mesh_meta WHERE meta_key = ?", (key,)
            ).fetchone()
            return str(row["meta_val"]) if row else default

    def set_meta(self, key: str, value: str, updated_at: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mesh_meta (meta_key, meta_val, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(meta_key) DO UPDATE SET
                    meta_val = excluded.meta_val,
                    updated_at = excluded.updated_at
                """,
                (key, value, int(updated_at)),
            )

    def get_recall_receipt(self, request_id: str) -> RecallReceiptRecord | None:
        """按 request_id 读取既有可履约回执（重试幂等入口）。"""
        with self.readonly() as conn:
            row = conn.execute(
                """
                SELECT request_id, request_fingerprint, response_json, receipt_digest,
                       embargo_checksum, policy_hash, created_at
                FROM recall_receipts
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
        if row is None:
            return None
        return RecallReceiptRecord(
            request_id=str(row["request_id"]),
            request_fingerprint=str(row["request_fingerprint"]),
            response_json=str(row["response_json"]),
            receipt_digest=str(row["receipt_digest"]),
            embargo_checksum=str(row["embargo_checksum"]),
            policy_hash=str(row["policy_hash"]),
            created_at=int(row["created_at"]),
        )

    def reserve_recall_receipt(
        self,
        request_id: str,
        request_fingerprint: str,
        created_at: int,
        stale_after_seconds: int = 60,
    ) -> tuple[str, RecallReceiptRecord | None]:
        """原子占位同一 request_id 的回执执行权。

        返回 (status, record)：
        - `"claimed"`：本次取得执行权（可能是新建占位，或接管过期占位），应继续执行管线；
        - `"exists"`：已有完整回执，应直接复用；
        - `"in_flight"`：另一请求正持占位执行，调用方应短暂等待后回读；
        - `"conflict"`：同键占位绑定了不同请求指纹，拒绝混用。
        """
        with self.transaction() as conn:
            row = conn.execute(
                """
                SELECT request_id, request_fingerprint, response_json, receipt_digest,
                       embargo_checksum, policy_hash, created_at
                FROM recall_receipts
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO recall_receipts (
                        request_id, request_fingerprint, response_json, receipt_digest,
                        embargo_checksum, policy_hash, created_at
                    )
                    VALUES (?, ?, '', '', '', '', ?)
                    """,
                    (request_id, request_fingerprint, int(created_at)),
                )
                return "claimed", None

            existing = RecallReceiptRecord(
                request_id=str(row["request_id"]),
                request_fingerprint=str(row["request_fingerprint"]),
                response_json=str(row["response_json"]),
                receipt_digest=str(row["receipt_digest"]),
                embargo_checksum=str(row["embargo_checksum"]),
                policy_hash=str(row["policy_hash"]),
                created_at=int(row["created_at"]),
            )
            if existing.response_json:
                if existing.request_fingerprint != request_fingerprint:
                    return "conflict", existing
                return "exists", existing
            if existing.request_fingerprint != request_fingerprint:
                return "conflict", existing
            if int(created_at) - existing.created_at > int(stale_after_seconds):
                # 崩溃遗留的过期占位：接管执行权
                conn.execute(
                    "UPDATE recall_receipts SET created_at = ? WHERE request_id = ?",
                    (int(created_at), request_id),
                )
                return "claimed", None
            return "in_flight", existing

    def finalize_recall_receipt(
        self,
        request_id: str,
        request_fingerprint: str,
        response_json: str,
        receipt_digest: str,
        embargo_checksum: str,
        policy_hash: str,
        created_at: int,
    ) -> bool:
        """用占位行回填完整回执；仅当占位仍属同一请求指纹时成功。"""
        with self.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE recall_receipts
                SET request_fingerprint = ?, response_json = ?, receipt_digest = ?,
                    embargo_checksum = ?, policy_hash = ?, created_at = ?
                WHERE request_id = ? AND request_fingerprint = ? AND response_json = ''
                """,
                (
                    request_fingerprint,
                    response_json,
                    receipt_digest,
                    embargo_checksum,
                    policy_hash,
                    int(created_at),
                    request_id,
                    request_fingerprint,
                ),
            )
            return bool(updated.rowcount)

    def release_recall_receipt(self, request_id: str, request_fingerprint: str) -> bool:
        """放弃未完成的占位，允许后续重试重新执行管线。"""
        with self.transaction() as conn:
            deleted = conn.execute(
                """
                DELETE FROM recall_receipts
                WHERE request_id = ? AND request_fingerprint = ? AND response_json = ''
                """,
                (request_id, request_fingerprint),
            )
            return bool(deleted.rowcount)

    def put_recall_receipt(
        self,
        request_id: str,
        request_fingerprint: str,
        response_json: str,
        receipt_digest: str,
        embargo_checksum: str,
        policy_hash: str,
        created_at: int,
    ) -> ReceiptWriteOutcome:
        """以 request_id 为主键幂等写入回执；并发重试时后到者读取先到者结果。

        使用 INSERT ... ON CONFLICT DO NOTHING 并在唯一键冲突后回读：
        同一 request_id 只有第一份回执生效，后续重试一律复用先写回执，
        从而“同一请求重试不新增拦截记录”。
        """
        with self.transaction() as conn:
            inserted = conn.execute(
                """
                INSERT INTO recall_receipts (
                    request_id, request_fingerprint, response_json, receipt_digest,
                    embargo_checksum, policy_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_id) DO NOTHING
                """,
                (
                    request_id,
                    request_fingerprint,
                    response_json,
                    receipt_digest,
                    embargo_checksum,
                    policy_hash,
                    int(created_at),
                ),
            )
            row = conn.execute(
                """
                SELECT request_id, request_fingerprint, response_json, receipt_digest,
                       embargo_checksum, policy_hash, created_at
                FROM recall_receipts
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
        record = RecallReceiptRecord(
            request_id=str(row["request_id"]),
            request_fingerprint=str(row["request_fingerprint"]),
            response_json=str(row["response_json"]),
            receipt_digest=str(row["receipt_digest"]),
            embargo_checksum=str(row["embargo_checksum"]),
            policy_hash=str(row["policy_hash"]),
            created_at=int(row["created_at"]),
        )
        return ReceiptWriteOutcome(record=record, created=bool(inserted.rowcount))

    def export_state_snapshot(self, output_path: str | Path) -> Path:
        """导出当前 SQLite 状态为原子 JSON 快照用于审计或离线回放。"""
        with self.readonly() as conn:
            embargoes = [
                dict(r)
                for r in conn.execute("SELECT * FROM lot_embargoes ORDER BY lot_id ASC").fetchall()
            ]
            depots = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM depot_zone_slots ORDER BY depot_id ASC, temp_zone ASC"
                ).fetchall()
            ]
            drop_count = int(
                conn.execute("SELECT COUNT(*) FROM funnel_drop_ledger").fetchone()[0]
            )
        snapshot = {
            "embargo_checksum": self.compute_embargo_checksum(),
            "embargoes": embargoes,
            "depot_zone_slots": depots,
            "funnel_drop_count": drop_count,
        }
        return atomic_write_json(output_path, snapshot)
