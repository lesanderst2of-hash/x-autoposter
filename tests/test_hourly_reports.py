"""A duplicate timer invocation must not erase useful production diagnostics."""
import importlib.util
import json
import sys
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('hourly', Path(__file__).resolve().parents[1] / 'deploy/hourly.py')
hourly = None
if sys.platform != 'win32':
    hourly = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hourly)


@unittest.skipIf(hourly is None, 'The production server worker requires POSIX file locks')
class RunReportTests(unittest.TestCase):
    def test_duplicate_keeps_last_real_collection_and_its_rejection_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = {'status': 'complete', 'collected': 34, 'editorial_outcome': 'no_eligible_topics'}
            (root / 'run.json').write_text(json.dumps(prior))
            (root / 'run-attempt.json').write_text(json.dumps({'status': 'duplicate_task_skipped'}))
            self.assertTrue(hourly.preserve_run_report(root))
            self.assertEqual(json.loads((root / 'run.json').read_text()), prior)
            self.assertEqual(json.loads((root / 'run-attempt.json').read_text())['status'], 'duplicate_task_skipped')

    def test_new_result_replaces_prior_and_malformed_result_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = {'status': 'complete', 'collected': 40, 'submitted': 1}
            (root / 'run-attempt.json').write_text(json.dumps(report))
            self.assertTrue(hourly.preserve_run_report(root))
            for bad in ('{', '[]', '{}'):
                (root / 'run-attempt.json').write_text(bad)
                self.assertFalse(hourly.preserve_run_report(root))
                self.assertEqual(json.loads((root / 'run.json').read_text()), report)
