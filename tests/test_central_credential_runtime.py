from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from xautoposter.central_credentials import CredentialError, PROVIDER_ENV_PATH, SERVICES
from xautoposter.central_credential_runtime import (CredentialServices, ENDPOINTS, MAX_RESPONSE,
    NoRedirect, RUNTIME_ENV, SYSTEMCTL, TIMEOUT, build_credential_callbacks, metadata_verifier)

KEY = 'offline-fixture-never-a-real-api-key'


class Response:
    status = 200
    headers = {}
    def __init__(self, body):
        self.body = body
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, limit):
        return self.body[:limit]


class Opener:
    def __init__(self, body=None, error=None):
        self.body, self.error, self.calls = body, error, []
    def open(self, request, **kwargs):
        self.calls.append((request, kwargs))
        if self.error:
            raise self.error
        return Response(json.dumps(self.body).encode())


class MetadataTests(unittest.TestCase):
    def test_default_closed_factory_and_verifier_never_request_or_run(self):
        opener = Opener()
        self.assertIsNone(metadata_verifier(opener=opener))
        self.assertTrue(all(v is None for v in build_credential_callbacks({}, opener=opener).values()))
        callbacks = build_credential_callbacks({'CENTRAL_CREDENTIALS_ENABLED': 'true'}, opener=opener)
        self.assertIsNone(callbacks['verifier'])
        self.assertFalse(opener.calls)

    def test_approved_fixed_gemini_metadata_single_get_header_not_query(self):
        opener = Opener({'models': [{'name': 'models/fixture'}], 'nextPageToken': 'must-not-follow'})
        callback = build_credential_callbacks({'CENTRAL_CREDENTIALS_ENABLED': 'true',
            'CENTRAL_CREDENTIAL_METADATA_PROBE_APPROVED': 'true'}, opener=opener)['verifier']
        result = callback('gemini', KEY)
        self.assertTrue(result['authenticated'])
        self.assertEqual(result['scope'], 'metadata_only')
        self.assertFalse(result['inference_verified'])
        self.assertFalse(result['billing_ready'])
        self.assertEqual(result['cost_status'], 'unknown')
        self.assertNotIn(KEY, json.dumps(result))
        self.assertEqual(len(opener.calls), 1)
        request, kwargs = opener.calls[0]
        self.assertEqual(request.full_url, ENDPOINTS['gemini'])
        self.assertNotIn(KEY, request.full_url)
        self.assertEqual(request.get_header('X-goog-api-key'), KEY)
        self.assertEqual(request.get_method(), 'GET')
        self.assertIsNone(request.data)
        self.assertEqual(kwargs, {'timeout': TIMEOUT})

    def test_tikhub_metadata_validates_active_user_bearer_no_free_claim(self):
        opener = Opener({'code': 200, 'api_key_data': {'api_key_status': 0},
            'user_data': {'email': 'private@example.com', 'balance': 3, 'is_active': True, 'account_disabled': False}})
        result = metadata_verifier(approved=True, opener=opener)('tikhub', KEY)
        self.assertTrue(result['authenticated'])
        self.assertEqual(result['cost_status'], 'unknown')
        self.assertEqual(opener.calls[0][0].get_header('Authorization'), 'Bearer ' + KEY)
        self.assertEqual(opener.calls[0][0].full_url, ENDPOINTS['tikhub'])
        self.assertNotIn('private@example.com', json.dumps(result))
        self.assertNotIn('balance', result)

    def test_inactive_user_rejected_and_bad_metadata_uncertain(self):
        result = metadata_verifier(approved=True, opener=Opener({'code': 200,
            'api_key_data': {}, 'user_data': {'is_active': False, 'account_disabled': True}}))('tikhub', KEY)
        self.assertFalse(result['authenticated'])
        for value in ({'error': {'message': KEY}}, {'models': 'not-list'}, []):
            with self.assertRaisesRegex(CredentialError, '^credential_metadata_invalid$'):
                metadata_verifier(approved=True, opener=Opener(value))('gemini', KEY)

    def test_auth_rejection_ignores_body_and_other_errors_never_retry(self):
        class Trap(BytesIO):
            def read(self, *args):
                raise AssertionError('must not read error body')
        for status in (401, 403, 429, 500):
            opener = Opener(error=HTTPError(ENDPOINTS['gemini'], status, KEY, {}, Trap(KEY.encode())))
            verify = metadata_verifier(approved=True, opener=opener)
            if status in (401, 403):
                self.assertFalse(verify('gemini', KEY)['authenticated'])
            else:
                with self.assertRaisesRegex(CredentialError, '^credential_metadata_unavailable$'):
                    verify('gemini', KEY)
            self.assertEqual(len(opener.calls), 1)

    def test_timeout_and_redirect_fail_without_retry_or_secret_output(self):
        opener = Opener(error=TimeoutError(KEY))
        with self.assertRaisesRegex(CredentialError, '^credential_metadata_unavailable$'):
            metadata_verifier(approved=True, opener=opener)('gemini', KEY)
        self.assertEqual(len(opener.calls), 1)
        with self.assertRaisesRegex(CredentialError, '^credential_metadata_redirect_refused$'):
            NoRedirect().redirect_request(None, None, 302, None, None, 'https://other.example/')

    def test_unknown_provider_and_newline_key_fail_before_network(self):
        opener = Opener()
        for provider, key in [('custom', KEY), ('gemini', KEY + '\nX: injected')]:
            with self.assertRaises(CredentialError):
                metadata_verifier(approved=True, opener=opener)(provider, key)
        self.assertFalse(opener.calls)

    def test_oversized_metadata_is_bounded(self):
        class Large(Opener):
            def open(self, request, **kwargs):
                return Response(b' ' * (MAX_RESPONSE + 1))
        with self.assertRaises(CredentialError):
            metadata_verifier(approved=True, opener=Large())('gemini', KEY)


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
    'Requires POSIX ownership, systemd and /proc credential runtime')
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='.credential-runtime-test-',
            dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.tmp.cleanup)
        self.env = Path(self.tmp.name) / 'provider.env'
        self.env.write_text('GEMINI_API_KEY=' + KEY + '\nTIKHUB_API_KEY=\n')
        self.env.chmod(0o600)
        files = RUNTIME_ENV + ' (ignore_errors=no)\nEnvironmentFiles=' + PROVIDER_ENV_PATH + ' (ignore_errors=no)'
        self.states = {unit: {'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running',
            'MainPID': str(200 + index), 'ExecMainStartTimestampMonotonic': '100',
            'EnvironmentFiles': files} for index, unit in enumerate(SERVICES)}
        self.calls, self.bad_proc, self.same_pid, self.fail = [], False, False, False
        self.adapter = CredentialServices(runner=self.runner, env_path=self.env, owner_uid=os.getuid(),
            proc_reader=self.proc, monotonic=lambda: 10_000_000_000)

    def runner(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        self.assertEqual(argv[0], SYSTEMCTL)
        self.assertNotIn(KEY, repr(argv))
        self.assertNotIn('shell', kwargs)
        self.assertEqual(kwargs['timeout'], 30)
        if self.fail:
            raise subprocess.TimeoutExpired(argv, 30, stderr=KEY)
        action = argv[1]
        if action == 'show':
            return SimpleNamespace(returncode=0, stdout='\n'.join(k + '=' + v for k, v in self.states[argv[2]].items()))
        self.assertIn(action, ('try-restart', 'stop'))
        for unit in argv[2:]:
            self.assertIn(unit, SERVICES)
            item = self.states[unit]
            if action == 'stop':
                item.update(ActiveState='inactive', SubState='dead', MainPID='0')
            elif item['ActiveState'] == 'active' and not self.same_pid:
                item.update(MainPID=str(int(item['MainPID']) + 100), ExecMainStartTimestampMonotonic='10000001')
        return SimpleNamespace(returncode=0, stdout='')

    def proc(self, pid):
        self.assertGreater(pid, 1)
        return b'GEMINI_API_KEY=' + (b'wrong-fixture' if self.bad_proc else KEY.encode()) + b'\0TIKHUB_API_KEY=\0OTHER=ignored\0'

    def inactive(self, unit):
        self.states[unit].update(ActiveState='inactive', SubState='dead', MainPID='0')

    def test_restart_verifies_new_pid_actual_env_and_last_file(self):
        result = self.adapter.restart(SERVICES)
        self.assertTrue(result['verified'])
        self.assertTrue(result['provider_file_loaded'])
        self.assertNotIn(KEY, json.dumps(result))
        self.assertEqual([a for a, _ in self.calls if a[1] == 'try-restart'], [[SYSTEMCTL, 'try-restart', *SERVICES]])

    def test_previously_stopped_service_is_never_started(self):
        self.inactive(SERVICES[1])
        result = self.adapter.restart(SERVICES)
        self.assertTrue(result['verified'])
        self.assertTrue(result['previously_stopped_preserved'])
        self.assertEqual([a for a, _ in self.calls if a[1] == 'try-restart'], [[SYSTEMCTL, 'try-restart', SERVICES[0]]])
        self.assertEqual(self.states[SERVICES[1]]['MainPID'], '0')

    def test_all_stopped_cannot_claim_file_loaded_and_no_start(self):
        for unit in SERVICES:
            self.inactive(unit)
        self.assertFalse(self.adapter.restart(SERVICES)['verified'])
        self.assertFalse(any(a[1] == 'try-restart' for a, _ in self.calls))

    def test_revoke_stops_and_remains_stopped_no_restart(self):
        self.assertTrue(self.adapter.pause('gemini'))
        self.env.write_text('GEMINI_API_KEY=\nTIKHUB_API_KEY=\n')
        result = self.adapter.stopped(SERVICES)
        self.assertTrue(result['verified'])
        self.assertTrue(result['services_stopped'])
        self.assertNotIn('provider_file_loaded', result)
        self.assertFalse(any(a[1] == 'try-restart' for a, _ in self.calls))

    def test_revoke_without_empty_tombstone_does_not_verify(self):
        self.assertTrue(self.adapter.pause('gemini'))
        self.assertFalse(self.adapter.stopped(SERVICES)['verified'])

    def test_wrong_effective_proc_key_and_old_pid_fail_readback(self):
        self.bad_proc = True
        self.assertFalse(self.adapter.restart(SERVICES)['verified'])
        self.bad_proc, self.same_pid = False, True
        self.assertFalse(self.adapter.restart(SERVICES)['verified'])

    def test_wrong_file_order_optional_file_and_extra_file_fail_before_mutation(self):
        for files in [PROVIDER_ENV_PATH + ' (ignore_errors=no)\nEnvironmentFiles=' + RUNTIME_ENV + ' (ignore_errors=no)',
                RUNTIME_ENV + ' (ignore_errors=no)\nEnvironmentFiles=' + PROVIDER_ENV_PATH + ' (ignore_errors=yes)',
                RUNTIME_ENV + ' (ignore_errors=no)\nEnvironmentFiles=' + PROVIDER_ENV_PATH + ' (ignore_errors=no)\nEnvironmentFiles=/tmp/unknown.env (ignore_errors=no)']:
            self.states[SERVICES[0]]['EnvironmentFiles'] = files
            self.assertFalse(self.adapter.restart(SERVICES)['verified'])
        self.assertFalse(any(a[1] == 'try-restart' for a, _ in self.calls))

    def test_real_systemd_multiline_environmentfiles_exact_two_only(self):
        state = self.adapter._show(SERVICES[0])
        self.assertEqual(state['EnvironmentFiles'], [RUNTIME_ENV + ' (ignore_errors=no)',
            PROVIDER_ENV_PATH + ' (ignore_errors=no)'])
        original = self.runner
        def duplicate(argv, **kwargs):
            result = original(argv, **kwargs)
            if argv[1] == 'show':
                result.stdout += '\nMainPID=200'
            return result
        self.adapter.runner = duplicate
        self.assertFalse(self.adapter.restart(SERVICES)['verified'])
        self.assertFalse(any(a[1] == 'try-restart' for a, _ in self.calls))

    def test_unsafe_root_file_and_systemctl_timeout_never_report_applied(self):
        self.env.chmod(0o644)
        self.assertFalse(self.adapter.restart(SERVICES)['verified'])
        self.env.chmod(0o600)
        self.fail = True
        self.assertFalse(self.adapter.pause('gemini'))
        result = self.adapter.restart(SERVICES)
        self.assertFalse(result['verified'])
        self.assertNotIn(KEY, json.dumps(result))

    def test_arbitrary_service_provider_are_closed_before_commands(self):
        self.assertFalse(self.adapter.restart(['/tmp/evil.service'])['verified'])
        self.assertFalse(self.adapter.pause('unknown'))
        self.assertFalse(self.calls)

    def test_duplicate_proc_provider_or_running_after_pause_not_verified(self):
        self.adapter.proc_reader = lambda pid: b'GEMINI_API_KEY=' + KEY.encode() + b'\0GEMINI_API_KEY=' + KEY.encode() + b'\0'
        self.assertFalse(self.adapter.restart(SERVICES)['verified'])
        self.assertTrue(self.adapter.pause('gemini'))
        self.env.write_text('GEMINI_API_KEY=\nTIKHUB_API_KEY=\n')
        self.states[SERVICES[0]].update(ActiveState='active', SubState='running', MainPID='999')
        self.assertFalse(self.adapter.stopped(SERVICES)['verified'])
