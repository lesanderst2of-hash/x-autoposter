"""Agent Reach's audited X backend, isolated from all publishing credentials.

No upstream CLI/client/auth entry point is executed. The child uses only the
upstream's pure query metadata and parser, with an ordinary HTTPS transport.
SearchTimeline is a read-only POST; every other allowed operation is GET.
"""

import importlib.metadata
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

UPSTREAM_VERSION = "0.8.6"
UPSTREAM_COMMIT = "7c634e0d396b1e7af9f63315b414925fe4f29ae7"
AGENT_REACH_COMMIT = "94f06c1969dfc1834001269d79d3ad0972d9dee6"
ACTUAL_SOURCE = "Agent Reach / twitter-cli restricted HTTPS reader"
MAX_RESULTS = 20
MAX_OUTPUT_BYTES = 2_000_000
MAX_REQUESTS = 3
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
IDENTIFIER = re.compile(r"[1-9][0-9]{0,24}")
STATUSES = {"ok", "missing_credentials", "unavailable", "rate_limited", "timeout",
            "invalid_response", "policy_blocked"}
REASONS = {"", "explicit_credentials_required", "invalid_explicit_credentials",
           "backend_not_installed", "unsupported_backend_version", "backend_contract_changed",
           "authentication_failed", "read_endpoint_unavailable", "network_error", "rate_limited",
           "timeout", "invalid_response", "output_limit", "unsafe_operation", "resource_limit",
           "index_discovery_only", "index_backend_unavailable"}


def result(status, reason="", *, attempted=0, completed=0):
    return {"records": [], "discoveries": [], "status": status, "reason": reason,
            "actual_source": ACTUAL_SOURCE, "requests_attempted": attempted,
            "requests_completed": completed, "filter_counts": {}}


def _credentials(environ):
    values = [environ.get(k, "") for k in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")]
    if not all(values):
        return None, "explicit_credentials_required"
    if any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,512}", v)
           for v in values):
        return None, "invalid_explicit_credentials"
    return dict(zip(("TWITTER_AUTH_TOKEN", "TWITTER_CT0"), values)), ""


def environment_check(environ=None):
    """Local metadata only: never runs upstream status or reads browser cookies."""
    environ = os.environ if environ is None else environ
    credentials, reason = _credentials(environ)
    try:
        version = importlib.metadata.version("twitter-cli")
    except importlib.metadata.PackageNotFoundError:
        version = None
    status = "missing_credentials" if not credentials else "unavailable"
    if credentials:
        reason = ("backend_not_installed" if version is None else
                  "unsupported_backend_version" if version != UPSTREAM_VERSION else "")
    return {**result(status, reason), "installed": version is not None,
            "version": version, "supported_version": UPSTREAM_VERSION,
            "upstream_commit": UPSTREAM_COMMIT, "agent_reach_commit": AGENT_REACH_COMMIT,
            "explicit_credentials_present": bool(credentials), "online_verified": False,
            "browser_credentials_accessed": False}


def probe_backend(credentials=None, reader="twitter_cli"):
    if reader != "twitter_cli":
        return {**result("policy_blocked", "unsafe_operation"), "available": False,
                "credential_present": False, "online_verified": False, "version": None}
    report = environment_check(os.environ if credentials is None else credentials)
    report["available"] = bool(report["version"] == UPSTREAM_VERSION
                               and report["explicit_credentials_present"])
    report["credential_present"] = report["explicit_credentials_present"]
    return report


