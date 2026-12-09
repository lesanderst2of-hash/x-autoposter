"""Trusted verifier invoked in a private network namespace without runtime secrets."""
import argparse
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

MODULES = ('xautoposter.config', 'xautoposter.pipeline', 'xautoposter.collectors',
           'xautoposter.buffer', 'xautoposter.database', 'xautoposter.health_monitor', 'psycopg')
TESTS = ('test_system.PipelineTests', 'test_system.QualityTests', 'test_zero_output_recovery',
         'test_x_pipeline_safety', 'test_production_config', 'test_random_schedule',
         'test_hourly_buffer', 'test_hourly_reports')


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--config', required=True)
    parser.add_argument('--mode', choices=['verify', 'health'], required=True)
    args = parser.parse_args(argv)
    # systemd-run does not inherit production EnvironmentFile; fail closed if
    # an incorrectly invoked helper was nevertheless supplied sensitive env.
    if any(key in os.environ for key in ('DATABASE_URL', 'OPENAI_API_KEY', 'BUFFER_API_KEY',
                                        'TWITTER_AUTH_TOKEN', 'TWITTER_CT0', 'GITHUB_TOKEN')):
        return 2
    source = Path(args.source).resolve()
    sys.path[:0] = [str(source), str(source / 'tests')]
    os.chdir(source)
    try:
        for module in MODULES:
            importlib.import_module(module)
        from xautoposter.config import load
        load(args.config)  # no config transformation or production write
        check = subprocess.run([sys.executable, '-I', '-m', 'pip', 'check'], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=40, check=False)
        if check.returncode:
            return 3
        for path in [*(source / 'xautoposter').glob('*.py'), source / 'deploy/hourly.py']:
            compile(path.read_text(encoding='utf-8'), str(path), 'exec')
        if args.mode == 'health':
            return 0
        suite = unittest.defaultTestLoader.loadTestsFromNames(TESTS)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        print(json.dumps({'status': 'passed' if result.wasSuccessful() else 'failed',
                          'tests': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors)}))
        return 0 if result.wasSuccessful() and result.testsRun >= 30 else 5
    except Exception:
        return 6


if __name__ == '__main__':
    raise SystemExit(main())
