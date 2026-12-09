"""Launcher, local checks and loopback fallback; no real Mac or external accounts."""

import contextlib
import errno
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from xautoposter.cli import main
from xautoposter.config import load
from xautoposter.dashboard import Console, ConsoleServer, Conflict, bind_console, serve
from xautoposter.doctor import diagnose
from xautoposter.security import local_file_lock

ROOT = Path(__file__).resolve().parents[1]


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "settings.json"
        self.path.write_text(json.dumps(load(), ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_check_is_offline_and_leaves_configuration_untouched(self):
        original = self.path.read_bytes()
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("xautoposter.cli.read_env", side_effect=AssertionError(".env")),
            patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-secret-never-return"}),
        ):
            result = diagnose(self.path)
        self.assertTrue(result["offline_ready"])
        self.assertEqual(result["network_calls"], 0)
        self.assertFalse(result["accounts_checked"])
        self.assertNotIn("fixture-secret-never-return", json.dumps(result))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["settings.json"])

    def test_missing_driver_and_editorial_are_pending_not_offline_failure(self):
        cfg = load()
        cfg["editorial"]["topics"] = []
        cfg["sources"] = []
        self.path.write_text(json.dumps(cfg), encoding="utf-8")
        with patch("xautoposter.doctor.importlib.util.find_spec", return_value=None):
            result = diagnose(self.path)
        self.assertTrue(result["offline_ready"])
        checks = {c["name"]: c for c in result["checks"]}
        for name in ("postgres_driver", "editorial", "sources"):
            self.assertEqual(checks[name]["state"], "pending")

    def test_bad_or_missing_config_does_not_echo_raw_sensitive_content(self):
        self.path.write_text('{"private": "fixture-secret-never-return"', encoding="utf-8")
        for path in (self.path, self.path.parent / "missing.json"):
            result = diagnose(path)
            self.assertFalse(result["offline_ready"])
            self.assertNotIn("fixture-secret-never-return", json.dumps(result))

    def test_write_failure_reports_repair_instead_of_exception_details(self):
        with patch("xautoposter.doctor.tempfile.TemporaryDirectory", side_effect=PermissionError("private-path")):
            result = diagnose(self.path)
        self.assertFalse(result["offline_ready"])
        self.assertNotIn("private-path", json.dumps(result))

    def test_sqlite_is_closed_before_temporary_directory_cleanup(self):
        temporary_directory = tempfile.TemporaryDirectory
        sqlite_connect = sqlite3.connect
        connections = []

        def connect(*args, **kwargs):
            connection = sqlite_connect(*args, **kwargs)
            connections.append(connection)
            return connection

        @contextlib.contextmanager
        def checked_directory(*args, **kwargs):
            with temporary_directory(*args, **kwargs) as folder:
                yield folder
                self.assertEqual(len(connections), 1)
                with self.assertRaises(sqlite3.ProgrammingError):
                    connections[0].execute("SELECT 1")

        with (
            patch("xautoposter.doctor.sqlite3.connect", side_effect=connect),
            patch("xautoposter.doctor.tempfile.TemporaryDirectory", side_effect=checked_directory),
        ):
            result = diagnose(self.path)
        self.assertTrue(result["offline_ready"])
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["settings.json"])

    def test_sqlite_write_failure_still_closes_the_connection(self):
        connection = MagicMock(spec=sqlite3.Connection)
        connection.__enter__.return_value = connection
        connection.execute.side_effect = sqlite3.OperationalError("private-path")
        with patch("xautoposter.doctor.sqlite3.connect", return_value=connection):
            result = diagnose(self.path)
        connection.close.assert_called_once()
        checks = {c["name"]: c for c in result["checks"]}
        self.assertEqual(checks["local_write"]["state"], "failed")
        self.assertNotIn("private-path", json.dumps(result))

    def test_cli_doctor_is_offline_and_returns_nonzero_for_bad_config(self):
        report = self.path.parent / "doctor.json"
        with (
            patch("xautoposter.cli.read_env", side_effect=AssertionError(".env")),
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["--config", str(self.path), "doctor", "--report", str(report)]), 0)
            self.path.write_text("{}", encoding="utf-8")
            self.assertEqual(main(["--config", str(self.path), "doctor", "--report", str(report)]), 2)
        self.assertFalse(json.loads(report.read_text(encoding="utf-8"))["offline_ready"])


