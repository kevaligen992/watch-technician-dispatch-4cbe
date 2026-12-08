"""Standard-library ThreadingHTTPServer JSON API for watch_calib_ab."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from watch_calib_ab.exp_wal_store import StaleVersionError
from watch_calib_ab.pipeline import WatchCalibPipeline

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, config_hash, and degraded mode check"},
    {"method": "GET", "path": "/routes", "summary": "List all HTTP JSON endpoints"},
    {"method": "GET", "path": "/api/v1/registry/experiments", "summary": "List persisted experiments and WAL version"},
    {"method": "GET", "path": "/api/v1/ledger/entries", "summary": "Fetch hash-chained ledger entries and chain check"},
    {"method": "GET", "path": "/api/v1/dispatch/adjudication", "summary": "Fetch the original dispatch verdict sheet by request_id (idempotent retry)"},
    {"method": "POST", "path": "/api/v1/dispatch/adjudication", "summary": "Adjudicate a dispatch at the verdict path (idempotent by request_id)"},
    {"method": "POST", "path": "/api/v1/dispatch/adjudicate", "summary": "Adjudicate a dispatch (alias of /api/v1/route/assign, idempotent by request_id)"},
    {"method": "POST", "path": "/api/v1/route/assign", "summary": "Route watch dispatch, adopt a guarded recommendation combo, and record the adjudication sheet"},
    {"method": "POST", "path": "/api/v1/matrix/arbitrate", "summary": "Arbitrate orthogonal vs mutex experiment layers"},
    {"method": "POST", "path": "/api/v1/monitor/srm", "summary": "Run SRM chi-square and Welford cohort summary"},
    {"method": "POST", "path": "/api/v1/breaker/evaluate", "summary": "Evaluate 30-day rework breaker and OOD guard"},
    {"method": "POST", "path": "/api/v1/registry/transition", "summary": "Optimistic WAL transition (ROLLOUT/TRIP/ROLLBACK)"},
    {"method": "POST", "path": "/api/v1/eval/uplift", "summary": "Evaluate treatment vs control uplift cohorts"},
    {"method": "POST", "path": "/api/v1/oos/probe", "summary": "Run OOD sensitivity and SRM calibration probe"},
    {"method": "POST", "path": "/api/v1/ledger/export", "summary": "Atomically export hash-chained ledger JSON"},
]


class WatchCalibHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared WatchCalibPipeline instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: WatchCalibPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, WatchCalibRequestHandler)


class WatchCalibRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler with strict validation and HTTP 400/409 error mapping."""

    server_version = "WatchCalibAB/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("Missing Content-Length header")
        length = int(raw_len)
        if length <= 0 or length > 2_000_000:
            raise ValueError(f"Invalid request body length: {length}")
        raw_bytes = self.rfile.read(length)
        decoded = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("JSON request payload must be an object")
        return decoded

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        pipe: WatchCalibPipeline = self.server.pipeline  # type: ignore[attr-defined]
        if parsed.path == "/healthz":
            st = pipe.registry.current_status()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "watch_calib_ab",
                    "version": st.version,
                    "config_hash": st.config_hash,
                    "degraded_mode": st.degraded_mode,
                },
            )
            return

        if parsed.path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
            return

        if parsed.path == "/api/v1/registry/experiments":
            self._send_json(
                HTTPStatus.OK,
                {
                    "inventory": asdict(pipe.registry.summarize_inventory()),
                    "experiments": pipe.registry.list_experiments(),
                    "cache_alignment": asdict(pipe.registry.verify_cache_alignment()),
                },
            )
            return

        if parsed.path == "/api/v1/ledger/entries":
            entries = [asdict(e) for e in pipe.ledger.list_entries(limit=500)]
            verification = asdict(pipe.ledger.verify_integrity(limit=500))
            self._send_json(
                HTTPStatus.OK,
                {"entries": entries, "verification": verification},
            )
            return

        if parsed.path == "/api/v1/dispatch/adjudication":
            query = parse_qs(parsed.query)
            request_id = str(query.get("request_id", [""])[0]).strip()
            if not request_id:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "BAD_REQUEST", "detail": "'request_id' query parameter is required"},
                )
                return
            doc = pipe.get_adjudication(request_id)
            if doc is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "ADJUDICATION_NOT_FOUND", "request_id": request_id},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "found": True,
                    "request_id": request_id,
                    "adjudication": doc.get("adjudication"),
                    "response": doc.get("response"),
                    "ledger_entry_id": doc.get("ledger_entry_id"),
                    "config_version": doc.get("config_version"),
                    "config_hash": doc.get("config_hash"),
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": parsed.path})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        pipe: WatchCalibPipeline = self.server.pipeline  # type: ignore[attr-defined]
        try:
            body = self._read_json_body()
            if parsed.path == "/api/v1/route/assign":
                result = pipe.assign_dispatch(body)
                self._send_json(HTTPStatus.OK, result)
                return

            if parsed.path == "/api/v1/dispatch/adjudicate":
                # Adjudication-vocabulary alias of the dispatch entry: running
                # the same request id again is idempotent and replays the sheet.
                result = pipe.assign_dispatch(body)
                self._send_json(HTTPStatus.OK, result)
                return

            if parsed.path == "/api/v1/dispatch/adjudication":
                # POST to the verdict path runs the same idempotent entry;
                # GET with ?request_id= fetches the already-recorded sheet.
                result = pipe.assign_dispatch(body)
                self._send_json(HTTPStatus.OK, result)
                return

            if parsed.path == "/api/v1/matrix/arbitrate":
                candidates = body.get("candidates")
                if not isinstance(candidates, list) or not candidates:
                    raise ValueError("'candidates' must be a non-empty list")
                cfg_hash = body.get("config_hash") or pipe.registry.current_status().config_hash
                mat = pipe.matrix.arbitrate(candidates, config_hash=str(cfg_hash))
                self._send_json(HTTPStatus.OK, asdict(mat))
                return

            if parsed.path == "/api/v1/monitor/srm":
                srm_batches = body.get("srm_batches", [])
                welford_cohorts = body.get("welford_cohorts", [])
                if not isinstance(srm_batches, list) or not isinstance(welford_cohorts, list):
                    raise ValueError("'srm_batches' and 'welford_cohorts' must be lists")
                if not srm_batches and not welford_cohorts:
                    raise ValueError("At least one of srm_batches or welford_cohorts is required")
                report = pipe.srm_monitor.analyze_batch(srm_batches, welford_cohorts)
                self._send_json(HTTPStatus.OK, asdict(report))
                return

            if parsed.path == "/api/v1/breaker/evaluate":
                exp_id = str(body.get("exp_id", "")).strip()
                if not exp_id:
                    raise ValueError("exp_id is required")
                logits = body.get("logits")
                if not isinstance(logits, list) or not logits:
                    raise ValueError("logits must be a non-empty list")
                res = pipe.evaluate_breaker_and_trip(
                    exp_id=exp_id,
                    sample_size=int(body["sample_size"]),
                    rework_count=int(body["rework_count"]),
                    logits=[float(x) for x in logits],
                    baseline_rate=float(body["baseline_rate"]) if "baseline_rate" in body else None,
                    rate_error_sec_day=float(body["rate_error_sec_day"])
                    if "rate_error_sec_day" in body
                    else None,
                    rework_days=float(body["rework_days"]) if "rework_days" in body else None,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if parsed.path == "/api/v1/registry/transition":
                receipt = pipe.registry.transition(
                    exp_id=str(body["exp_id"]),
                    action=str(body["action"]),
                    expected_version=int(body["expected_version"]),
                    reason=str(body.get("reason", "")),
                    treatment_arm=body.get("treatment_arm"),
                    layer_id=body.get("layer_id"),
                )
                self._send_json(HTTPStatus.OK, asdict(receipt))
                return

            if parsed.path == "/api/v1/eval/uplift":
                cohorts = body.get("cohorts")
                if not isinstance(cohorts, list):
                    raise ValueError("'cohorts' must be a list")
                summary = pipe.uplift_eval.evaluate_suite(cohorts)
                self._send_json(HTTPStatus.OK, asdict(summary))
                return

            if parsed.path == "/api/v1/oos/probe":
                requests = body.get("requests")
                observed = body.get("observed_arm_counts")
                expected = body.get("expected_arm_ratios")
                if not isinstance(requests, list) or not isinstance(observed, dict) or not isinstance(expected, dict):
                    raise ValueError("'requests', 'observed_arm_counts', and 'expected_arm_ratios' are required")
                probe_res = pipe.oos_probe.run_probe(
                    requests=requests,
                    observed_arm_counts={str(k): int(v) for k, v in observed.items()},
                    expected_arm_ratios={str(k): float(v) for k, v in expected.items()},
                    eval_cohorts=body.get("eval_cohorts", ()),
                    config_hash=pipe.registry.current_status().config_hash,
                )
                self._send_json(HTTPStatus.OK, asdict(probe_res))
                return

            if parsed.path == "/api/v1/ledger/export":
                dest = str(body.get("export_path", "")).strip()
                if not dest:
                    raise ValueError("export_path is required")
                receipt = pipe.ledger.export_atomic_json(dest)
                self._send_json(HTTPStatus.OK, asdict(receipt))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": parsed.path})
        except StaleVersionError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "STALE_VERSION",
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                    "message": str(exc),
                },
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "BAD_REQUEST", "detail": str(exc)},
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run WatchCalibAB HTTP API server.")
    parser.add_argument("--host", default=os.environ.get("WATCH_CALIB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WATCH_CALIB_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("WATCH_CALIB_DB_PATH"))
    args = parser.parse_args()

    pipeline = WatchCalibPipeline(db_path=args.db_path)
    server = WatchCalibHttpServer((args.host, args.port), pipeline)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