def _bounded_child(request, credentials, timeout_seconds, python_executable):
    """Fixed program/JSON stdin, bounded pipes, no shell or inherited service keys."""
    child = Path(__file__).with_name("agent_reach_child.py").resolve()
    env = {"LANG": "C.UTF-8", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    if os.name == "nt" and os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    env.update(credentials)
    data = json.dumps(request, ensure_ascii=False).encode("utf-8")
    if len(data) > 20_000:
        return result("policy_blocked", "unsafe_operation")
    with tempfile.TemporaryDirectory(prefix="x-read-only-") as directory:
        process = subprocess.Popen(
            [python_executable, "-I", str(child)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=directory,
            env=env, shell=False, start_new_session=os.name != "nt", close_fds=True,
        )
        chunks, exceeded = [], threading.Event()

        def read_pipe(pipe, retain):
            total = 0
            while block := pipe.read(65536):
                total += len(block)
                if total > MAX_OUTPUT_BYTES:
                    exceeded.set()
                    break
                if retain:
                    chunks.append(block)

        readers = [threading.Thread(target=read_pipe, args=(process.stdout, True), daemon=True),
                   threading.Thread(target=read_pipe, args=(process.stderr, False), daemon=True)]
        for thread in readers:
            thread.start()

        def close_pipe(pipe):
            try:
                pipe.close()
            except OSError:
                # An early worker exit can make buffered flush/close report
                # BrokenPipe or Windows EINVAL. Never expose that exception.
                pass

        try:
            try:
                process.stdin.write(data)
            except OSError:
                # Still drain and validate the bounded output below; an input
                # pipe failure cannot bypass timeout or credential-echo guards.
                pass
            finally:
                close_pipe(process.stdin)
            deadline = time.monotonic() + timeout_seconds
            failure = None
            while process.poll() is None:
                if exceeded.is_set():
                    failure = result("invalid_response", "output_limit")
                    break
                if time.monotonic() >= deadline:
                    failure = result("timeout", "timeout")
                    break
                time.sleep(0.025)
            if failure:
                if os.name != "nt":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
            process.wait(timeout=3)
            for thread in readers:
                thread.join(timeout=1)
            if failure:
                return failure
            if exceeded.is_set():
                return result("invalid_response", "output_limit")
            raw = b"".join(chunks)
            # Even an upstream credential echo must never enter a report.
            if any(v.encode() in raw for v in credentials.values()):
                return result("invalid_response", "invalid_response")
            try:
                return json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeError):
                return result("invalid_response", "invalid_response")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe and not pipe.closed:
                    close_pipe(pipe)


class ReadOnlyXBackend:
    """Bounded search, public account posts and known-post re-observation."""

    def __init__(self, credentials=None, *, timeout_seconds=20, max_requests=6,
                 reader="twitter_cli", python_executable=None,
                 index_discovery=False, environ=None, runner=None):
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 5 <= timeout_seconds <= 90 or type(index_discovery) is not bool):
            raise ValueError("Invalid read-only X resource bounds")
        if reader != "twitter_cli" or type(max_requests) is not int or not 1 <= max_requests <= 6:
            raise ValueError("Unsupported X reader or request limit")
        executable = str(python_executable or sys.executable)
        if not Path(executable).is_absolute() or not Path(executable).is_file():
            raise ValueError("X reader Python must be an existing absolute path")
        self.timeout_seconds, self.python_executable = timeout_seconds, executable
        self.index_discovery = index_discovery
        self.environ = (credentials if credentials is not None else
                        os.environ if environ is None else environ)
        self.runner = runner or _bounded_child
        self.max_requests, self.requests_used = max_requests, 0

    def doctor(self):
        # No backend process, network, cookie file or upstream CLI is invoked.
        return probe_backend(self.environ)

    def _read(self, operation, target, max_results):
        if type(max_results) is not int or not 1 <= max_results <= MAX_RESULTS:
            raise ValueError("X reader result limit must be between 1 and 20")
        request = {"backend": "twitter-cli", "operation": operation, "target": target,
                   "max_results": max_results, "timeout_seconds": self.timeout_seconds,
                   "max_requests": min(MAX_REQUESTS, self.max_requests - self.requests_used)}
        if request["max_requests"] < 1:
            return result("policy_blocked", "resource_limit")
        credentials, reason = _credentials(self.environ)
        if not credentials:
            output = result("missing_credentials", reason)
        else:
            try:
                output = self.runner(request, credentials, self.timeout_seconds,
                                     self.python_executable)
                if (not isinstance(output, dict) or output.get("status") not in STATUSES
                        or output.get("reason") not in REASONS
                        or not isinstance(output.get("records"), list)
                        or len(output["records"]) > max_results):
                    return result("invalid_response", "invalid_response")
                attempted = output.get("requests_attempted", 0)
                completed = output.get("requests_completed", 0)
                if (type(attempted) is not int or not 0 <= attempted <= request["max_requests"]
                        or type(completed) is not int or not 0 <= completed <= attempted):
                    return result("invalid_response", "invalid_response")
                self.requests_used += attempted
            except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
                output = result("unavailable", "network_error")
        if (self.index_discovery and operation in {"search", "user_posts"}
                and output["status"] != "ok" and self.requests_used < self.max_requests):
            query = target if operation == "search" else "from:" + target
            try:
                fallback = self.runner({**request, "backend": "exa", "operation": "search",
                                        "target": query, "max_requests": 1}, {}, self.timeout_seconds,
                                       self.python_executable)
                if (isinstance(fallback, dict) and fallback.get("status") in STATUSES
                        and isinstance(fallback.get("discoveries"), list)
                        and len(fallback["discoveries"]) <= max_results):
                    output["discoveries"] = fallback["discoveries"]
                    output["index_status"] = fallback["status"]
                    output["index_reason"] = fallback.get("reason", "invalid_response")
                    for key in ("requests_attempted", "requests_completed"):
                        output[key] += fallback.get(key, 0)
                    self.requests_used += fallback.get("requests_attempted", 0)
            except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
                output["index_status"] = "unavailable"
                output["index_reason"] = "index_backend_unavailable"
        return output

    def search(self, query, max_results=10):
        if (not isinstance(query, str) or not 1 <= len(query) <= 512 or not query.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in query)):
            raise ValueError("Invalid literal X search")
        return self._read("search", query, max_results)

    def user_posts(self, handle, max_results=10):
        if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
            raise ValueError("Invalid plain X username")
        return self._read("user_posts", handle, max_results)

    def lookup(self, post_ids, max_results=10):
        if (not isinstance(post_ids, list) or not 1 <= len(post_ids) <= MAX_REQUESTS
                or len(set(post_ids)) != len(post_ids)
                or any(not isinstance(i, str) or not IDENTIFIER.fullmatch(i) for i in post_ids)):
            raise ValueError("Use at most 3 distinct X post identifiers")
        return self._read("lookup", post_ids, max_results)
