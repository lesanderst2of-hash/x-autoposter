"""Bounded hourly worker; durable data lives in PostgreSQL and private reports."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

STATE = Path(os.environ.get("X_AUTOPOSTER_STATE", "/var/lib/xautoposter"))
CODE = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def preserve_run_report(reports):
    """Keep the last substantive outcome when a duplicate invocation is skipped."""
    attempt = reports / "run-attempt.json"
    if not attempt.exists():
        return True  # A failed subprocess may not have produced a report.
    try:
        result = json.loads(attempt.read_text())
    except (ValueError, OSError):
        return False
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        return False
    if result.get("status") in {"duplicate_task_skipped", "concurrent_run_skipped",
                                "runtime_gate_disabled"}:
        return True
    temp = reports / "run.json.tmp"
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    temp.replace(reports / "run.json")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["preflight", "hourly", "health"], default="hourly")
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir(STATE)
    reports = STATE / "reports"
    reports.mkdir(exist_ok=True)
    os.environ["PYTHONPATH"] = str(CODE)
    config = str(STATE / "config/settings.json")
    with open(STATE / "hourly.lock", "a") as lock:
        return run_cycle(args, reports, config, lock)


def run_cycle(args, reports, config, lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"status": "concurrent_run_skipped"}))
        return 0
    stages = []

    def stage(name, command, seconds):
        started = time.monotonic()
        with open(reports / (name + ".log"), "w") as log:
            proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            try:
                code = proc.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                code = 124
        item = {"stage": name, "exit_code": code, "seconds": round(time.monotonic()-started, 2)}
        stages.append(item)
        print(json.dumps(item), flush=True)
        return code

    def credentials_ready(name, required):
        missing = [key for key in required if not os.environ.get(key)]
        if not missing:
            return True
        item = {"stage": name, "exit_code": 2, "seconds": 0,
                "reason": "credentials_missing", "missing": missing}
        stages.append(item)
        print(json.dumps(item), flush=True)
        return False

    if not os.environ.get("DATABASE_URL"):
        print(json.dumps({"status": "credentials_missing", "missing": ["DATABASE_URL"]}))
        return 2
    try:
        db = urlsplit(os.environ["DATABASE_URL"])
        if db.scheme not in ("postgres", "postgresql") or db.port == 6543:
            raise ValueError()
    except ValueError:
        print(json.dumps({"status": "postgres_session_connection_required"}))
        return 2
    cli = [PYTHON, "-m", "xautoposter", "--config", config]
    if args.mode == "preflight":
        return stage("preflight", cli + ["preflight"], 180)
    if args.mode == "hourly":
        if os.environ.get("AUTOPOST_ENABLED") != "true":
            print(json.dumps({"status": "runtime_gate_disabled"}))
            return 2
        if (os.environ.get("X_AGENT_REACH_ENABLED") == "true"
                and credentials_ready("x-collect", ["TWITTER_AUTH_TOKEN", "TWITTER_CT0"])):
            stage("x-collect", cli + ["track-x-agent-reach", "--live-read", "--collection-only-profile"], 300)
        manual_only = os.environ.get('CONTENT_CHAT_MANUAL_ONLY') == 'true'
        required = ["BUFFER_API_KEY", "BUFFER_ORGANIZATION_ID", "BUFFER_CHANNEL_ID"]
        if not manual_only:
            required.insert(0, 'OPENAI_API_KEY')
        if credentials_ready("publish", required):
            attempt = reports / "run-attempt.json"
            attempt.unlink(missing_ok=True)
            stage("publish", cli + ["run", "--report", str(attempt)] + (['--manual-only'] if manual_only else []), 1500)
            try:
                report_ok = preserve_run_report(reports)
            except OSError:
                report_ok = False
            if not report_ok:
                stages.append({"stage": "report", "exit_code": 1, "seconds": 0})
    stage("health", [PYTHON, "-m", "xautoposter.health_monitor", "--auto-buffer-probe",
                     "--report", str(reports / "health.json")], 180)
    result = {"finished_at_utc": datetime.now(timezone.utc).isoformat(), "stages": stages,
              "status": "ok" if all(s["exit_code"] == 0 for s in stages) else "attention_required"}
    destination = reports / ("cycle.json" if args.mode == "hourly" else "health-cycle.json")
    temp = destination.with_suffix(".json.tmp")
    temp.write_text(json.dumps(result, indent=2) + "\n")
    temp.replace(destination)
    print(json.dumps(result), flush=True)
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
