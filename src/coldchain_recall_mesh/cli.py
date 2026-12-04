"""冷链生鲜多路召回与履约门禁引擎命令行工具（纯标准库 argparse）。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from coldchain_recall_mesh.api import ColdchainMeshRuntime
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState, VehicleColdPolicy
from coldchain_recall_mesh.expiry_embargo_gate.contracts import EmbargoDirective
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import PipelineRecallRequest
from coldchain_recall_mesh.multi_channel_fusion.contracts import ChannelCandidate


def _default_sample_dir() -> Path:
    return Path(
        os.environ.get("COLDCHAIN_SAMPLE_DIR")
        or Path(__file__).resolve().parents[2] / "sample_data"
    )


def _run_demo(args: argparse.Namespace) -> dict[str, Any]:
    sample_dir = Path(args.sample_dir or _default_sample_dir())
    normal_path = sample_dir / "coldchain_normal_scenario.json"
    update_path = sample_dir / "embargo_and_capacity_updates.json"

    with tempfile.TemporaryDirectory(prefix="coldchain_demo_") as tmp_dir:
        db_file = Path(args.db_path) if args.db_path else (Path(tmp_dir) / "demo.sqlite3")
        runtime = ColdchainMeshRuntime(
            db_path=db_file,
            config_path=args.config,
            sample_dir=sample_dir,
            bootstrap_default_scenario=False,
        )
        bootstrap_counts = runtime.load_scenario_file(normal_path)
        scenario = runtime.default_scenario
        req_cfg = scenario["default_request"]
        raw_cands = [ChannelCandidate.from_dict(c) for c in scenario["raw_candidates"]]

        before_resp = runtime.bridge.execute_recall_pipeline(
            request=PipelineRecallRequest(
                request_id=str(req_cfg["request_id"]),
                query_text=str(req_cfg["query_text"]),
                as_of_ts=int(req_cfg["as_of_ts"]),
                depot_id=str(req_cfg["depot_id"]),
                top_k=int(req_cfg["top_k"]),
                user_tier=str(req_cfg.get("user_tier", "plus")),
            ),
            raw_candidates=raw_cands,
        )

        # 应用批次禁售与仓容变更联动，验证 SQLite WAL 跨模块即时生效
        with update_path.open("r", encoding="utf-8") as handle:
            upd = json.load(handle)
        upd_ts = int(upd["updated_at"])
        for raw_emb in upd.get("new_embargoes", []):
            runtime.expiry_gate.publish_embargo(EmbargoDirective.from_dict(raw_emb))
        for raw_slot in upd.get("depot_slot_updates", []):
            runtime.depot_filter.upsert_depot_slot(
                DepotSlotState.from_dict(raw_slot), updated_at=upd_ts
            )
        if "updated_vehicle_policy" in upd:
            runtime.depot_filter.update_policy(
                VehicleColdPolicy.from_dict(upd["updated_vehicle_policy"])
            )

        after_resp = runtime.bridge.execute_recall_pipeline(
            request=PipelineRecallRequest(
                request_id=f"{req_cfg['request_id']}-after-update",
                query_text=str(req_cfg["query_text"]),
                as_of_ts=upd_ts,
                depot_id=str(req_cfg["depot_id"]),
                top_k=int(req_cfg["top_k"]),
                user_tier=str(req_cfg.get("user_tier", "plus")),
            ),
            raw_candidates=raw_cands,
        )

        return {
            "mode": "demo",
            "bootstrap": bootstrap_counts,
            "before_update": before_resp.to_dict(),
            "after_embargo_and_capacity_update": after_resp.to_dict(),
            "ledger_summary": runtime.drop_ledger.summarize_funnel().to_dict(),
            "ledger_integrity": runtime.drop_ledger.verify_ledger_integrity(),
            "depot_cache_stats": runtime.depot_filter.cache_stats(),
        }


def _run_degraded(args: argparse.Namespace) -> dict[str, Any]:
    sample_dir = Path(args.sample_dir or _default_sample_dir())
    degraded_path = sample_dir / "coldchain_degraded_scenario.json"

    with tempfile.TemporaryDirectory(prefix="coldchain_degraded_") as tmp_dir:
        db_file = Path(args.db_path) if args.db_path else (Path(tmp_dir) / "degraded.sqlite3")
        runtime = ColdchainMeshRuntime(
            db_path=db_file,
            config_path=args.config,
            sample_dir=sample_dir,
            bootstrap_default_scenario=False,
        )
        runtime.load_scenario_file(degraded_path)
        scenario = runtime.default_scenario
        req_cfg = scenario["default_request"]
        raw_cands = [ChannelCandidate.from_dict(c) for c in scenario["raw_candidates"]]

        resp = runtime.bridge.execute_recall_pipeline(
            request=PipelineRecallRequest(
                request_id=str(req_cfg["request_id"]),
                query_text=str(req_cfg["query_text"]),
                as_of_ts=int(req_cfg["as_of_ts"]),
                depot_id=str(req_cfg["depot_id"]),
                top_k=int(req_cfg["top_k"]),
                user_tier=str(req_cfg.get("user_tier", "standard")),
            ),
            raw_candidates=raw_cands,
        )
        return {
            "mode": "degraded",
            "response": resp.to_dict(),
            "ledger_summary": runtime.drop_ledger.summarize_funnel().to_dict(),
        }


def _open_persistent_runtime(args: argparse.Namespace, bootstrap: bool = True) -> ColdchainMeshRuntime:
    db_path = args.db_path or os.environ.get("COLDCHAIN_DB_PATH") or str(
        Path(tempfile.gettempdir()) / "coldchain_recall_mesh.sqlite3"
    )
    return ColdchainMeshRuntime(
        db_path=db_path,
        config_path=args.config,
        sample_dir=args.sample_dir,
        bootstrap_default_scenario=bootstrap,
    )


def _run_embargo(args: argparse.Namespace) -> dict[str, Any]:
    runtime = _open_persistent_runtime(args, bootstrap=False)
    now_ts = int(args.issued_at or time.time())
    if args.list:
        active = runtime.expiry_gate.list_active_embargoes()
        return {
            "embargo_checksum": runtime.expiry_gate.current_embargo_checksum(),
            "active_count": len(active),
            "embargoes": [e.to_dict() for e in active],
        }
    if args.lift:
        if not args.lot_id:
            raise ValueError("--lift 需要同时指定 --lot-id")
        checksum = runtime.expiry_gate.lift_embargo(args.lot_id, updated_at=now_ts)
        return {"action": "lift", "lot_id": args.lot_id, "embargo_checksum": checksum}
    if not args.lot_id or not args.sku_id:
        raise ValueError("发布禁售需指定 --lot-id 与 --sku-id，或使用 --list 查看生效列表")
    directive = EmbargoDirective(
        lot_id=args.lot_id,
        sku_id=args.sku_id,
        reason_code=args.reason_code,
        severity=args.severity,
        issued_at=now_ts,
        notes=args.notes,
    )
    checksum = runtime.expiry_gate.publish_embargo(directive)
    return {"action": "publish", "directive": directive.to_dict(), "embargo_checksum": checksum}


def _run_recall(args: argparse.Namespace) -> dict[str, Any]:
    runtime = _open_persistent_runtime(args, bootstrap=False)
    scenario_path = Path(args.scenario) if args.scenario else (
        _default_sample_dir() / "coldchain_normal_scenario.json"
    )
    runtime.load_scenario_file(scenario_path)
    default_req = runtime.default_scenario.get("default_request", {})
    raw_cands = [
        ChannelCandidate.from_dict(c) for c in runtime.default_scenario.get("raw_candidates", [])
    ]
    req = PipelineRecallRequest(
        request_id=args.request_id or f"cli-recall-{int(time.time())}",
        query_text=args.query or str(default_req.get("query_text", "冷冻黑虎虾仁 500g")),
        as_of_ts=int(args.as_of_ts or default_req.get("as_of_ts", int(time.time()))),
        depot_id=args.depot_id or str(default_req.get("depot_id", "depot-sh-01")),
        top_k=int(args.top_k),
    )
    resp = runtime.bridge.execute_recall_pipeline(req, raw_cands)
    return resp.to_dict()


def _run_depot_load(args: argparse.Namespace) -> dict[str, Any]:
    runtime = _open_persistent_runtime(args, bootstrap=False)
    if args.temp_zone is not None and args.depot_id:
        slot = DepotSlotState(
            depot_id=args.depot_id,
            temp_zone=args.temp_zone,
            max_slots=int(args.max_slots),
            used_slots=int(args.used_slots),
            coldpack_capacity_kg=float(args.coldpack_cap),
            coldpack_used_kg=float(args.coldpack_used),
            ambient_temp_c=float(args.ambient_temp),
        )
        saved = runtime.depot_filter.upsert_depot_slot(slot, updated_at=int(time.time()))
        return {
            "action": "upsert",
            "slot": saved.to_dict(),
            "policy_hash": runtime.depot_filter.current_policy.compute_policy_hash(),
        }
    statuses = runtime.depot_filter.get_depot_statuses(depot_id=args.depot_id)
    return {
        "policy_hash": runtime.depot_filter.current_policy.compute_policy_hash(),
        "depots": [s.to_dict() for s in statuses],
    }


def _run_ledger(args: argparse.Namespace) -> dict[str, Any]:
    runtime = _open_persistent_runtime(args, bootstrap=False)
    records = runtime.drop_ledger.query_drops(
        request_id=args.request_id,
        stage_name=args.stage,
        reason_code=args.reason,
        limit=int(args.limit),
    )
    return {
        "records": [r.to_dict() for r in records],
        "summary": runtime.drop_ledger.summarize_funnel().to_dict(),
        "integrity": runtime.drop_ledger.verify_ledger_integrity(),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coldchain-mesh",
        description="生鲜冷链多路召回秩融合、温层履约网格拦截与临期禁售联动引擎 CLI",
    )
    parser.add_argument("--db-path", default=None, help="SQLite WAL 状态库路径")
    parser.add_argument("--config", default=None, help="JSON 配置文件路径")
    parser.add_argument("--sample-dir", default=None, help="样例数据目录路径")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="运行正常冷链召回与禁售/仓容联动演示")
    sub.add_parser("degraded", help="运行极值分数、临期边界与满载退化压力演示")

    p_emb = sub.add_parser("embargo", help="发布、解除或查询批次禁售指令")
    p_emb.add_argument("--list", action="store_true")
    p_emb.add_argument("--lift", action="store_true")
    p_emb.add_argument("--lot-id", default=None)
    p_emb.add_argument("--sku-id", default=None)
    p_emb.add_argument("--reason-code", default="BATCH_EMBARGO_LOCK")
    p_emb.add_argument("--severity", default="CRITICAL")
    p_emb.add_argument("--issued-at", type=int, default=None)
    p_emb.add_argument("--notes", default="")

    p_rec = sub.add_parser("recall", help="执行单次生鲜冷链召回重排")
    p_rec.add_argument("--request-id", default=None)
    p_rec.add_argument("--query", default=None)
    p_rec.add_argument("--depot-id", default=None)
    p_rec.add_argument("--as-of-ts", type=int, default=None)
    p_rec.add_argument("--top-k", type=int, default=8)
    p_rec.add_argument("--scenario", default=None)

    p_dep = sub.add_parser("depot-load", help="查询或更新前置仓温层槽位与冷媒载重")
    p_dep.add_argument("--depot-id", default=None)
    p_dep.add_argument("--temp-zone", default=None)
    p_dep.add_argument("--max-slots", type=int, default=12)
    p_dep.add_argument("--used-slots", type=int, default=0)
    p_dep.add_argument("--coldpack-cap", type=float, default=18.0)
    p_dep.add_argument("--coldpack-used", type=float, default=0.0)
    p_dep.add_argument("--ambient-temp", type=float, default=24.0)

    p_led = sub.add_parser("ledger", help="查询跨阶段漏斗折损归因台账")
    p_led.add_argument("--request-id", default=None)
    p_led.add_argument("--stage", default=None)
    p_led.add_argument("--reason", default=None)
    p_led.add_argument("--limit", type=int, default=50)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "demo": _run_demo,
        "degraded": _run_degraded,
        "embargo": _run_embargo,
        "recall": _run_recall,
        "depot-load": _run_depot_load,
        "ledger": _run_ledger,
    }
    try:
        output = dispatch[args.command](args)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
