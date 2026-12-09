"""Missing collector credentials must not disable unrelated posting or diagnosis."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('hourly_isolation', Path(__file__).resolve().parents[1] / 'deploy/hourly.py')
HOURLY = None
if sys.platform != 'win32':
    HOURLY = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(HOURLY)
BASE = {'DATABASE_URL': 'postgresql://fixture.invalid:5432/db?sslmode=require',
        'OPENAI_API_KEY': 'offline-fixture', 'BUFFER_API_KEY': 'offline-fixture',
        'BUFFER_ORGANIZATION_ID': 'org', 'BUFFER_CHANNEL_ID': 'channel', 'AUTOPOST_ENABLED': 'true'}


@unittest.skipIf(HOURLY is None, 'The production server worker requires POSIX file locks')
class StageIsolationTests(unittest.TestCase):
    def run_worker(self, mode='hourly', changed=None, removed=(), codes=None):
        env = {**BASE, **(changed or {})}
        for name in removed:
            env.pop(name, None)
        commands = []

        class Process:
            def __init__(self, command, **kwargs):
                commands.append(command)
                self.name = ('collect' if 'track-x-agent-reach' in command else
                             'health' if 'xautoposter.health_monitor' in command else
                             'preflight' if 'preflight' in command else 'publish')
                if '--report' in command and self.name == 'publish':
                    Path(command[command.index('--report') + 1]).write_text(json.dumps({'status': 'complete', 'submitted': 0}))

            def wait(self, timeout):
                return (codes or {}).get(self.name, 0)

        before = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            try:
                with patch.object(HOURLY, 'STATE', root), patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', ['hourly.py', '--mode', mode]), patch.object(HOURLY.subprocess, 'Popen', Process), contextlib.redirect_stdout(io.StringIO()) as out:
                    status = HOURLY.main()
                summaries = [json.loads(line) for line in out.getvalue().splitlines()]
                cycle = root / 'reports' / ('health-cycle.json' if mode == 'health' else 'cycle.json')
                return status, commands, summaries, json.loads(cycle.read_text()) if cycle.exists() else None
            finally:
                os.chdir(before)

    def test_health_does_not_require_ai_buffer_or_x_credentials(self):
        status, commands, _, cycle = self.run_worker('health', {'X_AGENT_REACH_ENABLED': 'true'},
            ('OPENAI_API_KEY', 'BUFFER_API_KEY', 'BUFFER_ORGANIZATION_ID', 'BUFFER_CHANNEL_ID'))
        self.assertEqual(status, 0)
        self.assertEqual(len(commands), 1)
        self.assertIn('xautoposter.health_monitor', commands[0])
        self.assertEqual(cycle['status'], 'ok')

    def test_missing_x_credentials_skip_collection_but_publish_and_diagnose(self):
        status, commands, _, cycle = self.run_worker(changed={'X_AGENT_REACH_ENABLED': 'true'})
        self.assertEqual(status, 1)
        self.assertEqual([s['stage'] for s in cycle['stages']], ['x-collect', 'publish', 'health'])
        self.assertEqual(cycle['stages'][0]['reason'], 'credentials_missing')
        self.assertEqual(cycle['stages'][0]['missing'], ['TWITTER_AUTH_TOKEN', 'TWITTER_CT0'])
        self.assertFalse(any('track-x-agent-reach' in c for c in commands))
        self.assertTrue(any('run' in c for c in commands))
        self.assertTrue(any('xautoposter.health_monitor' in c for c in commands))

    def test_missing_publisher_key_still_collects_and_diagnoses_without_publishing(self):
        status, commands, _, cycle = self.run_worker(changed={'X_AGENT_REACH_ENABLED': 'true',
            'TWITTER_AUTH_TOKEN': 'offline-fixture', 'TWITTER_CT0': 'offline-fixture'}, removed=('OPENAI_API_KEY',))
        self.assertEqual(status, 1)
        self.assertTrue(any('track-x-agent-reach' in c for c in commands))
        self.assertFalse(any('run' in c for c in commands))
        self.assertTrue(any('xautoposter.health_monitor' in c for c in commands))
        self.assertEqual(next(s for s in cycle['stages'] if s['stage'] == 'publish')['missing'], ['OPENAI_API_KEY'])

    def test_owner_manual_mode_reuses_single_publisher_without_model_key(self):
        status, commands, _, cycle = self.run_worker(changed={'CONTENT_CHAT_MANUAL_ONLY': 'true'},
                                                       removed=('OPENAI_API_KEY',))
        self.assertEqual(status, 0)
        publishers = [c for c in commands if 'run' in c]
        self.assertEqual(len(publishers), 1)
        self.assertIn('--manual-only', publishers[0])
        self.assertEqual([s['stage'] for s in cycle['stages']], ['publish', 'health'])

    def test_noncanonical_manual_flag_cannot_silently_change_original_publisher(self):
        for value in ('TRUE', '1', 'false'):
            status, commands, _, _ = self.run_worker(changed={'CONTENT_CHAT_MANUAL_ONLY': value},
                                                    removed=('OPENAI_API_KEY',))
            self.assertEqual(status, 1)
            self.assertFalse(any('run' in c for c in commands))

    def test_collector_failure_does_not_hide_successful_later_stages(self):
        status, commands, _, cycle = self.run_worker(changed={'X_AGENT_REACH_ENABLED': 'true',
            'TWITTER_AUTH_TOKEN': 'offline-fixture', 'TWITTER_CT0': 'offline-fixture'}, codes={'collect': 1})
        self.assertEqual(status, 1)
        self.assertEqual([s['exit_code'] for s in cycle['stages']], [1, 0, 0])
        self.assertEqual(len(commands), 3)

    def test_disabled_autopost_still_prevents_collecting_and_publishing(self):
        status, commands, summaries, _ = self.run_worker(changed={'AUTOPOST_ENABLED': 'false'})
        self.assertEqual(status, 2)
        self.assertEqual(commands, [])
        self.assertEqual(summaries[-1]['status'], 'runtime_gate_disabled')

    def test_invalid_shared_database_does_not_start_any_network_stage(self):
        for database in ('', 'postgresql://fixture.invalid:6543/db', 'http://fixture.invalid'):
            with self.subTest(database=database):
                status, commands, _, _ = self.run_worker(changed={'DATABASE_URL': database})
                self.assertEqual(status, 2)
                self.assertEqual(commands, [])

    def test_configured_hourly_preserves_stage_order_and_report(self):
        status, commands, _, cycle = self.run_worker(changed={'X_AGENT_REACH_ENABLED': 'true',
            'TWITTER_AUTH_TOKEN': 'offline-fixture', 'TWITTER_CT0': 'offline-fixture'})
        self.assertEqual(status, 0)
        self.assertEqual([s['stage'] for s in cycle['stages']], ['x-collect', 'publish', 'health'])
        self.assertEqual(len(commands), 3)
        self.assertNotIn('offline-fixture', json.dumps(cycle))
