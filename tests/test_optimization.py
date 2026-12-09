"""Regression tests for reliability/cost improvements; all providers remain mocked."""

import copy
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from test_system import Base, NOW, StubHTTP
from xautoposter.ai import BudgetExceeded, ContentResponseError, OpenAI
from xautoposter.buffer import AmbiguousDelivery, Buffer
from xautoposter.cli import main
from xautoposter.config import load, validate
from xautoposter.database import Database
from xautoposter.demo import news_fixtures
from xautoposter.models import select_model
from xautoposter.planning import PROFILES, SCENARIOS, estimate, profile_config, simulate, task_times
from xautoposter.quality import draft_check, eligible_clusters
from xautoposter.scheduling import counts_by_day
from xautoposter.transport import RemoteError
from xautoposter.util import iso


class CheckpointTests(Base):
    def test_compose_budget_keeps_selected_news_and_reuses_rank(self):
        compose = self.ai.compose
        with patch.object(self.ai, "compose", side_effect=BudgetExceeded):
            first = self.pipeline.run(NOW)
        self.assertTrue(first["ai_budget_limited"])
        self.assertEqual(self.ai.calls, 1)
        self.assertEqual(
            self.db.one("SELECT COUNT(*) AS n FROM news WHERE evaluated_at IS NOT NULL")["n"], 0
        )
        self.collector.count = 0
        self.ai.compose = compose
        second = self.pipeline.run(NOW + timedelta(hours=6))
        self.assertEqual(second["resumed_content_stage"], "selected")
        self.assertEqual(second["submitted"], 5)
        self.assertEqual(self.ai.calls, 3)

    def test_audit_outage_reuses_saved_drafts_after_restart(self):
        audit = self.ai.audit
        with patch.object(self.ai, "audit", side_effect=RemoteError("outage", 503)):
            first = self.pipeline.run(NOW)
        self.assertTrue(first["generation_deferred"])
        self.assertFalse(self.db.paused()["paused"])
        self.assertEqual(self.ai.calls, 2)
        self.collector.count = 0
        self.ai.audit = audit
        # Prove stage survives a new database connection, not just in-memory objects.
        self.db.close()
        self.db = Database(self.db.url)
        self.pipeline.db = self.db
        second = self.pipeline.run(NOW + timedelta(hours=6))
        self.assertEqual(second["resumed_content_stage"], "drafted")
        self.assertEqual(second["submitted"], 5)
        self.assertEqual(self.ai.calls, 3)

    def test_rank_outage_keeps_collected_checkpoint(self):
        with patch.object(self.ai, "rank", side_effect=RemoteError("outage", 503)):
            self.pipeline.run(NOW)
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "collected")
        self.collector.count = 0
        self.assertEqual(self.pipeline.run(NOW + timedelta(hours=6))["submitted"], 5)

    def test_malformed_job_is_bounded_and_retired(self):
        with patch.object(self.ai, "rank", side_effect=ContentResponseError) as rank:
            for hours in (0, 6, 12):
                self.pipeline.run(NOW + timedelta(hours=hours))
        self.assertEqual(rank.call_count, 2)
        self.assertEqual(
            self.db.one("SELECT status,failures FROM content_jobs")["status"], "discarded"
        )
        self.assertFalse(self.db.paused()["paused"])

    def test_setting_change_invalidates_checkpoint(self):
        with patch.object(self.ai, "compose", side_effect=BudgetExceeded):
            self.pipeline.run(NOW)
        self.cfg["editorial"]["persona"] = "A different configured style"
        self.pipeline.run(NOW + timedelta(hours=6))
        self.assertEqual(
            self.db.one("SELECT COUNT(*) AS n FROM content_jobs WHERE status='discarded'")["n"], 1
        )
        self.assertEqual(self.ai.calls, 4)  # rank twice, then compose/audit

    def test_expired_checkpoint_is_not_resumed(self):
        with patch.object(self.ai, "compose", side_effect=BudgetExceeded):
            self.pipeline.run(NOW)
        self.collector.count = 0
        result = self.pipeline.run(NOW + timedelta(hours=24))
        self.assertEqual(result["submitted"], 0)
        self.assertEqual(self.db.one("SELECT status FROM content_jobs")["status"], "discarded")

    def test_viable_topics_over_batch_limit_are_not_consumed(self):
        self.cfg["schedule"]["max_per_run"] = 3
        self.pipeline.run(NOW)
        self.assertEqual(len(self.db.fresh_news(NOW - timedelta(hours=1), 12)), 2)
        self.collector.count = 0
        self.assertEqual(self.pipeline.run(NOW + timedelta(hours=6))["submitted"], 2)

    def test_model_outage_does_not_block_existing_ready(self):
        self.seed(100)
        with patch.object(self.ai, "rank", side_effect=RemoteError("outage", 503)):
            result = self.pipeline.run(NOW)
        self.assertEqual(result["submitted"], 1)
        self.assertFalse(self.db.paused()["paused"])

    def test_refusal_does_not_block_existing_ready(self):
        self.seed(100)
        with patch.object(self.ai, "rank", side_effect=ContentResponseError):
            result = self.pipeline.run(NOW)
        self.assertEqual(result["submitted"], 1)
        self.assertFalse(self.db.paused()["paused"])

    def test_auth_rejection_pauses_submissions(self):
        self.seed(100)
        with patch.object(self.ai, "rank", side_effect=RemoteError("unauthorized", 401)):
            result = self.pipeline.run(NOW)
        self.assertEqual(result["submitted"], 0)
        self.assertTrue(self.db.paused()["paused"])

    def test_ready_expiring_before_slot_does_not_block_generation(self):
        old = self.seed(100)
        self.db.execute(
            "UPDATE posts SET expires_at=? WHERE id=?",
            (iso(NOW + timedelta(minutes=15)), old["id"]),
        )
        self.assertEqual(self.pipeline.run(NOW)["submitted"], 5)
        self.assertEqual(len(self.db.posts(["expired"])), 1)

    def test_schema_upgrade_preserves_history_and_pause(self):
        self.seed(100)
        self.db.set_paused(True, "preserve this", NOW)
        self.db.execute("DROP TABLE content_jobs")
        self.db.execute("DELETE FROM schema_version WHERE version=2")
        self.db.initialize()
        self.assertEqual(len(self.db.posts(["ready"])), 1)
        self.assertEqual(self.db.paused()["reason"], "preserve this")
        self.assertEqual(self.db.one("SELECT MAX(version) AS v FROM schema_version")["v"], 2)

    def test_queued_ready_policy_change_retires_previous_approval(self):
        self.buffer.mode = "full"
        self.pipeline.run(NOW)
        self.assertEqual(len(self.db.posts(["ready"])), 5)
        self.cfg["editorial"]["persona"] = "Changed editorial policy"
        self.collector.count = 0
        self.buffer.mode = "ok"
        self.assertEqual(self.pipeline.run(NOW + timedelta(hours=6))["submitted"], 0)
        self.assertEqual(len(self.db.posts(["expired"])), 5)

    def test_current_source_trust_overrides_cached_metadata(self):
        self.db.add_news(news_fixtures(NOW), NOW)
        self.db.refresh_sources(
            [dict(id="fixture", trust=0.1, primary=False, url="https://fixture.example/rss")]
        )
        self.assertTrue(
            all(
                n["trust"] == 0.1 and n["primary_source"] == 0
                for n in self.db.fresh_news(NOW - timedelta(hours=1), 10)
            )
        )
        self.assertEqual(
            self.db.fresh_news(NOW - timedelta(hours=1), 10, ["disabled-other-source"]), []
        )

    def test_daily_sql_view_uses_actual_publication_day(self):
        p = self.seed(100)
        self.db.update_post(
            p["id"],
            NOW,
            status="published",
            due_at=iso(NOW),
            published_at=iso(NOW + timedelta(days=1)),
        )
        self.assertEqual(self.db.one("SELECT utc_date FROM daily_counts")["utc_date"], "2026-10-12")

    def test_daily_count_unions_disjoint_remote_and_local(self):
        p = self.seed(100)
        self.db.update_post(
            p["id"], NOW, status="published", buffer_id="old", published_at=iso(NOW)
        )
        external = {"id": "manual", "status": "sent", "sentAt": iso(NOW)}
        self.assertEqual(counts_by_day(self.db, [external], self.cfg)["2026-10-11"], 2)

    def test_daily_count_does_not_double_count_shared_provider_id(self):
        p = self.seed(100)
        self.db.update_post(
            p["id"], NOW, status="published", buffer_id="same", published_at=iso(NOW)
        )
        remote = {"id": "same", "status": "sent", "sentAt": iso(NOW)}
        self.assertEqual(counts_by_day(self.db, [remote], self.cfg)["2026-10-11"], 1)

    def test_known_id_missing_from_list_is_read_directly(self):
        self.pipeline.run(NOW)
        original = self.buffer.snapshot
        self.buffer.channel = "fixture-channel"
        self.buffer.get_post = lambda id, now: copy.deepcopy(
            next(p for p in self.buffer.remote if p["id"] == id)
        )

        def limited(now, since):
            result = original(now, since)
            result["posts"] = []
            return result

        self.buffer.snapshot = limited
        self.db.set_paused(True, "test reads only", NOW)
        self.pipeline.run(NOW + timedelta(hours=6))
        self.assertEqual(len(self.db.posts(["published"])), 5)
        self.assertEqual(len(self.db.posts(["uncertain"])), 0)


