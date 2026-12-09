"""Explicit cloud-only profile; mock runner/DB, no production or account calls."""

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from test_x_cli_tracking import NOW, Reader, output
from xautoposter import cli, x_cli_tracking as TRACK
from xautoposter.config import load
from xautoposter.pipeline import Pipeline
from xautoposter.x_policy import collection_only_profile


class CollectionOnlyProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "config" / "settings.json"
        self.path.parent.mkdir()
        self.cfg = load()
        self.original = copy.deepcopy(self.cfg)
        self.path.write_text(json.dumps(self.cfg, ensure_ascii=False))
        self.saved_bytes = self.path.read_bytes()

    def invoke(self, flags=(), *, runtime=None, fake_run=False, backend_error=None):
        result = io.StringIO()
        supplied = {} if runtime is None else {"X_AGENT_REACH_ENABLED": runtime}
        if fake_run:
            supplied["DATABASE_URL"] = "fixture-db-locator"
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(result))
            stack.enter_context(patch.dict(os.environ, supplied, clear=True))
            stack.enter_context(patch.object(cli, "load", return_value=self.cfg))
            stack.enter_context(patch.object(cli, "now_utc", return_value=NOW))
            stack.enter_context(patch.object(cli, "read_env", side_effect=AssertionError("general .env forbidden")))
            stack.enter_context(patch.object(cli, "publisher", side_effect=AssertionError("Buffer forbidden")))
            stack.enter_context(patch.object(cli, "Buffer", side_effect=AssertionError("Buffer forbidden")))
            stack.enter_context(patch.object(cli, "OpenAI", side_effect=AssertionError("OpenAI forbidden")))
            stack.enter_context(patch.object(cli, "Pipeline", side_effect=AssertionError("publishing pipeline forbidden")))
            credentials = stack.enter_context(patch("xautoposter.x_reader_config.read_credentials",
                                                    return_value={} if fake_run else None,
                                                    side_effect=None if fake_run else AssertionError("credentials forbidden")))
            reader = stack.enter_context(patch("xautoposter.agent_reach_x.ReadOnlyXBackend",
                                               return_value=Reader(output(), output([]), output([]), output([])), side_effect=backend_error))
            database = stack.enter_context(patch.object(cli, "Database", return_value=Mock(),
                                                         side_effect=None if fake_run else AssertionError("DB forbidden")))
            def sample(profile, db, backend, now, **kwargs):
                # Real schema generation, using a fake Reader and logical clock.
                with patch.object(TRACK, "now_utc", return_value=now):
                    return TRACK.collect_cli_sample(profile, backend, now)
            runner = stack.enter_context(patch.object(TRACK, "run_cli_tracking",
                                                      side_effect=sample if fake_run else AssertionError("cloud run forbidden")))
            code = cli.main(["--config", str(self.path), "track-x-agent-reach", *flags])
        return code, json.loads(result.getvalue()), credentials, reader, database, runner

    def test_profile_and_live_read_without_exact_runtime_gate_never_access_accounts_or_db(self):
        for runtime in (None, "false", "TRUE", "True", "1", " true "):
            with self.subTest(runtime=runtime):
                code, shown, credentials, reader, database, runner = self.invoke(
                    ["--collection-only-profile", "--live-read"], runtime=runtime)
                self.assertEqual(code, 0)
                self.assertEqual(shown["status"], "collection_gate_disabled")
                credentials.assert_not_called()
                reader.assert_not_called()
                database.assert_not_called()
                runner.assert_not_called()
                self.assertEqual(self.cfg, self.original)
                self.assertEqual(self.path.read_bytes(), self.saved_bytes)

    def test_profile_without_live_read_is_only_a_closed_gate(self):
        code, shown, credentials, reader, database, runner = self.invoke(
            ["--collection-only-profile"], runtime="true")
        self.assertEqual(code, 0)
        self.assertEqual(shown["status"], "collection_gate_disabled")
        credentials.assert_not_called()
        reader.assert_not_called()
        database.assert_not_called()
        runner.assert_not_called()

    def test_omitting_profile_keeps_original_closed_config_gate(self):
        code, shown, credentials, reader, database, runner = self.invoke(["--live-read"], runtime="true")
        self.assertEqual(code, 0)
        self.assertEqual(shown["status"], "collection_gate_disabled")
        credentials.assert_not_called()
        reader.assert_not_called()
        database.assert_not_called()
        runner.assert_not_called()

    def test_omitting_profile_keeps_previously_explicit_open_config_behavior(self):
        self.cfg["x_tracking"].update(enabled=True, backend="agent_reach")
        with patch("xautoposter.x_policy.collection_only_profile", side_effect=AssertionError("profile not requested")):
            code, shown, credentials, reader, database, runner = self.invoke(
                ["--live-read"], runtime="true", fake_run=True)
        self.assertEqual(code, 0, shown)
        self.assertIs(runner.call_args.args[0], self.cfg)
        self.assertEqual(shown["status"], "sampled")
        runner.assert_called_once()

    def test_approved_profile_only_runs_dedicated_collector_and_keeps_original_policy(self):
        pipeline = Pipeline(self.cfg, *(Mock() for _ in range(5)))
        before = pipeline.policy_hash(), pipeline.content_config_hash()
        code, shown, credentials, reader, database, runner = self.invoke(
            ["--collection-only-profile", "--live-read"], runtime="true", fake_run=True)
        self.assertEqual(code, 0, shown)
        self.assertEqual(shown["status"], "sampled")
        runner.assert_called_once()
        profile = runner.call_args.args[0]
        self.assertTrue(profile["x_tracking"]["enabled"])
        self.assertEqual(profile["x_tracking"]["backend"], "agent_reach")
        self.assertTrue(all(not source["enabled"] for source in profile["sources"] if source["kind"] == "x_snapshot"))
        for section in ("ai", "buffer", "editorial", "collection", "schedule", "retention", "cost_reference"):
            self.assertEqual(profile[section], self.original[section])
        self.assertEqual(profile["x_tracking"]["keywords"], self.original["x_tracking"]["keywords"])
        self.assertEqual(profile["x_tracking"]["agent_reach"], self.original["x_tracking"]["agent_reach"])
        credentials.assert_called_once()
        reader.assert_called_once()
        database.assert_called_once_with("fixture-db-locator")
        self.assertEqual(self.cfg, self.original)
        self.assertEqual(self.path.read_bytes(), self.saved_bytes)
        self.assertEqual((pipeline.policy_hash(), pipeline.content_config_hash()), before)
        self.assertEqual(shown["ai_calls"], 0)
        self.assertEqual(shown["publication_calls"], 0)
        raw = json.loads((self.root / "reports" / "x-agent-reach-run.json").read_text())
        self.assertEqual(TRACK.cli_report_to_news(raw, profile, NOW), ([], {}))
        self.assertEqual(TRACK.cli_report_to_news(raw, self.cfg, NOW), ([], {}))

    def test_profile_deepcopy_does_not_mutate_enabled_sources_or_other_parameters(self):
        cfg = copy.deepcopy(self.cfg)
        snapshot = next(source for source in cfg["sources"] if source["kind"] == "x_snapshot")
        snapshot["enabled"] = True
        original = copy.deepcopy(cfg)
        profile = collection_only_profile(cfg)
        self.assertEqual(cfg, original)
        self.assertFalse(next(source for source in profile["sources"] if source["kind"] == "x_snapshot")["enabled"])
        profile["x_tracking"]["keywords"].append("separate copy")
        self.assertEqual(cfg, original)

    def test_fixed_terminal_error_never_discloses_external_exception_or_credentials(self):
        private_text = "fixture_private_value_keep_hidden"
        code, shown, credentials, reader, database, runner = self.invoke(
            ["--collection-only-profile", "--live-read"], runtime="true", fake_run=True,
            backend_error=RuntimeError(private_text))
        self.assertEqual(code, 2)
        self.assertEqual(shown["status"], "failed")
        self.assertEqual(shown["reason"], "local_configuration_or_storage_error")
        self.assertNotIn(private_text, json.dumps(shown))
        database.assert_not_called()
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
