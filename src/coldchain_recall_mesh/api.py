"""纯 Python 标准库 HTTP API 与无网络可测试路由分发器（ThreadingHTTPServer）。"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from coldchain_recall_mesh.core.mesh_state_db import (
    ColdchainMeshError,
    MeshStateDB,
    load_mesh_config,
)
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState, VehicleColdPolicy
from coldchain_recall_mesh.depot_capacity_filter.service import DepotCapacityFilterService
from coldchain_recall_mesh.expiry_embargo_gate.contracts import EmbargoDirective
from coldchain_recall_mesh.expiry_embargo_gate.service import ExpiryEmbargoGateService
from coldchain_recall_mesh.fresh_query_encoder.service import FreshQueryEncoderService
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import (
    PipelineRecallRequest,
    RerankWeights,
)
from coldchain_recall_mesh.fulfillment_rank_bridge.service import FulfillmentRankBridgeService
from coldchain_recall_mesh.multi_channel_fusion.contracts import ChannelCandidate
from coldchain_recall_mesh.multi_channel_fusion.service import MultiChannelFusionService
from coldchain_recall_mesh.recall_drop_ledger.service import RecallDropLedgerService
from coldchain_recall_mesh.temp_zone_validator.service import TempZoneValidatorService

API_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与 SQLite WAL 状态"},
    {"method": "GET", "path": "/routes", "summary": "列出全部可用 HTTP 路由"},
    {"method": "POST", "path": "/api/recall", "summary": "执行生鲜冷链多路召回、三门禁拦截与履约重排"},
    {"method": "GET", "path": "/api/embargo", "summary": "查询当前生效的批次禁售指令与校验和"},
    {"method": "POST", "path": "/api/embargo", "summary": "发布或解除批次禁售指令并即时生效"},
    {"method": "GET", "path": "/api/recall/receipt", "summary": "按 request_id 查询已落库的幂等可履约回执"},
    {"method": "GET", "path": "/api/depot/status", "summary": "查询前置仓温层槽位负载与缓存统计"},
    {"method": "POST", "path": "/api/depot/status", "summary": "更新前置仓温层槽位负载或冷媒运力策略"},
    {"method": "GET", "path": "/api/ledger", "summary": "查询跨阶段召回漏斗折损归因台账与完整性摘要"},
)


class ColdchainMeshRuntime:
    """组装全部 7 个独立子系统及共享 SQLite WAL 状态库的运行时容器。"""

    def __init__(
        self,
        db_path: str | Path,
        config_path: str | Path | None = None,
        sample_dir: str | Path | None = None,
        bootstrap_default_scenario: bool = True,
    ) -> None:
        self.mesh_config = load_mesh_config(config_path)
        self.state_db = MeshStateDB(db_path)
        self.sample_dir = Path(
            sample_dir
            or os.environ.get("COLDCHAIN_SAMPLE_DIR")
            or Path(__file__).resolve().parents[2] / "sample_data"
        )
        self.query_encoder = FreshQueryEncoderService()
        self.channel_fusion = MultiChannelFusionService.from_mesh_config(self.mesh_config)
        self.thermal_validator = TempZoneValidatorService.from_mesh_config(self.mesh_config)
        self.expiry_gate = ExpiryEmbargoGateService.from_mesh_config(
            self.state_db, self.mesh_config
        )
        self.depot_filter = DepotCapacityFilterService.from_mesh_config(
            self.state_db, self.mesh_config
        )
        self.drop_ledger = RecallDropLedgerService(self.state_db)
        self.bridge = FulfillmentRankBridgeService(
            query_encoder=self.query_encoder,
            channel_fusion=self.channel_fusion,
            thermal_validator=self.thermal_validator,
            expiry_gate=self.expiry_gate,
            depot_filter=self.depot_filter,
            drop_ledger=self.drop_ledger,
            rerank_weights=RerankWeights.from_dict(self.mesh_config.get("rerank_weights", {})),
            state_db=self.state_db,
        )
        self.default_scenario: dict[str, Any] = {}
        if bootstrap_default_scenario:
            normal_file = self.sample_dir / "coldchain_normal_scenario.json"
            if normal_file.is_file():
                self.load_scenario_file(normal_file)

    def load_scenario_file(self, scenario_path: str | Path) -> dict[str, int]:
        """从 JSON 场景文件加载语料、温层网格、批次档案、禁售与仓配负载。"""
        with Path(scenario_path).open("r", encoding="utf-8") as handle:
            scenario = json.load(handle)
        self.default_scenario = scenario
        return self.bridge.bootstrap_scenario(scenario)


def _first_param(query_params: dict[str, list[str]], key: str) -> str | None:
    values = query_params.get(key)
    if not values:
        return None
    val = values[0].strip()
    return val or None


def execute_route(
    runtime: ColdchainMeshRuntime,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    query_params: dict[str, list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """无端口纯函数路由分发器，供 ThreadingHTTPServer 与单元测试直接调用。"""
    verb = method.upper()
    clean_path = path.rstrip("/") or "/"
    qparams = query_params or {}
    payload = body if isinstance(body, dict) else {}

    try:
        if verb == "GET" and clean_path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": runtime.mesh_config.get("service_name", "coldchain_recall_mesh"),
                "journal_mode": runtime.state_db.get_journal_mode(),
                "embargo_checksum": runtime.expiry_gate.current_embargo_checksum(),
                "policy_hash": runtime.depot_filter.current_policy.compute_policy_hash(),
            }

        if verb == "GET" and clean_path == "/routes":
            return HTTPStatus.OK, {"routes": list(API_ROUTES)}

        if verb == "POST" and clean_path == "/api/recall":
            default_req = runtime.default_scenario.get("default_request", {})
            req = PipelineRecallRequest(
                request_id=str(payload.get("request_id") or f"req-{int(time.time() * 1000)}"),
                query_text=str(payload.get("query_text", default_req.get("query_text", "冷冻黑虎虾仁 500g"))),
                as_of_ts=int(payload.get("as_of_ts", default_req.get("as_of_ts", int(time.time())))),
                depot_id=str(payload.get("depot_id", default_req.get("depot_id", "depot-sh-01"))),
                top_k=int(payload.get("top_k", default_req.get("top_k", 10))),
                user_tier=str(payload.get("user_tier", default_req.get("user_tier", "standard"))),
            )
            raw_list = payload.get("raw_candidates")
            if raw_list is None:
                raw_list = runtime.default_scenario.get("raw_candidates", [])
            candidates = [ChannelCandidate.from_dict(item) for item in raw_list]
            response = runtime.bridge.execute_recall_pipeline(
                request=req,
                raw_candidates=candidates,
                record_to_ledger=bool(payload.get("record_to_ledger", True)),
                replay_cached_receipt=bool(payload.get("replay_cached_receipt", True)),
            )
            return HTTPStatus.OK, response.to_dict()

        if verb == "GET" and clean_path == "/api/recall/receipt":
            request_id = _first_param(qparams, "request_id")
            if not request_id:
                return HTTPStatus.BAD_REQUEST, {"error": "查询回执需提供 request_id"}
            record = runtime.state_db.get_recall_receipt(request_id)
            if record is None:
                return HTTPStatus.NOT_FOUND, {"error": f"未找到回执: {request_id}"}
            if not record.response_json:
                # 占位尚未回填：同一请求仍在执行中
                return HTTPStatus.ACCEPTED, {
                    "request_id": record.request_id,
                    "status": "IN_FLIGHT",
                    "request_fingerprint": record.request_fingerprint,
                }
            return HTTPStatus.OK, {
                "request_id": record.request_id,
                "request_fingerprint": record.request_fingerprint,
                "receipt_digest": record.receipt_digest,
                "embargo_checksum": record.embargo_checksum,
                "policy_hash": record.policy_hash,
                "created_at": record.created_at,
                "receipt": json.loads(record.response_json)["receipt"],
            }

        if verb == "GET" and clean_path == "/api/embargo":
            active = runtime.expiry_gate.list_active_embargoes()
            return HTTPStatus.OK, {
                "embargo_checksum": runtime.expiry_gate.current_embargo_checksum(),
                "active_count": len(active),
                "embargoes": [item.to_dict() for item in active],
            }

        if verb == "POST" and clean_path == "/api/embargo":
            action = str(payload.get("action", "publish")).lower()
            now_ts = int(payload.get("issued_at", payload.get("updated_at", int(time.time()))))
            if action == "lift":
                lot_id = str(payload.get("lot_id", "")).strip()
                if not lot_id:
                    return HTTPStatus.BAD_REQUEST, {"error": "解除禁售需提供 lot_id"}
                checksum = runtime.expiry_gate.lift_embargo(lot_id=lot_id, updated_at=now_ts)
                return HTTPStatus.OK, {
                    "action": "lift",
                    "lot_id": lot_id,
                    "embargo_checksum": checksum,
                }
            directive = EmbargoDirective.from_dict(
                {
                    **payload,
                    "issued_at": now_ts,
                }
            )
            checksum = runtime.expiry_gate.publish_embargo(directive)
            return HTTPStatus.OK, {
                "action": "publish",
                "directive": directive.to_dict(),
                "embargo_checksum": checksum,
            }

        if verb == "GET" and clean_path == "/api/depot/status":
            depot_id = _first_param(qparams, "depot_id")
            statuses = runtime.depot_filter.get_depot_statuses(depot_id=depot_id)
            return HTTPStatus.OK, {
                "policy_hash": runtime.depot_filter.current_policy.compute_policy_hash(),
                "cache_stats": runtime.depot_filter.cache_stats(),
                "depots": [s.to_dict() for s in statuses],
            }

        if verb == "POST" and clean_path == "/api/depot/status":
            updated_at = int(payload.get("updated_at", int(time.time())))
            updated_slot = None
            if "depot_id" in payload and "temp_zone" in payload:
                slot = DepotSlotState.from_dict(payload)
                updated_slot = runtime.depot_filter.upsert_depot_slot(slot, updated_at=updated_at)
            new_policy_hash = runtime.depot_filter.current_policy.compute_policy_hash()
            if isinstance(payload.get("vehicle_policy"), dict):
                new_policy_hash = runtime.depot_filter.update_policy(
                    VehicleColdPolicy.from_dict(payload["vehicle_policy"])
                )
            return HTTPStatus.OK, {
                "updated_slot": updated_slot.to_dict() if updated_slot else None,
                "policy_hash": new_policy_hash,
                "cache_stats": runtime.depot_filter.cache_stats(),
            }

        if verb == "GET" and clean_path == "/api/ledger":
            limit_raw = _first_param(qparams, "limit")
            limit = int(limit_raw) if limit_raw and limit_raw.isdigit() else 100
            records = runtime.drop_ledger.query_drops(
                request_id=_first_param(qparams, "request_id"),
                stage_name=_first_param(qparams, "stage_name"),
                reason_code=_first_param(qparams, "reason_code"),
                depot_id=_first_param(qparams, "depot_id"),
                sku_id=_first_param(qparams, "sku_id"),
                limit=limit,
            )
            summary = runtime.drop_ledger.summarize_funnel()
            integrity = runtime.drop_ledger.verify_ledger_integrity()
            return HTTPStatus.OK, {
                "records": [r.to_dict() for r in records],
                "summary": summary.to_dict(),
                "integrity": integrity,
            }

        return HTTPStatus.NOT_FOUND, {"error": f"未注册路由: {verb} {clean_path}"}
    except (ColdchainMeshError, KeyError, ValueError, TypeError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc)}


def create_http_server(
    runtime: ColdchainMeshRuntime,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """构建绑定到指定冷链运行时的多线程标准库 HTTP 服务。"""

    class MeshHTTPHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            status, result = execute_route(
                runtime=runtime,
                method="GET",
                path=parsed.path,
                query_params=parse_qs(parsed.query),
            )
            self._send_json(status, result)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body_obj = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"非法 JSON 请求体: {exc}"})
                return
            status, result = execute_route(
                runtime=runtime,
                method="POST",
                path=parsed.path,
                body=body_obj,
                query_params=parse_qs(parsed.query),
            )
            self._send_json(status, result)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, int(port)), MeshHTTPHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生鲜冷链多路召回与履约门禁 HTTP 服务")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--db-path",
        default=os.environ.get("COLDCHAIN_DB_PATH")
        or str(Path(tempfile.gettempdir()) / "coldchain_recall_mesh.sqlite3"),
    )
    parser.add_argument("--config", default=os.environ.get("COLDCHAIN_CONFIG_PATH"))
    parser.add_argument("--sample-dir", default=os.environ.get("COLDCHAIN_SAMPLE_DIR"))
    args = parser.parse_args(argv)

    runtime = ColdchainMeshRuntime(
        db_path=args.db_path,
        config_path=args.config,
        sample_dir=args.sample_dir,
        bootstrap_default_scenario=True,
    )
    server = create_http_server(runtime, host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