class BudgetAndResponseTests(Base):
    def client(self, cfg=None):
        self.http = StubHTTP([{"data": {}}] * 10)
        return Buffer("test-key", "org", "chan", self.http, self.db, cfg or self.cfg)

    def test_short_window_stops_before_http_and_then_recovers(self):
        self.cfg["buffer"]["quarter_hour_request_budget"] = 2
        b = self.client()
        b.query("{}", {}, NOW)
        b.query("{}", {}, NOW)
        with self.assertRaises(BudgetExceeded):
            b.query("{}", {}, NOW)
        self.assertEqual(len(self.http.calls), 2)
        b.query("{}", {}, NOW + timedelta(minutes=16))
        self.assertEqual(len(self.http.calls), 3)

    def test_daily_window_includes_previous_hours(self):
        self.cfg["buffer"]["daily_request_budget"] = 2
        self.db.reserve_api("buffer", "query", "", 0, NOW - timedelta(hours=1))
        b = self.client()
        b.query("{}", {}, NOW)
        with self.assertRaises(BudgetExceeded):
            b.query("{}", {}, NOW)
        self.assertEqual(len(self.http.calls), 1)

    def test_rolling_month_stops_before_http(self):
        self.cfg["buffer"]["monthly_request_budget"] = 1
        self.db.reserve_api("buffer", "query", "", 0, NOW - timedelta(days=2))
        with self.assertRaises(BudgetExceeded):
            self.client().query("{}", {}, NOW)
        self.assertEqual(len(self.http.calls), 0)

    def test_atomic_reservation_from_two_connections(self):
        barrier = threading.Barrier(2)

        def attempt(_):
            db = Database(self.db.url)
            try:
                barrier.wait(timeout=5)
                try:
                    db.guarded_reserve(
                        "atomic-test", "test", "", 0, NOW, [(NOW - timedelta(hours=1), 1, "calls")]
                    )
                    return "reserved"
                except BudgetExceeded:
                    return "blocked"
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(attempt, range(2)))
        self.assertCountEqual(results, ["reserved", "blocked"])

    def test_mutation_success_must_match_identity_text_and_schedule(self):
        post = {"id": "remote", "channelId": "chan", "text": "post", "dueAt": iso(NOW)}
        for field, value in (
            ("channelId", "other"),
            ("text", "different"),
            ("dueAt", iso(NOW + timedelta(hours=1))),
            ("id", ""),
        ):
            h = StubHTTP(
                [
                    {
                        "data": {
                            "createPost": {
                                "__typename": "PostActionSuccess",
                                "post": {**post, field: value},
                            }
                        }
                    }
                ]
            )
            with self.assertRaises(AmbiguousDelivery):
                Buffer("test-key", "org", "chan", h, self.db, self.cfg).create(
                    {"text": "post"}, NOW, NOW
                )
            self.assertEqual(len(h.calls), 1)

    def test_model_truncation_is_charged_and_retryable(self):
        self.cfg = select_model(self.cfg, "gpt-4.1-mini-2025-04-14")
        r = {
            "status": "incomplete",
            "usage": {"input_tokens": 1000, "output_tokens": 200},
            "output": [],
        }
        with self.assertRaises(ContentResponseError):
            OpenAI("test-key", StubHTTP([r]), self.db, self.cfg).rank([], [], NOW)
        self.assertAlmostEqual(self.db.api_total("openai", NOW)["cost"], 0.00072)

    def test_invalid_usage_cannot_credit_budget(self):
        r = {
            "status": "completed",
            "usage": {"input_tokens": -1, "output_tokens": 10},
            "output": [],
        }
        with self.assertRaises(ContentResponseError):
            OpenAI("test-key", StubHTTP([r]), self.db, self.cfg).rank([], [], NOW)
        self.assertGreater(self.db.api_total("openai", NOW)["cost"], 0)

    def test_stage_specific_output_limit(self):
        r = {
            "status": "completed",
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": '{"clusters":[]}'}]}
            ],
        }
        h = StubHTTP([r])
        OpenAI("test-key", h, self.db, self.cfg).rank([], [], NOW)
        self.assertEqual(h.calls[0][1]["payload"]["max_output_tokens"],
                         self.cfg["ai"]["stage_output_tokens"]["rank"])

    def test_real_clock_anchors_cost_to_actual_request_day(self):
        tomorrow = NOW + timedelta(days=1)
        h = StubHTTP([RemoteError("timeout")])
        with self.assertRaises(RemoteError):
            OpenAI("test-key", h, self.db, self.cfg, clock=lambda: tomorrow).rank([], [], NOW)
        self.assertEqual(
            self.db.one("SELECT created_at FROM api_usage")["created_at"], iso(tomorrow)
        )

    def test_low_trust_primary_cannot_override_trusted_citation(self):
        items = news_fixtures(NOW, count=3)
        for i, n in enumerate(items):
            n["primary_source"] = int(i == 0)
            n["trust"] = 0.2 if i == 0 else 0.95
            n["publisher"] = "publisher" + str(i)
        c = {
            "key": "trusted",
            "label": "trusted",
            "news_ids": [n["id"] for n in items],
            "value_score": 90,
            "relevant": True,
            "timely": True,
            "reliable": True,
        }
        cluster = eligible_clusters([c], items, self.cfg, [])[0]
        draft = {
            "body": "Source records add useful detail. Analysis: transparent methods help scrutiny.",
            "claims": [
                {
                    "statement": items[1]["summary"],
                    "source_id": items[1]["id"],
                    "quote": items[1]["summary"],
                }
            ],
        }
        checked, reason = draft_check(draft, cluster, self.cfg, [])
        self.assertIsNone(reason)
        self.assertTrue(checked["text"].endswith(items[1]["url"]))
        draft["claims"][0] = {
            "statement": items[0]["summary"],
            "source_id": items[0]["id"],
            "quote": items[0]["summary"],
        }
        self.assertIsNone(draft_check(draft, cluster, self.cfg, [])[0])


