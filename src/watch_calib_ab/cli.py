"""Structured JSON CLI for mechanical watch A/B routing and rework breaker."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Sequence

from watch_calib_ab.pipeline import WatchCalibPipeline, find_project_root


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watch_calib_ab.cli",
        description="Mechanical watch technician recommendation orthogonal A/B router and rework breaker CLI.",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional SQLite WAL database path (falls back automatically if blocked).",
    )
    common_sub = argparse.ArgumentParser(add_help=False)
    common_sub.add_argument(
        "--db-path",
        default=argparse.SUPPRESS,
        help="Optional SQLite WAL database path (falls back automatically if blocked).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", parents=[common_sub], help="Run full normal sample workflow and export ledger JSON.")
    p_demo.add_argument("--export-path", default=None)

    p_deg = sub.add_parser(
        "degraded", parents=[common_sub], help="Run dirty-input, OOD, SRM alert, and rework breaker trip demo."
    )
    p_deg.add_argument("--export-path", default=None)
    p_deg.add_argument(
        "--simulate-blocked-db",
        action="store_true",
        help="Simulate a regular blocker file obstructing the requested SQLite parent path.",
    )

    p_assign = sub.add_parser("assign", parents=[common_sub], help="Assign a single watch technician dispatch request.")
    p_assign.add_argument("--request-id", required=True)
    p_assign.add_argument("--dispatcher", required=True)
    p_assign.add_argument("--caliber", required=True)
    p_assign.add_argument("--complication", default="three_hand_date")
    p_assign.add_argument("--timestamp", default="2026-06-15T14:30:00+08:00")
    p_assign.add_argument("--target-cosc", type=float, default=3.0)
    p_assign.add_argument("--rate-error", type=float, default=1.8)
    p_assign.add_argument("--rework-days", type=float, default=13.5)
    p_assign.add_argument("--logits", default="2.2,0.1,-1.1")
    p_assign.add_argument(
        "--layer-signals",
        default=None,
        help="Optional JSON object mapping layer_id/exp_id to per-layer risk/telemetry signals.",
    )
    p_assign.add_argument(
        "--cascade-bindings",
        default=None,
        help="Optional JSON list of combination safety cascade bindings.",
    )

    p_adj = sub.add_parser(
        "adjudication",
        parents=[common_sub],
        help="Fetch the original dispatch verdict sheet for a request id (retry returns the same sheet).",
    )
    p_adj.add_argument("--request-id", required=True)

    p_brk = sub.add_parser(
        "breaker", parents=[common_sub], help="Evaluate 30-day rework telemetry and trigger breaker if breached."
    )
    p_brk.add_argument("--exp-id", required=True)
    p_brk.add_argument("--sample-size", type=int, default=100)
    p_brk.add_argument("--rework-rate", type=float, required=True)
    p_brk.add_argument("--baseline-rate", type=float, default=0.032)
    p_brk.add_argument("--rate-error", type=float, default=2.0)
    p_brk.add_argument("--rework-days", type=float, default=14.0)
    p_brk.add_argument("--logits", default="2.1,0.0,-1.2")

    p_eval = sub.add_parser(
        "eval", parents=[common_sub], help="Evaluate control vs treatment uplift cohorts from JSON."
    )
    p_eval.add_argument(
        "--cohort-file",
        default=str(find_project_root() / "sample_data" / "horology_eval_scenarios.json"),
    )
    return parser


def _parse_logits(raw: str) -> list[float]:
    parts = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not parts:
        raise ValueError("logits string cannot be empty")
    return [float(tok) for tok in parts]


def dispatch_cli(argv: Sequence[str] | None = None) -> dict[str, Any]:
    parser = build_parser()
    args = parser.parse_args(argv)

    db_path = args.db_path
    if args.command == "degraded" and args.simulate_blocked_db and not db_path:
        blocker = Path(tempfile.gettempdir()) / "watch_calib_cli_blocker_file"
        blocker.write_text("blocker", encoding="utf-8")
        db_path = str(blocker / "nested.sqlite3")

    pipeline = WatchCalibPipeline(db_path=db_path)

    if args.command == "demo":
        return pipeline.run_demo(export_path=args.export_path)

    if args.command == "degraded":
        return pipeline.run_degraded(export_path=args.export_path)

    if args.command == "assign":
        payload = {
            "request_id": args.request_id,
            "dispatcher_id": args.dispatcher,
            "caliber_raw": args.caliber,
            "complication": args.complication,
            "target_cosc_sec_day": args.target_cosc,
            "timestamp": args.timestamp,
            "rate_error_sec_day": args.rate_error,
            "rework_days": args.rework_days,
            "risk_logits": _parse_logits(args.logits),
        }
        if getattr(args, "layer_signals", None):
            payload["layer_risks"] = json.loads(args.layer_signals)
        if getattr(args, "cascade_bindings", None):
            payload["cascade_bindings"] = json.loads(args.cascade_bindings)
        return pipeline.assign_dispatch(payload)

    if args.command == "adjudication":
        doc = pipeline.get_adjudication(args.request_id)
        if doc is None:
            raise KeyError(f"No adjudication sheet found for request_id={args.request_id}")
        return {
            "status": "ADJUDICATION_FOUND",
            "request_id": args.request_id,
            "adjudication": doc.get("adjudication"),
            "response": doc.get("response"),
            "ledger_entry_id": doc.get("ledger_entry_id"),
            "config_version": doc.get("config_version"),
            "config_hash": doc.get("config_hash"),
        }

    if args.command == "breaker":
        rework_count = round(float(args.rework_rate) * int(args.sample_size))
        return pipeline.evaluate_breaker_and_trip(
            exp_id=args.exp_id,
            sample_size=int(args.sample_size),
            rework_count=rework_count,
            logits=_parse_logits(args.logits),
            baseline_rate=float(args.baseline_rate),
            rate_error_sec_day=float(args.rate_error),
            rework_days=float(args.rework_days),
        )

    if args.command == "eval":
        doc = json.loads(Path(args.cohort_file).read_text(encoding="utf-8"))
        cohorts = doc.get("cohorts", doc if isinstance(doc, list) else [])
        summary = pipeline.uplift_eval.evaluate_suite(cohorts)
        return {
            "status": summary.status_code,
            "cohorts": [asdict(c) for c in summary.cohort_results],
            "overall_uplift": {
                "valid_cohort_count": summary.valid_cohort_count,
                "empty_cohort_count": summary.empty_cohort_count,
                "all_negative_count": summary.all_negative_count,
                "overall_rate_error_delta": summary.overall_rate_error_delta,
                "overall_rework_uplift": summary.overall_rework_uplift,
                "guardrail_breach_cohorts": list(summary.guardrail_breach_cohorts),
            },
            "config_hash": pipeline.registry.current_status().config_hash,
        }

    raise ValueError(f"Unsupported command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        result = dispatch_cli(argv)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except Exception as exc:
        err = {"status": "ERROR", "error": type(exc).__name__, "message": str(exc)}
        print(json.dumps(err, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