class LocalStartupTests(unittest.TestCase):
    def test_windows_console_binding_is_exclusive_before_bind(self):
        server = object.__new__(ConsoleServer)
        server.socket = MagicMock()
        server.allow_reuse_address = True
        with (
            patch("xautoposter.dashboard.sys.platform", "win32"),
            patch("xautoposter.dashboard.socket.SO_EXCLUSIVEADDRUSE", -5, create=True),
            patch("xautoposter.dashboard.ThreadingHTTPServer.server_bind") as bind,
        ):
            server.server_bind()
        self.assertFalse(server.allow_reuse_address)
        server.socket.setsockopt.assert_called_once_with(socket.SOL_SOCKET, -5, 1)
        bind.assert_called_once()

    def test_independent_consoles_cannot_save_while_file_lock_is_held(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            path.write_text(json.dumps(load()), encoding="utf-8")
            console = Console(path)
            try:
                original = console.overview()
                with local_file_lock(str(path) + ".console.lock") as acquired:
                    self.assertTrue(acquired)
                    with self.assertRaises(Conflict):
                        console.save(original["revision"], {"schedule": {"daily_target": 15}})
                console.save(original["revision"], {"schedule": {"daily_target": 15}})
                self.assertEqual(load(path)["schedule"]["daily_target"], 15)
            finally:
                console.close()

    def test_occupied_port_falls_back_and_keeps_both_servers_loopback_only(self):
        first = ConsoleServer(0, ROOT / "config/settings.json")
        second = None
        try:
            second = bind_console(ROOT / "config/settings.json", first.server_port, True)
            self.assertGreater(second.server_port, first.server_port)
            self.assertEqual(second.server_address[0], "127.0.0.1")
            self.assertEqual(first.server_address[0], "127.0.0.1")
        finally:
            if second:
                second.server_close()
            first.server_close()

    def test_default_port_does_not_silently_fall_back(self):
        with patch("xautoposter.dashboard.ConsoleServer", side_effect=OSError(errno.EADDRINUSE, "busy")):
            with self.assertRaises(ValueError):
                bind_console(ROOT / "config/settings.json", 8787)

    def test_non_occupancy_error_is_not_hidden_by_port_retry(self):
        with patch("xautoposter.dashboard.ConsoleServer", side_effect=OSError(errno.EACCES, "denied")) as factory:
            with self.assertRaises(OSError):
                bind_console(ROOT / "config/settings.json", 8787, True)
            self.assertEqual(factory.call_count, 1)

    def test_browser_failure_leaves_bound_console_running_and_closes_cleanly(self):
        server = ConsoleServer(0, ROOT / "config/settings.json")
        with (
            patch("xautoposter.dashboard.bind_console", return_value=server),
            patch.object(server, "serve_forever", side_effect=KeyboardInterrupt) as running,
            patch("webbrowser.open", side_effect=RuntimeError("not-installed")),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            serve(ROOT / "config/settings.json", open_browser=True)
        running.assert_called_once()
        self.assertIn("手动访问", output.getvalue())
        self.assertEqual(server.socket.fileno(), -1)

    def test_launcher_cli_and_config_work_outside_project_directory_with_spaces(self):
        with tempfile.TemporaryDirectory(prefix="project with spaces ") as temp:
            root = Path(temp) / "Mac project 中文"
            for name in ("xautoposter", "config", "scripts"):
                shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
            result = subprocess.run(
                [sys.executable, "-c", "import runpy; runpy.run_path(__import__('sys').argv[1], run_name='launcher_test'); from xautoposter.config import load; assert load()['ai']['model']=='gpt-6.1-sol'", str(root / "scripts/start_console.py")],
                cwd=temp, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name != "nt" and shutil.which("bash"), "Mac command requires POSIX bash")
    def test_command_script_preserves_space_paths_and_does_not_install_or_load_env(self):
        with tempfile.TemporaryDirectory(prefix="mac shell space ") as temp:
            root = Path(temp) / "项目 folder"
            (root / "scripts").mkdir(parents=True)
            (root / "config").mkdir()
            (root / ".venv/bin").mkdir(parents=True)
            shutil.copy(ROOT / "start-mac.command", root)
            (root / "config/settings.json").write_text("{}", encoding="utf-8")
            (root / "scripts/start_console.py").write_text("# fixture", encoding="utf-8")
            fake = root / ".venv/bin/python"
            fake.write_text(
                '#!/bin/bash\nif [[ "$1" == "-c" ]]; then exit 0; fi\n[[ "$1" == "$PWD/scripts/start_console.py" ]] || exit 41\n[[ -z "${PYTHONPATH+x}" && -z "${PYTHONHOME+x}" ]] || exit 42\n[[ "$PYTHONUTF8" == 1 ]] || exit 43\nprintf "%s\\n" offline-launch-ok\n', encoding="utf-8",
            )
            fake.chmod(0o755)
            result = subprocess.run(
                ["bash", str(root / "start-mac.command")], cwd=temp,
                env={**os.environ, "PYTHONPATH": "ignored", "PYTHONHOME": "ignored"},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("offline-launch-ok", result.stdout)
            self.assertFalse((root / "reports").exists())
