"""端到端冷链召回网格集成测试：CLI、纯函数 HTTP 路由、SQLite WAL 跨模块联动与退化压力场景。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from coldchain_recall_mesh.api import ColdchainMeshRuntime, execute_route
from coldchain_recall_mesh.cli import main as cli_main


class TestColdchainMeshE2E(unittest.TestCase):
    """覆盖 HTTP 路由、CLI 子命令、实时禁售/仓容 SQLite WAL 联动及退化场景。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_mesh_")
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.project_root = Path(__file__).resolve().parents[1]
        self.sample_dir = self.project_root / "sample_data"
        self.config_path = self.project_root / "configs" / "coldchain_mesh.json"
        self.runtime = ColdchainMeshRuntime(
            db_path=self.db_path,
            config_path=self.config_path,
            sample_dir=self.sample_dir,
            bootstrap_default_scenario=True,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_healthz_and_routes_endpoints(self) -> None:
        """验证 /healthz 与 /routes 返回 SQLite WAL 模式及完整端点清单。"""
        status, health = execute_route(self.runtime, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")

        r_status, routes_payload = execute_route(self.runtime, "GET", "/routes")
        self.assertEqual(r_status, 200)
        paths = {r["path"] for r in routes_payload["routes"]}
        self.assertTrue({"/healthz", "/routes", "/api/recall", "/api/recall/receipt", "/api/embargo", "/api/depot/status", "/api/ledger"}.issubset(paths))

    def test_recall_receipt_is_idempotent_and_queryable_over_http(self) -> None:
        """同一 request_id 经 /api/recall 重试返回同一回执，不新增台账记录，并可经回执接口查询。"""
        body = {"request_id": "e2e-receipt", "as_of_ts": 1733290000}
        st1, rec1 = execute_route(self.runtime, "POST", "/api/recall", body=body)
        self.assertEqual(st1, 200)
        digest = rec1["receipt"]["receipt_digest"]
        self.assertFalse(rec1["receipt"]["idempotent_reuse"])
        ledger_after_first = execute_route(self.runtime, "GET", "/api/ledger", query_params={"request_id": ["e2e-receipt"]})[1]
        total_after_first = ledger_after_first["summary"]["total_records"]

        st2, rec2 = execute_route(self.runtime, "POST", "/api/recall", body=body)
        self.assertEqual(st2, 200)
        self.assertTrue(rec2["receipt"]["idempotent_reuse"])
        self.assertEqual(rec2["receipt"]["receipt_digest"], digest)
        ledger_after_second = execute_route(self.runtime, "GET", "/api/ledger", query_params={"request_id": ["e2e-receipt"]})[1]
        self.assertEqual(ledger_after_second["summary"]["total_records"], total_after_first)

        st3, receipt_body = execute_route(
            self.runtime, "GET", "/api/recall/receipt", query_params={"request_id": ["e2e-receipt"]}
        )
        self.assertEqual(st3, 200)
        self.assertEqual(receipt_body["receipt_digest"], digest)

    def test_live_embargo_and_depot_update_propagate_to_recall_and_ledger(self) -> None:
        """通过 HTTP API 发布禁售与更新满载槽位后，/api/recall 即刻拦截并在 /api/ledger 留痕。"""
        st1, rec1 = execute_route(self.runtime, "POST", "/api/recall", body={"request_id": "e2e-before"})
        self.assertEqual(st1, 200)
        before_skus = [item["sku_id"] for item in rec1["fulfillable_items"]]
        self.assertIn("SKU-SHRIMP-500", before_skus)
        self.assertIn("SKU-SALMON-300", before_skus)

        # 1) 通过 /api/embargo 立即锁定黑虎虾仁批次
        st_emb, emb_resp = execute_route(
            self.runtime,
            "POST",
            "/api/embargo",
            body={
                "lot_id": "LOT-SHRIMP-241204A",
                "sku_id": "SKU-SHRIMP-500",
                "reason_code": "BATCH_EMBARGO_LOCK",
                "severity": "CRITICAL",
                "issued_at": 1733290200,
                "notes": "端到端禁售测试",
            },
        )
        self.assertEqual(st_emb, 200)
        new_ck = emb_resp["embargo_checksum"]

        # 2) 通过 /api/depot/status 将 depot-sh-01 冷藏区打满，并开启高温策略
        st_dep, dep_resp = execute_route(
            self.runtime,
            "POST",
            "/api/depot/status",
            body={
                "depot_id": "depot-sh-01",
                "temp_zone": "chilled",
                "max_slots": 16,
                "used_slots": 16,
                "coldpack_capacity_kg": 18.0,
                "coldpack_used_kg": 18.0,
                "ambient_temp_c": 37.0,
                "updated_at": 1733290250,
                "vehicle_policy": {
                    "policy_id": "coldpack-v3-surge",
                    "max_coldpack_kg": 16.0,
                    "max_frozen_ratio": 0.55,
                    "reserved_slot_floor": 2,
                    "summer_surge_active": True,
                },
            },
        )
        self.assertEqual(st_dep, 200)
        self.assertEqual(dep_resp["updated_slot"]["used_slots"], 16)

        # 3) 再次调用 /api/recall，黑虎虾仁与冷藏三文鱼均应被拦截
        st2, rec2 = execute_route(
            self.runtime,
            "POST",
            "/api/recall",
            body={"request_id": "e2e-after", "as_of_ts": 1733290300},
        )
        self.assertEqual(st2, 200)
        after_skus = [item["sku_id"] for item in rec2["fulfillable_items"]]
        self.assertNotIn("SKU-SHRIMP-500", after_skus)
        self.assertNotIn("SKU-SALMON-300", after_skus)

        # 4) 核查 /api/ledger 折损台账归因
        st_led, ledger_data = execute_route(
            self.runtime,
            "GET",
            "/api/ledger",
            query_params={"request_id": ["e2e-after"]},
        )
        self.assertEqual(st_led, 200)
        reasons = {r["reason_code"] for r in ledger_data["records"]}
        self.assertIn("BATCH_EMBARGO_LOCK", reasons)
        self.assertIn("DEPOT_SLOT_FULL", reasons)
        self.assertEqual(ledger_data["integrity"]["live_embargo_checksum"], new_ck)
        self.assertTrue(ledger_data["integrity"]["checksum_aligned"])

    def test_cli_demo_exits_zero_and_emits_valid_json(self) -> None:
        """验证 CLI demo 子命令退出码为 0 并输出合法 JSON，展示禁售前后差异。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--config", str(self.config_path), "--sample-dir", str(self.sample_dir), "demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        before_ids = {i["sku_id"] for i in payload["before_update"]["fulfillable_items"]}
        after_ids = {i["sku_id"] for i in payload["after_embargo_and_capacity_update"]["fulfillable_items"]}
        self.assertIn("SKU-SHRIMP-500", before_ids)
        self.assertNotIn("SKU-SHRIMP-500", after_ids)

    def test_cli_degraded_exits_zero_with_zero_fulfillable_protection(self) -> None:
        """验证 CLI degraded 子命令在 ±420 极值、过期边界与满载仓压力下零崩溃且安全降级。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--config", str(self.config_path), "--sample-dir", str(self.sample_dir), "degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        metrics = payload["response"]["metrics"]
        self.assertTrue(metrics["zero_fulfillable"])
        self.assertEqual(metrics["fulfillable_count"], 0)
        self.assertEqual(metrics["ndcg_at_k"], 0.0)
        drops = payload["response"]["funnel_attribution"]["drops_by_reason"]
        self.assertIn("EXPIRED_BOUNDARY", drops)
        self.assertIn("PRE_MFG_NOT_RELEASED", drops)

    def test_cli_embargo_and_depot_load_subcommands_roundtrip(self) -> None:
        """验证 CLI embargo 与 depot-load 子命令对同一 SQLite WAL 库的持久化读写。"""
        cli_db = Path(self._tmp.name) / "cli_roundtrip.sqlite3"
        buf_pub = io.StringIO()
        with redirect_stdout(buf_pub):
            c1 = cli_main([
                "--db-path", str(cli_db),
                "--config", str(self.config_path),
                "embargo",
                "--lot-id", "LOT-CLI-1",
                "--sku-id", "SKU-CLI-1",
                "--issued-at", "1733290000",
            ])
        self.assertEqual(c1, 0)

        buf_list = io.StringIO()
        with redirect_stdout(buf_list):
            c2 = cli_main(["--db-path", str(cli_db), "--config", str(self.config_path), "embargo", "--list"])
        self.assertEqual(c2, 0)
        listed = json.loads(buf_list.getvalue())
        self.assertEqual(listed["active_count"], 1)

        buf_dep = io.StringIO()
        with redirect_stdout(buf_dep):
            c3 = cli_main([
                "--db-path", str(cli_db),
                "--config", str(self.config_path),
                "depot-load",
                "--depot-id", "depot-cli-1",
                "--temp-zone", "frozen",
                "--max-slots", "8",
                "--used-slots", "3",
                "--coldpack-cap", "14.0",
                "--coldpack-used", "4.0",
            ])
        self.assertEqual(c3, 0)
        dep_out = json.loads(buf_dep.getvalue())
        self.assertEqual(dep_out["slot"]["state_version"], 1)


if __name__ == "__main__":
    unittest.main()
