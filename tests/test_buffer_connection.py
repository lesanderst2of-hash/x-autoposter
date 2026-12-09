"""One-post onboarding regressions with fixture Buffer; never public posts."""

import copy
import getpass
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, UTC
from pathlib import Path
from unittest.mock import MagicMock, patch

import test_local_proxy as TLS_FIXTURE
from xautoposter import buffer_connection as FLOW
from xautoposter.ai import BudgetExceeded
from xautoposter.config import load
from xautoposter.local_proxy import buffer_http
from xautoposter.security import atomic_write
from xautoposter.transport import (HTTP, LocalBufferProxyConnection, LocalProxyError,
                                  PublicHTTPSConnection, PublicHTTPSHandler, RemoteError)
from xautoposter.util import iso

KEY = "buffer_fixture_" + "a" * 40
NOW = datetime(2026, 10, 11, 9, 0, tzinfo=UTC)


class FakeBuffer:
    def __init__(self):
        self.calls, self.posts = [], []
        self.orgs = [{"id": "org-fixture", "name": "Fixture organization"}]
        self.channels = [{"id": "x-fixture", "name": "fixture_account", "service": "twitter",
                          "timezone": "Asia/Shanghai", "isQueuePaused": False}]
        self.paused, self.locked, self.disconnected, self.at_limit = False, False, False, False
        self.fail_mutation, self.accept_before_timeout, self.duplicate_recovery = False, False, False
        self.bad_success, self.reject, self.bad_due = False, False, False
        self.on_create = None

    def json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        assert url == "https://api.buffer.com"
        assert kwargs["headers"] == {"Authorization": "Bearer " + KEY}
        payload, data = kwargs["payload"], None
        query, variables = payload["query"], payload["variables"]
        if "createPost" in query:
            if self.reject:
                return {"data": {"createPost": {"__typename": "ValidationError", "message": KEY}}}, {}
            request = variables["input"]
            assert request["mode"] == "customScheduled" and request["schedulingType"] == "automatic"
            post = {"id": "buffer-post-fixture", "text": request["text"], "channelId": request["channelId"],
                    "dueAt": request["dueAt"], "createdAt": iso(NOW), "sentAt": None, "status": "scheduled"}
            if retweet := request.get("metadata", {}).get("twitter", {}).get("retweet"):
                assert retweet["comment"] == request["text"]
                post["metadata"] = {"retweet": {"id": retweet["id"],
                                               "url": "https://x.com/i/web/status/" + retweet["id"]}}
            if not self.fail_mutation or self.accept_before_timeout:
                self.posts.append(post)
            if self.on_create:
                self.on_create()
            if self.fail_mutation:
                raise RemoteError(KEY, kind="network_timeout")
            if self.bad_due:
                post = {**post, "dueAt": iso(NOW)}
            if self.bad_success:
                return {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {}}}}, {}
            data = {"createPost": {"__typename": "PostActionSuccess", "post": post}}
        elif "dailyPostingLimits" in query:
            data = {"dailyPostingLimits": [{"channelId": "x-fixture", "isAtLimit": self.at_limit,
                                            "limit": 100, "scheduled": 0, "sent": 0}]}
        elif "posts(input" in query:
            posts = copy.deepcopy(self.posts)
            if self.duplicate_recovery:
                posts += [{**p, "id": "different-id"} for p in posts]
            data = {"posts": {"edges": [{"node": p} for p in posts],
                              "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        elif " post(input" in query:
            post = next(p for p in self.posts if p["id"] == variables["input"]["id"])
            data = {"post": post}
        elif " channel(input" in query:
            channel = self.channels[0]
            data = {"channel": {**channel, "organizationId": "org-fixture", "isQueuePaused": self.paused,
                                "isLocked": self.locked, "isDisconnected": self.disconnected}}
        elif "channels(input" in query:
            data = {"channels": self.channels}
        elif "account" in query:
            data = {"account": {"organizations": self.orgs}}
        else:
            raise AssertionError("Unexpected query")
        return {"data": copy.deepcopy(data)}, {}

    @property
    def mutations(self):
        return sum("createPost" in kwargs["payload"]["query"] for _, kwargs in self.calls)


class BufferConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root, self.cfg, self.http = Path(self.temp.name), load(), FakeBuffer()
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.original = "# preserve\nOPENAI_API_KEY=" + "fixture-openai-private" + "\nEXTRA_OPTION=keep\n"
        atomic_write(self.root / ".env", self.original)

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def connect(self, **kwargs):
        return FLOW.connect(self.cfg, self.root, http=self.http, prompt=lambda: KEY,
                            choose=lambda options: options[0], clock=lambda: NOW, **kwargs)

    def smoke(self, publish=True):
        return FLOW.smoke(self.cfg, self.root, publish=publish, http=self.http, clock=lambda: NOW)

    def test_connect_preserves_ai_and_disables_worker_without_posting(self):
        result = self.connect()
        self.assertEqual(result["status"], "connected_readonly", result)
        env = (self.root / ".env").read_text()
        self.assertTrue(env.startswith(self.original))
        self.assertIn("AUTOPOST_ENABLED=false", env)
        self.assertEqual(self.http.mutations, 0)
        self.assertFalse(result["openai_accessed"])
        if os.name != "nt":
            self.assertEqual((self.root / ".env").stat().st_mode & 0o777, 0o600)
        FLOW.save_report(self.root, result, "buffer-connection")
        self.assertNotIn(KEY, (self.root / "reports/buffer-connection.json").read_text())

    def test_no_x_channel_does_not_save_token(self):
        self.http.channels[0]["service"] = "linkedin"
        result = self.connect()
        self.assertEqual(result["status"], "no_x_channel")
        self.assertEqual((self.root / ".env").read_text(), self.original)

    def test_disconnected_channel_stops_before_save(self):
        self.http.disconnected = True
        self.assertEqual(self.connect()["status"], "connection_failed")
        self.assertEqual((self.root / ".env").read_text(), self.original)

    def test_terminal_control_characters_in_channel_metadata_are_rejected(self):
        self.http.channels[0]["name"] = "unsafe\x1b[2J"
        result = self.connect()
        self.assertEqual(result["status"], "connection_failed")
        self.assertEqual((self.root / ".env").read_text(), self.original)
        self.assertEqual(self.http.mutations, 0)

    def test_timezone_mismatch_requires_operator_fix(self):
        self.http.channels[0]["timezone"] = "Europe/London"
        self.assertEqual(self.connect()["status"], "timezone_mismatch")
        self.assertNotIn(KEY, (self.root / ".env").read_text())

    def test_malformed_remote_channel_identity_or_flags_block_test_creation(self):
        self.connect()
        for change in ({"id": "unexpected-channel"}, {"isQueuePaused": None}):
            with self.subTest(change=change):
                original = self.http.json

                def response(*args, **kwargs):
                    data, headers = original(*args, **kwargs)
                    if "channel" in data.get("data", {}):
                        data["data"]["channel"].update(change)
                    return data, headers

                with patch.object(self.http, "json", side_effect=response):
                    result = self.smoke()
                self.assertEqual(result["status"], "connection_failed")
                self.assertEqual(self.http.mutations, 0)

    def test_proxy_setup_error_is_classified_before_any_api_request(self):
        with patch("xautoposter.buffer_connection.buffer_http", side_effect=LocalProxyError("proxy_detection_failed")):
            result = FLOW.connect(self.cfg, self.root, prompt=lambda: KEY, choose=lambda xs: xs[0])
        self.assertEqual(result["failure_stage"], "network_route")
        self.assertEqual(result["error_code"], "proxy_detection_failed")
        self.assertFalse(result["buffer_authenticated"])
        self.assertNotIn(KEY, json.dumps(result))

    def test_symlink_credentials_are_never_overwritten(self):
        path = self.root / ".env"
        path.unlink()
        target = self.root / "target"
        target.write_text("keep")
        path.symlink_to(target)
        self.assertEqual(self.connect()["status"], "connection_failed")
        self.assertEqual(target.read_text(), "keep")

    def test_credential_write_failure_keeps_original_file(self):
        with patch.object(FLOW, "save_credentials", side_effect=OSError(KEY)):
            result = self.connect()
        self.assertEqual(result["failure_stage"], "credential_save")
        self.assertEqual((self.root / ".env").read_text(), self.original)
        self.assertNotIn(KEY, json.dumps(result))

    def test_readonly_smoke_creates_no_post(self):
        self.connect()
        result = self.smoke(False)
        self.assertEqual(result["status"], "ready_readonly")
        self.assertEqual(self.http.mutations, 0)

    def test_old_private_ledger_migration_preserves_plain_post_recovery(self):
        path = self.root / "reports/buffer-live-test.db"
        atomic_write(path, "")
        original = ("old-test", "org-fixture", "x-fixture", "Approved text\nhttps://x.com/i/web/status/2000000000000000001",
                    iso(NOW), "sending", None, iso(NOW), iso(NOW))
        # SQLite's transaction context commits but does not close the file.
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("""CREATE TABLE buffer_connectivity_tests (
                test_key TEXT PRIMARY KEY, organization_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                text TEXT NOT NULL, due_at TEXT NOT NULL, status TEXT NOT NULL,
                buffer_post_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.execute("INSERT INTO buffer_connectivity_tests VALUES(?,?,?,?,?,?,?,?,?)", original)
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        for _ in range(2):
            db = FLOW.open_ledger(self.root)
            try:
                row = db.one("SELECT * FROM buffer_connectivity_tests")
                self.assertIsNone(row.pop("quote_id"))
                self.assertEqual(tuple(row.values()), original)
                remote = {"id": "recovered-post", "channelId": row["channel_id"],
                          "text": row["text"], "dueAt": row["due_at"]}
                self.assertTrue(FLOW.same_post(row, remote))
                remote["metadata"] = {"retweet": {"id": "2000000000000000001"}}
                self.assertFalse(FLOW.same_post(row, remote))
            finally:
                db.close()

    def test_plain_post_recovery_rejects_unexpected_native_quote(self):
        self.connect()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        self.assertEqual(self.smoke()["status"], "delivery_unconfirmed")
        self.http.posts[0]["metadata"] = {"retweet": {"id": "2000000000000000001"}}
        recovered = self.smoke()
        self.assertEqual(recovered["status"], "delivery_unconfirmed", recovered)
        self.assertEqual(recovered["candidate_matches"], 0)
        self.assertEqual(self.http.mutations, 1)

    def test_known_quote_reschedule_still_requires_original_quote_identity(self):
        row = {"test_key": "fixture", "buffer_post_id": "known-post", "channel_id": "x-fixture",
               "text": "Approved commentary", "quote_id": "2000000000000000001",
               "due_at": iso(NOW + timedelta(minutes=2))}
        post = {"id": "known-post", "channelId": "x-fixture", "text": row["text"],
                "metadata": {"retweet": {"id": row["quote_id"]}},
                "status": "sent", "dueAt": iso(NOW), "sentAt": iso(NOW)}
        result, db = FLOW.base_result(), MagicMock()
        FLOW.record_remote(db, row, post, result, NOW)
        self.assertTrue(result["publication_confirmed_by_buffer"])
        db.execute.assert_called_once()
        for metadata in (None, {}, {"retweet": {"id": "2000000000000000002"}},
                         {"retweet": {}}, {"twitter": {"retweet": {"id": row["quote_id"]}}}):
            with self.subTest(metadata=metadata):
                result, db = FLOW.base_result(), MagicMock()
                with self.assertRaises(FLOW.AmbiguousDelivery):
                    FLOW.record_remote(db, row, {**post, "metadata": metadata}, result, NOW)
                db.execute.assert_not_called()
                self.assertFalse(result["publication_confirmed_by_buffer"])

    def test_one_scheduled_post_then_repeat_only_reads_status(self):
        self.connect()
        result = self.smoke()
        self.assertEqual(result["status"], "scheduled", result)
        self.assertEqual(result["create_requests_this_execution"], 1)
        self.assertFalse(result["publication_confirmed_by_buffer"])
        self.assertEqual(self.smoke()["status"], "scheduled")
        self.assertEqual(self.http.mutations, 1)
        self.http.posts[0].update(status="sent", sentAt=iso(NOW + timedelta(minutes=3)))
        sent = self.smoke()
        self.assertEqual(sent["status"], "sent")
        self.assertTrue(sent["publication_confirmed_by_buffer"])
        self.assertEqual(sent["public_posts_verified_directly"], 0)
        self.assertEqual(self.http.mutations, 1)

    def test_known_sent_post_with_changed_due_reconciles_without_resend(self):
        self.connect()
        scheduled = self.smoke()
        remote_due = NOW + timedelta(minutes=1)
        sent_at = remote_due + timedelta(seconds=15)
        self.http.posts[0].update(status="sent", dueAt=iso(remote_due), sentAt=iso(sent_at))
        sent = self.smoke(False)
        self.assertEqual(sent["status"], "sent", sent)
        self.assertTrue(sent["publication_confirmed_by_buffer"])
        self.assertEqual(sent["scheduled_at_utc"], scheduled["scheduled_at_utc"])
        self.assertEqual(sent["remote_due_at_utc"], iso(remote_due))
        self.assertEqual(sent["sent_at_utc"], iso(sent_at))
        self.assertEqual(sent["create_requests_this_execution"], 0)
        self.assertEqual(self.smoke()["status"], "sent")
        self.assertEqual(self.http.mutations, 1)
        db = FLOW.open_ledger(self.root)
        try:
            row = db.one("SELECT * FROM buffer_connectivity_tests")
            self.assertEqual(row["due_at"], scheduled["scheduled_at_utc"])
            self.assertEqual(row["status"], "sent")
        finally:
            db.close()

    def test_known_sent_reschedule_requires_exact_identity_and_valid_timestamps(self):
        row = {"test_key": "fixture", "buffer_post_id": "known-post", "channel_id": "x-fixture",
               "text": FLOW.TEST_TEXT, "due_at": iso(NOW + timedelta(minutes=2))}
        post = {"id": "known-post", "channelId": "x-fixture", "text": FLOW.TEST_TEXT,
                "status": "sent", "dueAt": iso(NOW), "sentAt": iso(NOW)}
        for change in ({"id": "other-post"}, {"text": FLOW.TEST_TEXT + " "},
                       {"channelId": "other-channel"}, {"status": "scheduled"},
                       {"status": "sending"}, {"sentAt": None}, {"sentAt": "invalid"},
                       {"dueAt": None}, {"dueAt": "invalid"}, {"id": ""}):
            with self.subTest(change=change):
                db, result = MagicMock(), FLOW.base_result()
                with self.assertRaises(FLOW.AmbiguousDelivery):
                    FLOW.record_remote(db, row, {**post, **change}, result, NOW)
                db.execute.assert_not_called()
                self.assertFalse(result["publication_confirmed_by_buffer"])

    def test_unknown_sent_post_with_changed_due_remains_ambiguous_without_resend(self):
        self.connect()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        self.assertEqual(self.smoke()["status"], "delivery_unconfirmed")
        self.http.posts[0].update(status="sent", dueAt=iso(NOW), sentAt=iso(NOW))
        recovered = self.smoke()
        self.assertEqual(recovered["status"], "delivery_unconfirmed", recovered)
        self.assertEqual(recovered["candidate_matches"], 0)
        self.assertEqual(recovered["create_requests_this_execution"], 0)
        self.assertEqual(self.http.mutations, 1)
        db = FLOW.open_ledger(self.root)
        try:
            row = db.one("SELECT * FROM buffer_connectivity_tests")
            self.assertIsNone(row["buffer_post_id"])
            self.assertFalse(FLOW.same_post(row, self.http.posts[0]))
            with self.assertRaises(FLOW.AmbiguousDelivery):
                FLOW.record_remote(db, row, self.http.posts[0], FLOW.base_result(), NOW)
        finally:
            db.close()

    def test_paused_queue_is_not_unpaused_or_written(self):
        self.connect()
        self.http.paused = True
        self.assertEqual(self.smoke()["status"], "queue_paused")
        self.assertEqual(self.http.mutations, 0)

    def test_full_queue_stops_before_create(self):
        self.connect()
        self.cfg["buffer"]["queue_capacity"] = 1
        self.http.posts = [{"id": "external-post", "status": "scheduled"}]
        self.assertEqual(self.smoke()["status"], "queue_or_daily_limit")
        self.assertEqual(self.http.mutations, 0)

    def test_daily_limit_stops_before_create(self):
        self.connect()
        self.http.at_limit = True
        self.assertEqual(self.smoke()["status"], "queue_or_daily_limit")
        self.assertEqual(self.http.mutations, 0)

    def test_accepted_timeout_reconciles_without_resend(self):
        self.connect()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        self.assertEqual(self.smoke()["status"], "delivery_unconfirmed")
        recovered = self.smoke()
        self.assertEqual(recovered["status"], "scheduled")
        self.assertTrue(recovered["reconciled_without_resend"])
        self.assertEqual(self.http.mutations, 1)

    def test_unaccepted_timeout_never_resends_even_if_no_remote_match(self):
        self.connect()
        self.http.fail_mutation = True
        self.smoke()
        self.http.fail_mutation = False
        self.assertEqual(self.smoke()["status"], "delivery_unconfirmed")
        self.assertEqual(self.http.mutations, 1)

    def test_duplicate_remote_matches_remain_ambiguous(self):
        self.connect()
        self.http.fail_mutation, self.http.accept_before_timeout = True, True
        self.smoke()
        self.http.duplicate_recovery = True
        result = self.smoke()
        self.assertEqual(result["status"], "delivery_unconfirmed")
        self.assertEqual(result["candidate_matches"], 2)
        self.assertEqual(self.http.mutations, 1)

    def test_malformed_success_is_not_repeated(self):
        self.connect()
        self.http.bad_success = True
        self.assertEqual(self.smoke()["status"], "delivery_unconfirmed")
        self.assertEqual(self.smoke()["status"], "scheduled")
        self.assertEqual(self.http.mutations, 1)

    def test_success_due_mismatch_is_ambiguous_and_not_recreated(self):
        self.connect()
        self.http.bad_due = True
        self.assertEqual(self.smoke()["status"], "delivery_unconfirmed")
        self.assertEqual(self.smoke()["status"], "scheduled")
        self.assertEqual(self.http.mutations, 1)

    def test_interrupt_after_acceptance_reconciles_from_durable_sending(self):
        self.connect()
        self.http.on_create = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.smoke()
        self.http.on_create = None
        self.assertEqual(self.smoke()["status"], "scheduled")
        self.assertEqual(self.http.mutations, 1)

    def test_budget_before_mutation_is_not_counted_as_a_request(self):
        self.connect()
        original = FLOW.Buffer.create
        with patch.object(FLOW.Buffer, "create", side_effect=BudgetExceeded("budget")):
            blocked = self.smoke()
        self.assertEqual(blocked["create_requests_this_execution"], 0)
        self.assertEqual(self.http.mutations, 0)
        self.assertIs(FLOW.Buffer.create, original)
        self.assertEqual(self.smoke()["status"], "scheduled")

    def test_key_and_server_error_text_never_enter_report(self):
        self.connect()
        self.http.reject = True
        result = self.smoke()
        self.assertEqual(result["status"], "definitively_rejected")
        FLOW.save_report(self.root, result, "x-live-test")
        self.assertNotIn(KEY, json.dumps(result))
        if os.name != "nt":
            self.assertEqual((self.root / "reports/x-live-test.json").stat().st_mode & 0o777, 0o600)

    def test_accepted_post_local_write_failure_is_reconciled_without_resend(self):
        self.connect()
        with patch.object(FLOW, "record_remote", side_effect=OSError(KEY)):
            result = self.smoke()
        self.assertEqual(result["status"], "delivery_unconfirmed")
        self.assertEqual(self.smoke()["status"], "scheduled")
        self.assertEqual(self.http.mutations, 1)

    def test_inconsistent_sent_status_without_timestamp_never_confirms_publication(self):
        self.connect()
        self.smoke()
        self.http.posts[0]["status"] = "sent"
        result = self.smoke()
        self.assertEqual(result["status"], "delivery_unconfirmed")
        self.assertFalse(result["publication_confirmed_by_buffer"])
        self.assertEqual(self.http.mutations, 1)

    def test_concurrent_test_entry_stops_before_any_mutation(self):
        self.connect()
        with FLOW.local_file_lock(self.root / "reports/buffer-live-test.lock") as acquired:
            self.assertTrue(acquired)
            result = self.smoke()
        self.assertEqual(result["status"], "request_budget_or_lock_blocked")
        self.assertEqual(self.http.mutations, 0)

    def test_noninteractive_or_echoing_key_input_is_refused(self):
        with patch("sys.stdin.isatty", return_value=False), self.assertRaises(CredentialsError):
            FLOW.prompt_token()
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass",
                side_effect=getpass.GetPassWarning("fixture")), self.assertRaises(CredentialsError):
            FLOW.prompt_token()


CredentialsError = FLOW.CredentialsError


@unittest.skipIf(os.name == "nt", "Mac .command entrypoints require POSIX bash")
class BufferLauncherTests(unittest.TestCase):
    def run_launcher(self, name, *, update_exit=0, resolve_exit=0, layout="legacy"):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home = root / "本机 home"
            if layout == "installed":
                incoming = home / "Desktop/移动后的 项目/x-autoposter"
                target = incoming
            else:
                incoming = root / "新版 Buffer 项目"
                target = root / "x-autoposter" if layout == "sibling" else home / "Desktop/x-autoposter"
            incoming.mkdir(parents=True)
            launcher = incoming / name
            original = Path(__file__).resolve().parents[1] / name
            launcher.write_bytes(original.read_bytes())
            target.mkdir(parents=True, exist_ok=True)
            fixture_bin = root / "bin"
            fixture_bin.mkdir()
            log = root / "calls.jsonl"
            python = fixture_bin / "python3.14"
            python.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
if '-c' in sys.argv:
    raise SystemExit(0)
with Path(os.environ['BUFFER_FIXTURE_LOG']).open('a') as f:
    f.write(json.dumps({'argv': sys.argv[1:], 'pythonpath': os.getenv('PYTHONPATH'), 'pythonhome': os.getenv('PYTHONHOME')}) + '\\n')
if '--resolve-target' in sys.argv:
    if os.environ['BUFFER_FIXTURE_RESOLVE_EXIT'] == '0':
        print(os.environ['BUFFER_FIXTURE_TARGET'])
    raise SystemExit(int(os.environ['BUFFER_FIXTURE_RESOLVE_EXIT']))
raise SystemExit(int(os.environ['BUFFER_FIXTURE_UPDATE_EXIT']) if '--target' in sys.argv else 0)
''')
            python.chmod(0o755)
            result = subprocess.run(["bash", str(launcher)], capture_output=True, text=True, timeout=10,
                                    env={"PATH": str(fixture_bin) + ":" + os.defpath, "HOME": str(home),
                                         "PYTHONPATH": "fixture-unsafe-inheritance", "PYTHONHOME": "fixture-unsafe-home",
                                         "BUFFER_FIXTURE_LOG": str(log), "BUFFER_FIXTURE_UPDATE_EXIT": str(update_exit),
                                         "BUFFER_FIXTURE_RESOLVE_EXIT": str(resolve_exit), "BUFFER_FIXTURE_TARGET": str(target)})
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            return result, calls, str(target), str(incoming)

    def test_commands_update_first_then_use_original_project_and_bounded_flags(self):
        for name in ("connect-buffer.command", "test-x.command"):
            with self.subTest(name=name):
                result, calls, target, incoming = self.run_launcher(name)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[0]["argv"], ["-u", incoming + "/scripts/update_local.py", "--resolve-target"])
                self.assertEqual(calls[1]["argv"], ["-u", incoming + "/scripts/update_local.py", "--target", target])
                args = ["-u", target + "/scripts/connect_buffer.py"]
                if name == "test-x.command":
                    args += ["--test", "--publish-one"]
                self.assertEqual(calls[2]["argv"], args)
                self.assertTrue(all(c["pythonpath"] is None and c["pythonhome"] is None for c in calls))

    def test_failed_offline_update_blocks_connection_or_post_command(self):
        for name in ("connect-buffer.command", "test-x.command"):
            with self.subTest(name=name):
                result, calls, _, _ = self.run_launcher(name, update_exit=2)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(len(calls), 2)


@unittest.skipIf(os.name == "nt", "Mac .command entrypoints require POSIX bash")
class ProjectLauncherTests(unittest.TestCase):
    run_launcher = BufferLauncherTests.run_launcher

    def test_moved_and_sibling_projects_are_used_by_every_launcher(self):
        actions = {
            "update-mac.command": [],
            "repair-rss.command": [["scripts/source_diagnostic.py", "--project"]],
            "expand-sources.command": [["scripts/expand_sources.py", "--project"],
                                       ["scripts/source_diagnostic.py", "--project"]],
            "preview-news.command": [["preview-news.py", "--paid"]],
            "connect-buffer.command": [["scripts/connect_buffer.py"]],
            "test-x.command": [["scripts/connect_buffer.py", "--test", "--publish-one"]],
            "test-news.command": [["test-news.py", "--paid", "--publish-one"]],
        }
        for layout in ("installed", "sibling"):
            for name, commands in actions.items():
                with self.subTest(layout=layout, name=name):
                    result, calls, target, incoming = self.run_launcher(name, layout=layout)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    expected = [["-u", incoming + "/scripts/update_local.py", "--resolve-target"],
                                ["-u", incoming + "/scripts/update_local.py", "--target", target]]
                    for script, *flags in commands:
                        expected.append(["-u", target + "/" + script, *flags,
                                         *([target] if "--project" in flags else [])])
                    self.assertEqual([call["argv"] for call in calls], expected)
                    self.assertTrue(all(c["pythonpath"] is None and c["pythonhome"] is None for c in calls))

    def test_resolution_failure_blocks_all_updates_and_actions(self):
        for name in ("update-mac.command", "repair-rss.command", "expand-sources.command",
                     "preview-news.command", "connect-buffer.command", "test-x.command", "test-news.command"):
            with self.subTest(name=name):
                result, calls, _, _ = self.run_launcher(name, resolve_exit=2)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(len(calls), 1)
                self.assertIn("--resolve-target", calls[0]["argv"])


class BufferProxyTests(unittest.TestCase):
    def test_buffer_factory_reuses_only_enabled_mac_loopback_settings(self):
        with patch("sys.platform", "darwin"), patch.dict(os.environ, {}, clear=True), patch(
                "xautoposter.local_proxy.macos_proxy_port", return_value=33210):
            http = buffer_http()
        self.assertEqual(http.buffer_proxy_port, 33210)
        self.assertIsNone(http.openai_proxy_port)

    def test_cloud_buffer_factory_cannot_use_local_proxy(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), patch(
                "xautoposter.local_proxy.macos_proxy_port", side_effect=AssertionError("no local settings")):
            self.assertIsNone(buffer_http().buffer_proxy_port)
            with self.assertRaises(LocalProxyError):
                buffer_http(local_port=33210)

    def test_buffer_proxy_never_receives_openai_or_news_requests(self):
        handler = PublicHTTPSHandler(buffer_proxy_port=33210)
        with patch.object(handler, "do_open") as opened:
            handler.https_open(MagicMock(host="api.buffer.com"))
            self.assertIs(opened.call_args.args[0].func, LocalBufferProxyConnection)
            for host in ("api.openai.com", "news.example.org"):
                handler.https_open(MagicMock(host=host))
                self.assertIs(opened.call_args.args[0], PublicHTTPSConnection)

    def test_buffer_proxy_refuses_retarget_and_disabled_tls(self):
        for host in ("api.openai.com", "api.buffer.com.evil.invalid", "api.buffer.com:8443"):
            with self.assertRaises(LocalProxyError):
                LocalBufferProxyConnection(host, proxy_port_value=33210)
        connection = LocalBufferProxyConnection("api.buffer.com", proxy_port_value=33210,
                                                 context=ssl._create_unverified_context())
        with patch("socket.socket") as sock, self.assertRaises(LocalProxyError):
            connection.connect()
        sock.assert_not_called()

    @unittest.skipUnless(shutil.which("openssl"), "openssl required for local TLS fixture")
    def test_real_buffer_tls_tunnel_never_exposes_key_in_plaintext(self):
        with tempfile.TemporaryDirectory() as folder:
            cert, key = Path(folder) / "cert.pem", Path(folder) / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=api.buffer.com",
                            "-addext", "subjectAltName=DNS:api.buffer.com"],
                           check=True, capture_output=True, timeout=15)
            with TLS_FIXTURE.LoopbackProxy(cert, key) as proxy:
                transport = HTTP(timeout=3, buffer_proxy_port=proxy.port)
                for handler in transport.opener.handlers:
                    if isinstance(handler, PublicHTTPSHandler):
                        handler._context = ssl.create_default_context(cafile=str(cert))
                with patch("socket.getaddrinfo", side_effect=AssertionError("no direct DNS")):
                    transport.json("https://api.buffer.com", headers={"Authorization": "Bearer " + KEY})
            self.assertTrue(proxy.connect_bytes.startswith(b"CONNECT api.buffer.com:443"))
            self.assertNotIn(KEY.encode(), proxy.connect_bytes)
            self.assertNotIn(b"Authorization", proxy.connect_bytes)
            self.assertEqual(proxy.sni, "api.buffer.com")
            self.assertIn(KEY.encode(), proxy.origin_bytes)

    @unittest.skipUnless(shutil.which("openssl"), "openssl required for local TLS fixture")
    def test_untrusted_buffer_tls_certificate_does_not_send_key_or_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            cert, key = Path(folder) / "cert.pem", Path(folder) / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=api.buffer.com",
                            "-addext", "subjectAltName=DNS:api.buffer.com"],
                           check=True, capture_output=True, timeout=15)
            with TLS_FIXTURE.LoopbackProxy(cert, key) as proxy:
                transport = HTTP(timeout=3, buffer_proxy_port=proxy.port)
                with patch("socket.getaddrinfo", side_effect=AssertionError("no fallback")), self.assertRaises(RemoteError) as error:
                    transport.json("https://api.buffer.com", headers={"Authorization": "Bearer " + KEY})
            self.assertEqual(error.exception.kind, "tls_certificate")
            self.assertEqual(proxy.origin_bytes, b"")
            self.assertNotIn(KEY.encode(), proxy.connect_bytes)
