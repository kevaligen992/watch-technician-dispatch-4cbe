"""Data-driven checks against sample_data/dispatch_adjudication_scenarios.json."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from watch_calib_ab.pipeline import WatchCalibPipeline

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_FILE = PROJECT_ROOT / "sample_data" / "dispatch_adjudication_scenarios.json"


class TestDispatchAdjudicationScenarios(unittest.TestCase):
    """Every authored scenario must produce the encoded layer dispositions."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.pipe = WatchCalibPipeline(db_path=cls.tmp / "scenarios.sqlite3")
        doc = json.loads(SCENARIO_FILE.read_text(encoding="utf-8"))
        cls.scenarios = doc["scenarios"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_scenario_fixture_covers_six_cases(self) -> None:
        ids = [s["scenario_id"] for s in self.scenarios]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 6)

    def test_each_scenario_matches_expected_verdict(self) -> None:
        for scenario in self.scenarios:
            with self.subTest(scenario=scenario["scenario_id"]):
                result = self.pipe.assign_dispatch(dict(scenario["request"]))
                expect = scenario["expect"]

                self.assertEqual(result["status"], expect["status"])
                self.assertEqual(result["adjudication_status"], expect["adjudication_status"])
                rows = {row["layer_id"]: row for row in result["adjudication"]["layers"]}

                if "combo_layer_count" in expect:
                    self.assertEqual(len(result["recommended_combo"]), expect["combo_layer_count"])

                for layer_id, disposition in expect["dispositions"].items():
                    self.assertIn(layer_id, rows, f"missing layer {layer_id}")
                    self.assertEqual(
                        rows[layer_id]["disposition"],
                        disposition,
                        f"{scenario['scenario_id']}::{layer_id}: "
                        f"{rows[layer_id]['disposition']} reasons={rows[layer_id]['reasons']}",
                    )

                for layer_id, exp_id in expect.get("adopted_exps", {}).items():
                    self.assertEqual(rows[layer_id]["adopted_exp_id"], exp_id)

                plan = result["cascade_plan"]
                if "direct_rollback_layer_ids" in expect:
                    self.assertEqual(
                        plan["direct_rollback_layer_ids"], expect["direct_rollback_layer_ids"]
                    )
                if "cascade_rollback_layer_ids" in expect:
                    self.assertEqual(
                        plan["cascade_rollback_layer_ids"], expect["cascade_rollback_layer_ids"]
                    )
                if "kept_layer_ids" in expect:
                    self.assertEqual(plan["kept_layer_ids"], expect["kept_layer_ids"])

                for layer_id, reason in expect.get("reasons_include", {}).items():
                    self.assertIn(reason, rows[layer_id]["reasons"])

                # Every scenario leaves the hash chain intact and one voucher per request.
                self.assertTrue(self.pipe.ledger.verify_integrity().valid)
                entries = [
                    e for e in self.pipe.ledger.list_entries(limit=500)
                    if e.request_id == scenario["request"]["request_id"]
                ]
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0].event_kind, "DISPATCH_ADJUDICATION")


if __name__ == "__main__":
    unittest.main()
