"""Loopback-only console with offline exercises and display-only real AI previews.

Preview jobs use the existing local test ledger; no publisher or production DB routes.
"""

import copy
import errno
import hashlib
import json
import secrets
import socket
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .config import validate
from .database import Database
from .demo import FixtureAI, FixtureBuffer, FixtureCollector
from .pipeline import Pipeline
from .news_preview import latest_preview, public_preview, run_preview, save_report, tracked_preview_sources
from .planning import PROFILES, SCENARIOS, estimate, profile_config, simulate
from .security import atomic_write, local_file_lock
from .scheduling import daily_quiet_window, daily_slots
from .x_trends import public_report, validate_tracker
from .util import now_utc, parse_date

EDITABLE = {
    "editorial": {"topics", "audience", "language", "persona", "min_quality_score", "blocked_terms"},
    "schedule": {"daily_target", "timezone", "slots", "mode"},
    "collection": {"max_candidates", "max_source_chars"},
    "ai": {"monthly_budget_usd", "daily_budget_usd", "budget_limits_enabled", "reasoning_effort"},
    "x_tracking": {"keywords", "watch_accounts"},
}


class Conflict(Exception):
    pass


class Console:
    def __init__(self, config):
        self.path = Path(config).absolute()
        self.root = self.path.parent.parent if self.path.parent.name == "config" else self.path.parent
        self.lock = threading.RLock()
        self.jobs = OrderedDict()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="content-console")
        self.active = None
        self.x_results = {}
        self.config()

    def config(self):
        data = self.path.read_bytes()
        cfg = json.loads(data)
        validate(cfg)
        return cfg, hashlib.sha256(data).hexdigest()

    def overview(self):
        cfg, revision = self.config()
        cfg.setdefault("x_tracking", validate_tracker(None))
        local_day = now_utc().astimezone(ZoneInfo(cfg["schedule"]["timezone"])).date()
        schedule_preview = {
            "mode": cfg["schedule"].get("mode", "fixed"),
            "timezone": cfg["schedule"]["timezone"],
            "days": [
                {
                    "date": str(day),
                    "slots": daily_slots(day, cfg),
                    "quiet_window": daily_quiet_window(day, cfg),
                }
                for day in (local_day, local_day + timedelta(days=1))
            ],
        }
        reference = cfg.get("cost_reference")
        measured = None
        if reference and reference["model"] == cfg["ai"]["model"] and reference["qualified_posts"] <= cfg["schedule"]["max_per_run"]:
            batch_cost = reference["batch_cost_usd"]
            batches = -(-cfg["schedule"]["daily_target"] // reference["qualified_posts"])
            measured = {
                "monthly_usd": round(batch_cost * batches * 30, 6),
                "monthly_with_margin_usd": round(batch_cost * batches * 30 * 1.25, 6),
                "active_batches_per_day": batches,
                "note": "此前模拟批次；新定位尚未实测，假设每批全部合格、满额生成并跳过多余 AI 调用。",
            }
            if batches > 24 / cfg["schedule"]["interval_hours"]:
                measured["note"] += " 所需批次数超过当前调度容量，目标不可达。"
        return {
            "mode": "local_preview",
            "account_connections": 0,
            "accounts_checked": False,
            "credentials_loaded": False,
            "real_posts": 0,
            "live_status": "not_connected_or_queried",
            "version": "1.6.3",
            "config": cfg,
            "schedule_preview": schedule_preview,
            "revision": revision,
            "plan": estimate(cfg),
            "measured_reference": measured,
        }

    def save(self, revision, changes):
        with self.lock, local_file_lock(str(self.path) + ".console.lock") as acquired:
            if not acquired:
                raise Conflict("Another console is saving configuration")
            cfg, current = self.config()
            if revision != current:
                raise Conflict("Configuration changed; reload before saving")
            if not isinstance(changes, dict) or not set(changes) <= set(EDITABLE):
                raise ValueError("Unsupported settings section")
            for section, fields in changes.items():
                if not isinstance(fields, dict) or not set(fields) <= EDITABLE[section]:
                    raise ValueError("Unsupported setting")
                if section == "x_tracking":
                    cfg.setdefault("x_tracking", validate_tracker(None))
                    fields = copy.deepcopy(fields)
                    if "watch_accounts" in fields and isinstance(fields["watch_accounts"], list):
                        fields["watch_accounts"] = [
                            value.removeprefix("@") if isinstance(value, str) else value
                            for value in fields["watch_accounts"]
                        ]
                cfg[section].update(fields)
            if cfg["schedule"].get("mode") == "random_daily" and not cfg["schedule"].get("random_seed"):
                cfg["schedule"]["random_seed"] = secrets.token_hex(32)
            validate(cfg)
            atomic_write(self.path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
            return self.overview()

    def submit(self, action, options):
        with self.lock:
            if self.active:
                raise Conflict("A console job is already running")
            if action not in ("demo", "simulate", "preview", "x_collect"):
                raise ValueError("Unsupported console action")
            allowed = set() if action == "x_collect" else {"limit"} if action == "preview" else {"profile", "scenario", "days"}
            if not isinstance(options, dict) or not set(options) <= allowed:
                raise ValueError("Unsupported job options")
            limit = options.get("limit", 5)
            if action == "preview" and (type(limit) is not int or not 1 <= limit <= 5):
                raise ValueError("Preview batch size must be 1..5")
            profile, scenario, days = (
                options.get("profile", "current"),
                options.get("scenario", "normal"),
                options.get("days", 7),
            )
            if profile not in ("current", *PROFILES) or scenario not in SCENARIOS:
                raise ValueError("Unsupported simulation choice")
            if type(days) is not int or not 1 <= days <= 7:
                raise ValueError("Console simulation days must be 1..7")
            cfg = profile_config(self.config()[0], profile)
            job_id = secrets.token_hex(12)
            self.jobs[job_id] = {
                "id": job_id,
                "action": action,
                "state": "queued",
                "created": time.time(),
                "progress": 0,
                "progress_message": "等待只读采集原帖…" if action == "x_collect" else "等待生成真实备选…" if action == "preview" else "等待离线演练…",
                "result": None,
            }
            while len(self.jobs) > 20:
                old_id, _ = self.jobs.popitem(last=False)
                self.x_results.pop(old_id, None)
            self.active = job_id
            self.executor.submit(self._work, job_id, cfg, scenario, days, limit)
            return self.job(job_id)

    def _work(self, job_id, cfg, scenario, days, limit=5):
        with self.lock:
            self.jobs[job_id].update(state="running", progress=20)
        try:
            action = self.jobs[job_id]["action"]
            if action == "x_collect":
                from .x_cli_tracking import public_cli_report
                from .x_reader_preview import collect_preview, preview_config
                evidence = collect_preview(cfg, self.root, now_utc())
                result = public_cli_report(evidence[0], preview_config(cfg), now_utc(), latest_attempt=evidence[1])
                with self.lock:
                    self.x_results[job_id] = evidence
            elif action == "preview":
                def progress(message):
                    with self.lock:
                        self.jobs[job_id].update(progress_message=message)

                curated = self.curated_sources(cfg)
                tracking_report = None
                if cfg.get("x_tracking", {}).get("enabled"):
                    try:
                        tracking_report = self._trend_report()
                    except (ValueError, OSError, TypeError, KeyError):
                        pass
                if tracking_report is None:
                    from .x_reader_preview import preview_evidence
                    try:
                        tracking_report, latest_attempt = preview_evidence(cfg, self.root, now_utc())
                        if (tracking_report and latest_attempt and latest_attempt["status"] != "sampled"
                                and latest_attempt["checked_at"] >= tracking_report["checked_at"]):
                            tracking_report = None
                    except (ValueError, OSError, TypeError, KeyError):
                        pass
                generated = run_preview(cfg, self.root, paid=True, max_posts=limit,
                                        curated_sources=curated, tracking_report=tracking_report, progress=progress)
                save_report(self.root, generated)
                result = public_preview(generated)
                if result is None:
                    raise ValueError("Preview result not suitable for public display")
            elif action == "simulate":
                result = simulate(cfg, days, scenario)
            else:
                with TemporaryDirectory(prefix="offline-console-") as temp:
                    cfg = copy.deepcopy(cfg)
                    cfg["sources"] = []  # Demo uses synthetic sources, never enabled live feeds.
                    db = Database("sqlite:///" + str(Path(temp) / "preview.db"), initialize=True)
                    try:
                        now = now_utc()
                        db.set_paused(False, "offline console fixture", now)
                        result = Pipeline(
                            cfg, db, FixtureCollector(), FixtureAI(cfg["editorial"]["language"]), FixtureBuffer(), None
                        ).run(now, dry_run=True)
                        result.update(network_calls=0, billable_calls=0, real_posts=0)
                    finally:
                        db.close()
            with self.lock:
                self.jobs[job_id].update(state="completed", progress=100, result=result)
        except Exception:
            # Never return exception bodies, filenames, environment, or credentials.
            with self.lock:
                self.jobs[job_id].update(
                    state="failed", progress=100,
                    error="任务未完成，请检查本地配置和备选生成记录。"
                )
        finally:
            with self.lock:
                self.active = None

    def job(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise KeyError("Unknown job")
            result = copy.deepcopy(self.jobs[job_id])
            if job_id in self.x_results and result["state"] == "completed":
                from .x_cli_tracking import public_cli_report
                from .x_reader_preview import preview_config
                report, attempt = self.x_results[job_id]
                result["result"] = public_cli_report(report, preview_config(self.config()[0]),
                                                      now_utc(), latest_attempt=attempt)
            return result

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)

    def history(self):
        with self.lock:
            return [
                {
                    **{k: v for k, v in job.items() if k != "result"},
                    "has_result": job["result"] is not None,
                }
                for job in reversed(list(self.jobs.values()))
            ]

    def candidates(self):
        return latest_preview(self.root)

    def _trend_report(self):
        directory = self.root / "reports"
        path = directory / "x-trends.json"
        if not path.exists():
            return None
        if directory.is_symlink() or path.is_symlink() or path.stat().st_size > 6_000_000:
            raise ValueError("Invalid public tracking report")
        return json.loads(path.read_text(encoding="utf-8"))

    def trends(self):
        cfg, _ = self.config()
        try:
            directory = self.root / "reports"
            if (cfg.get("x_tracking", {}).get("backend") == "agent_reach"
                    or any((directory / name).exists() for name in ("x-cli-preview.json", "x-cli-last-attempt.json"))):
                from .x_reader_preview import reader_overview
                return reader_overview(cfg, self.root, now_utc())
            report = self._trend_report()
            return public_report(report, cfg, now_utc())
        except (ValueError, OSError, TypeError, KeyError):
            return {"status": "unavailable", "scope": cfg.get("x_tracking", {}).get("scope", "华语公开观察池"),
                    "records": [], "message": "采样报告不可用，请检查本机公开报告。"}

    def tracked_curated_sources(self, cfg, limit=10):
        if not cfg.get("x_tracking", {}).get("enabled") or limit <= 0:
            return []
        try:
            sources, _ = tracked_preview_sources(self._trend_report(), cfg, now_utc(), limit)
        except (ValueError, OSError, TypeError, KeyError):
            return []
        return sources

    def curated_sources(self, cfg=None):
        # Only an operator-prepared local artifact; HTTP clients cannot choose paths
        # or submit source metadata. The preview revalidates every item before AI.
        directory = self.root / "reports"
        path = directory / "console-curated-sources.json"
        if not path.exists():
            return []
        if directory.is_symlink() or path.is_symlink() or path.stat().st_size > 200000:
            raise ValueError("Invalid curated context file")
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or len(entries) > 10:
            raise ValueError("Invalid curated context entries")
        # Expired operator context naturally leaves the candidate pool. Malformed,
        # future or otherwise unsafe entries still reach the strict preview validator.
        cutoff = now_utc() - timedelta(hours=(cfg or self.config()[0])["collection"]["max_age_hours"])
        current = []
        for entry in entries:
            item = entry.get("item") if isinstance(entry, dict) else None
            date = parse_date(item.get("published_at")) if isinstance(item, dict) else None
            if date and date < cutoff:
                continue
            current.append(entry)
        return current


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port, config):
        self.console = Console(config)
        self.token = secrets.token_urlsafe(32)
        self.guard = threading.BoundedSemaphore(12)
        try:
            super().__init__(("127.0.0.1", port), Handler)
        except Exception:
            self.console.close()
            raise
        self.origin = "http://127.0.0.1:" + str(self.server_port)

    def server_bind(self):
        if sys.platform == "win32":
            # On Windows SO_REUSEADDR permits a second process to bind an active
            # console port. Exclusive binding makes occupied-port fallback reliable.
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self.guard.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.guard.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.guard.release()

    def server_close(self):
        super().server_close()
        self.console.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "OfflineConsole"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args):
        pass  # Requests can contain malicious or sensitive URL paths.

    def send(self, status, data, content_type="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def trusted(self, write=False):
        expected = "127.0.0.1:" + str(self.server.server_port)
        if self.headers.get_all("Host") != [expected]:
            return False
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            return False
        if write and (
            origin != self.server.origin
            or not secrets.compare_digest(
                self.headers.get("X-Console-Token", "").encode("utf-8"),
                self.server.token.encode("ascii"),
            )
        ):
            return False
        return True

    def do_GET(self):
        if not self.trusted():
            return self.send(403, {"error": "禁止跨站访问"})
        path = urlsplit(self.path).path
        assets = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
        }
        if path in assets:
            name, kind = assets[path]
            return self.send(200, (Path(__file__).parent / "web" / name).read_bytes(), kind)
        try:
            if path == "/api/overview":
                return self.send(200, {**self.server.console.overview(), "csrf": self.server.token})
            if path == "/api/jobs":
                return self.send(200, {"jobs": self.server.console.history()})
            if path == "/api/candidates":
                return self.send(200, {"result": self.server.console.candidates()})
            if path == "/api/trends":
                return self.send(200, {"result": self.server.console.trends()})
            if path == "/api/doctor":
                from .doctor import diagnose

                return self.send(200, diagnose(self.server.console.path))
            if path.startswith("/api/jobs/"):
                return self.send(200, self.server.console.job(path.rsplit("/", 1)[-1]))
        except (KeyError, ValueError):
            return self.send(400, {"error": "配置或任务不存在，请刷新检查。"})
        return self.send(404, {"error": "不存在的路径"})

    def do_POST(self):
        if not self.trusted(write=True):
            return self.send(403, {"error": "禁止跨站操作"})
        if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
            return self.send(415, {"error": "仅接受JSON"})
        if self.headers.get("Transfer-Encoding"):
            return self.send(400, {"error": "不支持分块请求"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 32000:
                return self.send(413, {"error": "请求过大或为空"})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Object required")
            if self.path == "/api/config":
                if set(data) != {"revision", "changes"}:
                    raise ValueError("Unsupported fields")
                return self.send(200, self.server.console.save(data["revision"], data["changes"]))
            if self.path == "/api/jobs":
                if not {"action"} <= set(data) <= {"action", "options"}:
                    raise ValueError("Unsupported fields")
                return self.send(
                    202, self.server.console.submit(data["action"], data.get("options", {}))
                )
            return self.send(404, {"error": "不存在的操作"})
        except Conflict:
            return self.send(409, {"error": "配置已被修改或任务正在运行；请刷新后重试。"})
        except (ValueError, KeyError, TypeError):
            return self.send(400, {"error": "设置未保存：请检查时区、时段、预算和字段范围。"})
        except Exception:
            return self.send(500, {"error": "操作失败；未返回内部信息。"})


def bind_console(config="config/settings.json", port=8787, auto_port=False):
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("Invalid console port")
    attempts = range(port, min(port + 10, 65536)) if auto_port and port else (port,)
    for candidate in attempts:
        try:
            return ConsoleServer(candidate, config)
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
    raise ValueError("本机端口已被占用，请关闭旧控制台，或指定 ui --port 8890。")


def serve(config="config/settings.json", port=8787, auto_port=False, open_browser=False):
    server = bind_console(config, port, auto_port)
    print("中文内容控制台：" + server.origin + "  （备选预览不发布）", flush=True)
    print("免费演练不联网；生成真实备选会调用 AI 并记录费用。", flush=True)
    print("保持终端窗口打开；停止请按 Control + C。", flush=True)
    try:
        if open_browser:
            import webbrowser

            try:
                if not webbrowser.open(server.origin, new=2):
                    print("浏览器未自动打开，请手动访问上方地址。", flush=True)
            except Exception:
                print("浏览器未自动打开，请手动访问上方地址。", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
