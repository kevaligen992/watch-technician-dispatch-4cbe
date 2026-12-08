"""End-to-end integration tests for CLI, HTTP server, and pipeline."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from watch_calib_ab.cli import dispatch_cli
from watch_calib_ab.pipeline import WatchCalibPipeline
from watch_calib_ab.server import WatchCalibHttpServer


class TestEndToEnd(unittest.TestCase):
    """Integration tests covering CLI subcommands, HTTP JSON API, and degraded fallback."""

    def test_cli_demo_and_degraded_subcommands_return_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            demo_out = dispatch_cli(
                [
                    "--db-path",
                    str(tmp_dir / "demo.sqlite3"),
                    "demo",
                    "--export-path",
                    str(tmp_dir / "demo_export.json"),
                ]
            )
            self.assertEqual(demo_out["status"], "DEMO_OK")
            self.assertTrue(demo_out["ledger_export"]["chain_valid"])
            self.assertTrue(demo_out["cache_alignment"]["all_aligned"])

            deg_out = dispatch_cli(
                [
                    "--db-path",
                    str(tmp_dir / "deg.sqlite3"),
                    "degraded",
                    "--export-path",
                    str(tmp_dir / "deg_export.json"),
                ]
            )
            self.assertEqual(deg_out["status"], "DEGRADED_HANDLED")
            self.assertGreaterEqual(deg_out["inventory"]["tripped_count"], 1)

    def test_cli_assign_breaker_and_eval_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli_ops.sqlite3")
            asg = dispatch_cli(
                [
                    "--db-path",
                    db,
                    "assign",
                    "--request-id",
                    "REQ-CLI-1",
                    "--dispatcher",
                    "DISP-SH-01",
                    "--caliber",
                    "Ｃａｌ．３２３５",
                    "--complication",
                    "three_hand_date",
                ]
            )
            self.assertIn(asg["status"], {"ASSIGNED", "OOD_FALLBACK", "BREAKER_FALLBACK"})

            brk = dispatch_cli(
                [
                    "--db-path",
                    db,
                    "breaker",
                    "--exp-id",
                    "exp_caliber_skill_rank_v3",
                    "--sample-size",
                    "100",
                    "--rework-rate",
                    "0.14",
                ]
            )
            self.assertTrue(brk["decision"]["tripped"])
            self.assertEqual(brk["decision"]["fallback_arm"], "control_baseline")

            ev = dispatch_cli(["--db-path", db, "eval"])
            self.assertIn("cohorts", ev)
            self.assertEqual(ev["overall_uplift"]["empty_cohort_count"], 1)

    def test_http_server_healthz_routes_and_assign_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = WatchCalibPipeline(db_path=Path(tmp) / "http.sqlite3")
            server = WatchCalibHttpServer(("127.0.0.1", 0), pipe)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/v1/route/assign", paths)
                self.assertIn("/api/v1/breaker/evaluate", paths)

            req_body = json.dumps(
                {
                    "request_id": "REQ-HTTP-1",
                    "dispatcher_id": "DISP-HTTP-01",
                    "caliber_raw": "ETA-2824-2",
                    "complication": "three_hand_date",
                    "timestamp": "2026-06-15T10:00:00Z",
                    "risk_logits": [2.4, -0.3, -1.5],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/route/assign",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(body["request"]["caliber_spec"]["caliber_code"], "2824-2")

    def test_http_server_returns_400_on_invalid_inputs_and_409_on_stale_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = WatchCalibPipeline(db_path=Path(tmp) / "http_err.sqlite3")
            server = WatchCalibHttpServer(("127.0.0.1", 0), pipe)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)

            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/route/assign",
                data=json.dumps({"request_id": "X"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/registry/transition",
                data=json.dumps(
                    {
                        "exp_id": "exp_chrono_bench_v2",
                        "action": "PAUSE",
                        "expected_version": 999,
                        "reason": "stale",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(ctx2.exception.code, 409)
            ctx2.exception.close()

    def test_pipeline_breaker_trip_invalidates_caches_and_routes_to_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = WatchCalibPipeline(db_path=Path(tmp) / "trip_e2e.sqlite3")
            old_hash = pipe.registry.current_status().config_hash
            pipe.assign_dispatch(
                {
                    "request_id": "REQ-PRE-TRIP",
                    "dispatcher_id": "DISP-01",
                    "caliber_raw": "Valjoux 7750",
                    "complication": "chronograph",
                    "timestamp": "2026-06-15T10:00:00Z",
                    "risk_logits": [2.4, -0.3, -1.5],
                }
            )
            trip_res = pipe.evaluate_breaker_and_trip(
                exp_id="exp_chrono_bench_v2",
                sample_size=120,
                rework_count=20,
                logits=[2.4, -0.3, -1.5],
            )
            self.assertTrue(trip_res["decision"]["tripped"])
            self.assertNotEqual(trip_res["config_hash"], old_hash)
            self.assertTrue(trip_res["cache_alignment"]["all_aligned"])

            post_asg = pipe.assign_dispatch(
                {
                    "request_id": "REQ-POST-TRIP",
                    "dispatcher_id": "DISP-01",
                    "caliber_raw": "Valjoux 7750",
                    "complication": "chronograph",
                    "timestamp": "2026-06-15T10:00:00Z",
                    "risk_logits": [2.4, -0.3, -1.5],
                }
            )
            self.assertNotIn("exp_chrono_bench_v2", [s["exp_id"] for s in post_asg["matrix"]["selected_experiments"]])

    def test_pipeline_degraded_with_blocker_file_db_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("file_blocks_subdir", encoding="utf-8")
            pipe = WatchCalibPipeline(db_path=blocker / "nested.sqlite3")
            self.addCleanup(lambda: Path(pipe.store.active_path).unlink(missing_ok=True))
            self.assertTrue(pipe.store.degraded_mode)
            res = pipe.run_degraded(export_path=Path(tmp) / "degraded_ledger.json")
            self.assertEqual(res["status"], "DEGRADED_HANDLED")
            self.assertTrue(res["store"]["degraded_mode"])


if __name__ == "__main__":
    unittest.main()
