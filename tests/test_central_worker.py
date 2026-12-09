"""Diagnostic work survives restart and has no external client dependencies."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from test_system import Base, NOW
from xautoposter.central_control import Store
from xautoposter.central_worker import main, tick


class CentralWorkerTests(Base):
    def test_tick_finishes_only_fixed_local_diagnostic(self):
        store = Store(self.db)
        store.initialize_local()
        task = store.enqueue_diagnostic(operation_id=str(uuid.uuid4()), now=NOW)
        result = tick(store, clock=lambda: NOW)
        self.assertEqual(result["external_calls"], 0)
        self.assertEqual(store.task(task["task_id"])["status"], "succeeded")
        self.assertEqual(tick(store, clock=lambda: NOW)["completed"], [])

    def test_task_can_be_completed_by_a_new_worker_instance(self):
        store = Store(self.db)
        store.initialize_local()
        task = store.enqueue_diagnostic(operation_id=str(uuid.uuid4()), now=NOW)
        tick(Store(self.db), clock=lambda: NOW)
        self.assertEqual(Store(self.db).task(task["task_id"])["status"], "succeeded")


class CentralWorkerCLITests(unittest.TestCase):
    def invoke(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = main(argv)
        return result, json.loads(out.getvalue())

    def test_disabled_cli_does_not_connect_or_read_dotenv(self):
        with patch.dict(os.environ, {"CENTRAL_CONTROL_ENABLED": "false"}), patch(
                "xautoposter.central_worker.Database", side_effect=AssertionError("DB access")):
            status, report = self.invoke(["tick"])
        self.assertEqual(status, 0)
        self.assertEqual(report["state"], "disabled")

    def test_local_fixture_ignores_production_environment(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "DATABASE_URL": "postgresql://must-never-be-used/fixture"}):
            db = str(Path(tmp) / "central.sqlite")
            status, report = self.invoke(["status", "--local-db", db, "--initialize-local"])
            self.assertEqual(status, 0)
            self.assertTrue(report["publication"]["desired_paused"])

    def test_local_initialization_requires_explicit_local_database(self):
        status, report = self.invoke(["status", "--initialize-local"])
        self.assertEqual(status, 2)
        self.assertEqual(report["error"], "explicit_local_database_required")

    def test_production_dsn_cannot_be_mistaken_for_a_local_database_file(self):
        for url in ('host=127.0.0.1 dbname=test user=fixture password=fixture', 'sqlite:///wrong.sqlite'):
            with patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true', 'CENTRAL_JOBS_ENABLED': 'true',
                    'CENTRAL_WORKER_DATABASE_URL': url}, clear=True), patch(
                    'xautoposter.central_worker.Database', side_effect=AssertionError('Must reject before opening a file')):
                status, report = self.invoke(['tick', '--execute-jobs'])
            self.assertEqual(status, 2)
            self.assertEqual(report['error'], 'central_configuration_invalid')

    def test_restricted_worker_does_not_start_with_a_second_legacy_database_credential(self):
        with patch.dict(os.environ, {'CENTRAL_CONTROL_ENABLED': 'true', 'CENTRAL_JOBS_ENABLED': 'true',
                'CENTRAL_WORKER_DATABASE_URL': 'postgresql://worker@invalid/test',
                'DATABASE_URL': 'postgresql://admin@invalid/legacy'}, clear=True), patch(
                'xautoposter.central_worker.Database', side_effect=AssertionError('Reject before connecting')):
            status, report = self.invoke(['tick', '--execute-jobs'])
        self.assertEqual(status, 2)
        self.assertEqual(report['error'], 'central_configuration_invalid')


if __name__ == "__main__":
    unittest.main()