class OfflinePlanningTests(unittest.TestCase):
    def test_simulation_relaxes_only_its_disposable_database_and_stays_offline(self):
        opened, synchronization_changes = [], []

        def disposable_database(url):
            db = Database(url)
            opened.append(db)
            execute = db.execute

            def recording_execute(sql, params=()):
                if sql.startswith(("PRAGMA synchronous", "PRAGMA journal_mode")):
                    synchronization_changes.append((url, sql))
                return execute(sql, params)

            db.execute = recording_execute
            initialize = db.initialize

            def initialize_without_disk_sync():
                self.assertEqual(db.one("PRAGMA synchronous")["synchronous"], 0)
                self.assertEqual(db.one("PRAGMA journal_mode")["journal_mode"], "memory")
                initialize()

            db.initialize = initialize_without_disk_sync
            return db

        with tempfile.TemporaryDirectory() as directory:
            persistent = Database("sqlite:///" + str(Path(directory) / "durable-ledger.db"), initialize=True)
            try:
                durable_before = persistent.one("PRAGMA synchronous")["synchronous"]
                journal_before = persistent.one("PRAGMA journal_mode")["journal_mode"]
                self.assertGreater(durable_before, 0)
                with (
                    patch("xautoposter.planning.Database", side_effect=disposable_database),
                    patch("socket.socket", side_effect=AssertionError("simulation must stay offline")),
                    patch("xautoposter.cli.read_env", side_effect=AssertionError("simulation read credentials")),
                ):
                    result = simulate(load(), days=1)
                self.assertEqual(persistent.one("PRAGMA synchronous")["synchronous"], durable_before)
                self.assertEqual(persistent.one("PRAGMA journal_mode")["journal_mode"], journal_before)
                self.assertEqual(len(opened), 1)
                changes = [item for item in synchronization_changes if "=" in item[1]]
                self.assertEqual(changes, [
                    (opened[0].url, "PRAGMA journal_mode=MEMORY"),
                    (opened[0].url, "PRAGMA synchronous=OFF"),
                ])
                temporary_path = Path(opened[0].url.removeprefix("sqlite:///"))
                self.assertEqual(temporary_path.name, "simulation.db")
                self.assertFalse(temporary_path.parent.exists())
                with self.assertRaises(sqlite3.ProgrammingError):
                    opened[0].one("SELECT 1")
                self.assertTrue(result["safety_check"])
                self.assertLessEqual(result["peak_queue"], result["queue_capacity"])
                self.assertEqual(result["duplicate_remote_texts"], 0)
                self.assertEqual(result["network_calls"], 0)
                self.assertEqual(result["billable_calls"], 0)
                self.assertEqual(result["real_posts"], 0)
            finally:
                persistent.close()

    def test_simulation_closes_before_cleanup_if_schema_initialization_fails(self):
        opened = []

        def failing_database(url):
            db = Database(url)
            opened.append(db)
            db.initialize = lambda: (_ for _ in ()).throw(RuntimeError("fixture schema failure"))
            return db

        with patch("xautoposter.planning.Database", side_effect=failing_database):
            with self.assertRaisesRegex(RuntimeError, "fixture schema failure"):
                simulate(load(), days=1)
        self.assertEqual(len(opened), 1)
        self.assertFalse(Path(opened[0].url.removeprefix("sqlite:///")).parent.exists())
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].one("SELECT 1")

    def test_simulation_releases_lock_and_closes_before_cleanup_on_worker_failure(self):
        opened, lock_closed_before_connection = [], []

        def disposable_database(url):
            db = Database(url)
            opened.append(db)
            close = db.close

            def closing_database():
                lock_closed_before_connection.append(db.lock_handle is None)
                close()

            db.close = closing_database
            return db

        def failing_run(worker, now):
            with worker.db.lock() as acquired:
                self.assertTrue(acquired)
                raise RuntimeError("fixture worker failure")

        with (
            patch("xautoposter.planning.Database", side_effect=disposable_database),
            patch("xautoposter.planning.Pipeline.run", new=failing_run),
        ):
            with self.assertRaisesRegex(RuntimeError, "fixture worker failure"):
                simulate(load(), days=1)
        self.assertEqual(lock_closed_before_connection, [True])
        self.assertFalse(Path(opened[0].url.removeprefix("sqlite:///")).parent.exists())
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].one("SELECT 1")

    def test_bad_config_rejects_boolean_numbers_nonfinite_and_bad_flags(self):
        for section, key, value in (
            ("schedule", "daily_target", True),
            ("ai", "monthly_budget_usd", float("nan")),
            ("editorial", "min_trust", 2),
            ("schedule", "slots", ["1:00"]),
            ("editorial", "include_source_url", "false"),
            ("buffer", "daily_request_budget", 251),
        ):
            cfg = load()
            cfg[section][key] = value
            with self.assertRaises(ValueError):
                validate(cfg)

    def test_daily_chron_uses_actual_utc_ticks(self):
        times = task_times(NOW, NOW + timedelta(days=1), load()["schedule"]["cron_utc"])
        self.assertEqual([t.hour for t in times], [0, 6, 12, 18])
        with self.assertRaises(ValueError):
            task_times(NOW, NOW + timedelta(days=1), "17 */0 * * *")

    def test_profiles_match_documented_json(self):
        docs = json.loads(Path("config/schedule_profiles.json").read_text())
        for name, fields in PROFILES.items():
            self.assertEqual(fields, {k: docs[name][k] for k in fields})

    def test_estimates_are_explicit_and_within_default_cap(self):
        # Historical cheaper-model baseline; Sol estimates are tested separately.
        mini = select_model(load(), "gpt-4.1-mini-2025-04-14")
        four = estimate(profile_config(mini, "four_runs"))
        six = estimate(profile_config(mini, "six_runs"))
        self.assertAlmostEqual(four["ai_cost_estimate_usd"], 2.208)
        self.assertAlmostEqual(six["ai_cost_estimate_usd"], 3.312)
        self.assertEqual(four["one_missed_run_capacity"], 15)
        self.assertEqual(six["one_missed_run_capacity"], 20)
        self.assertLess(six["actions_timeout_bound_minutes"], 2000)

    def test_all_scenarios_keep_queue_and_dedup_invariants(self):
        for profile in PROFILES:
            for scenario in SCENARIOS:
                with self.subTest(profile=profile, scenario=scenario):
                    result = simulate(profile_config(load(), profile), days=7, scenario=scenario)
                    self.assertTrue(result["safety_check"])
                    self.assertEqual(result["network_calls"], 0)
                    self.assertLessEqual(max(result["published_per_day"].values()), 20)
                    if scenario == "normal":
                        self.assertTrue(all(n == load()["schedule"]["daily_target"] for n in result["published_per_day"].values()))
                    elif scenario == "ambiguous_delivery":
                        self.assertGreater(result["paused_runs"], 0)
                    elif scenario == "source_shortage":
                        self.assertLess(result["simulated_published"], 140)

    def test_six_runs_survives_one_missing_task_per_day_in_this_fixture(self):
        cfg = load()
        cfg["schedule"]["mode"] = "fixed"
        cfg["schedule"]["daily_target"] = 20  # Preserve the original capacity fixture.
        result = simulate(profile_config(cfg, "six_runs"), 7, "missed_run")
        self.assertEqual(result["simulated_published"], 140)
        self.assertLessEqual(result["peak_queue"], 10)

    def test_offline_cli_ignores_credentials_and_env_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch(
                    "xautoposter.cli.read_env", side_effect=AssertionError("offline read secrets")
                ),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main(["plan", "--report", tmp + "/plan.json"]), 0)
                self.assertEqual(
                    main(["simulate", "--days", "1", "--report", tmp + "/sim.json"]), 0
                )

    def test_disabled_worker_needs_no_database_or_keys(self):
        import tempfile

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=True),
            patch("xautoposter.cli.read_env"),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["run", "--report", tmp + "/disabled.json"]), 0)
            self.assertEqual(
                json.loads(Path(tmp + "/disabled.json").read_text())["status"],
                "runtime_gate_disabled",
            )
