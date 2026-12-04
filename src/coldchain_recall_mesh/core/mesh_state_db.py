"""SQLite WAL 冷链状态库与原子配置读写工具。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class ColdchainMeshError(Exception):
    """冷链召回网格基础领域异常。"""


class ConfigValidationError(ColdchainMeshError):
    """冷链网格配置校验失败异常。"""


class EmbargoStateError(ColdchainMeshError):
    """批次禁售状态读写异常。"""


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
"""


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
            rows = conn.execute(
                """
                SELECT lot_id, sku_id, reason_code, severity, issued_at, COALESCE(expires_at, -1) AS exp
                FROM lot_embargoes
                WHERE active = 1
                ORDER BY lot_id ASC
                """
            ).fetchall()
        payload = [
            f"{r['lot_id']}|{r['sku_id']}|{r['reason_code']}|{r['severity']}|{r['issued_at']}|{r['exp']}"
            for r in rows
        ]
        raw = "\n".join(payload).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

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
