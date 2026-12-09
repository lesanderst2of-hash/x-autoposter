"""Explicit root-only credential adapters; no network or command in constructors.

CENTRAL_CREDENTIAL_METADATA_PROBE_APPROVED=true authorizes exactly one metadata
GET per owner credential task, with no retries/paging/inference. TikHub metadata
pricing is not documented as free. This flag must be an explicit installation
choice, not supplied by a task payload. Receipts never expose response bodies.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from .central_credentials import (CredentialError, PROVIDER_ENV_PATH, PROVIDERS, SERVICES,
    TOKEN, _private_file, _read_env)

ENDPOINTS = {
    'tikhub': 'https://api.tikhub.io/api/v1/tikhub/user/get_user_info',
    'gemini': 'https://generativelanguage.googleapis.com/v1beta/models?pageSize=1',
}
TIMEOUT = 8
MAX_RESPONSE = 65536
SYSTEMCTL = '/usr/bin/systemctl'
RUNTIME_ENV = '/etc/xautoposter/central-runtime.env'
PROPERTIES = 'LoadState,ActiveState,SubState,MainPID,ExecMainStartTimestampMonotonic,EnvironmentFiles'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise CredentialError('credential_metadata_redirect_refused')


def metadata_verifier(*, approved=False, opener=None):
    if approved is not True:
        return None
    transport = opener or build_opener(ProxyHandler({}), NoRedirect())
    def verify(provider, credential):
        if provider not in ENDPOINTS or not isinstance(credential, str) or not TOKEN.fullmatch(credential):
            raise CredentialError('credential_metadata_input_invalid')
        headers = {'Accept': 'application/json', 'User-Agent': 'x-central-credential-metadata/1'}
        headers['Authorization' if provider == 'tikhub' else 'x-goog-api-key'] = ('Bearer ' if provider == 'tikhub' else '') + credential
        request = Request(ENDPOINTS[provider], headers=headers, method='GET')
        try:
            with transport.open(request, timeout=TIMEOUT) as response:
                if response.status != 200:
                    raise CredentialError('credential_metadata_unavailable')
                length = response.headers.get('Content-Length')
                if length is not None and (not length.isdigit() or int(length) > MAX_RESPONSE):
                    raise CredentialError('credential_metadata_invalid')
                started = time.monotonic()
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE or time.monotonic() - started > TIMEOUT:
                    raise CredentialError('credential_metadata_invalid')
                value = json.loads(raw)
        except HTTPError as error:
            status = error.code
            error.close()  # Never read or echo the provider error body.
            if status in (401, 403):
                return {'authenticated': False, 'scope': 'metadata_only', 'inference_verified': False, 'billing_ready': False, 'cost_status': 'unknown'}
            raise CredentialError('credential_metadata_unavailable') from None
        except CredentialError:
            raise
        except Exception:
            raise CredentialError('credential_metadata_unavailable') from None
        if not isinstance(value, dict) or 'error' in value:
            raise CredentialError('credential_metadata_invalid')
        if provider == 'tikhub':
            user = value.get('user_data')
            if value.get('code') != 200 or not isinstance(value.get('api_key_data'), dict) or not isinstance(user, dict):
                raise CredentialError('credential_metadata_invalid')
            authenticated = user.get('is_active') is True and user.get('account_disabled') is False
        else:
            if not isinstance(value.get('models'), list):
                raise CredentialError('credential_metadata_invalid')
            authenticated = True
        return {'authenticated': authenticated, 'scope': 'metadata_only', 'inference_verified': False,
                'billing_ready': False, 'cost_status': 'unknown'}
    return verify


class CredentialServices:
    """Fixed units/paths only. Tests inject fake command and proc readers."""
    def __init__(self, *, runner=subprocess.run, env_path=PROVIDER_ENV_PATH, owner_uid=0,
                 proc_reader=None, monotonic=time.monotonic_ns):
        self.runner, self.env_path, self.owner_uid = runner, Path(env_path), owner_uid
        self.proc_reader, self.monotonic, self.revoking = proc_reader or self._proc, monotonic, None

    def _run(self, *arguments):
        result = self.runner([SYSTEMCTL, *arguments], capture_output=True, timeout=30, check=False,
            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C', 'LC_ALL': 'C'})
        if result.returncode != 0:
            raise CredentialError('credential_service_unconfirmed')
        output = result.stdout
        if isinstance(output, bytes):
            output = output.decode('utf-8', errors='strict')
        if not isinstance(output, str) or len(output) > 16384:
            raise CredentialError('credential_service_unconfirmed')
        return output

    def _show(self, service):
        if service not in SERVICES:
            raise CredentialError('credential_service_unconfirmed')
        raw = self._run('show', service, '--property=' + PROPERTIES, '--no-pager')
        pairs = raw.strip().splitlines()
        result = {}
        files = []
        for line in pairs:
            key, separator, value = line.partition('=')
            if not separator or key not in PROPERTIES.split(','):
                raise CredentialError('credential_service_unconfirmed')
            if key == 'EnvironmentFiles':
                files.append(value)
                result[key] = files
            elif key in result:
                raise CredentialError('credential_service_unconfirmed')
            else:
                result[key] = value
        if set(result) != set(PROPERTIES.split(',')) or result['LoadState'] != 'loaded':
            raise CredentialError('credential_service_unconfirmed')
        # The installation uses exactly these two required EnvironmentFiles.
        expected = [RUNTIME_ENV + ' (ignore_errors=no)', PROVIDER_ENV_PATH + ' (ignore_errors=no)']
        if result['EnvironmentFiles'] != expected:
            raise CredentialError('credential_provider_file_not_last')
        for key in ('MainPID', 'ExecMainStartTimestampMonotonic'):
            if not re.fullmatch(r'0|[1-9][0-9]{0,19}', result[key]):
                raise CredentialError('credential_service_unconfirmed')
            result[key] = int(result[key])
        return result

    @staticmethod
    def _proc(pid):
        if type(pid) is not int or not 1 < pid < 2147483647:
            raise CredentialError('credential_process_unconfirmed')
        descriptor = os.open('/proc/' + str(pid) + '/environ', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            raw = os.read(descriptor, 131073)
        finally:
            os.close(descriptor)
        if len(raw) > 131072:
            raise CredentialError('credential_process_unconfirmed')
        return raw

    def _expected(self):
        return _read_env(_private_file(self.env_path, owner_uid=self.owner_uid))

    def _matches(self, pid, expected):
        raw = self.proc_reader(pid)
        if not isinstance(raw, bytes) or len(raw) > 131072:
            return False
        values = {}
        for item in raw.split(b'\0'):
            key, separator, value = item.partition(b'=')
            if key in (b'TIKHUB_API_KEY', b'GEMINI_API_KEY'):
                if not separator or key in values:
                    return False
                values[key] = value
        return all(values.get(name.encode(), b'') == expected.get(name, '').encode('ascii') for name in PROVIDERS.values())

    @staticmethod
    def _inactive(state):
        return state['ActiveState'] == 'inactive' and state['SubState'] == 'dead' and state['MainPID'] == 0

    @staticmethod
    def _active(state):
        return state['ActiveState'] == 'active' and state['SubState'] == 'running' and state['MainPID'] > 1

    def pause(self, provider):
        if provider not in PROVIDERS:
            return False
        try:
            for service in SERVICES:
                self._show(service)
            self._run('stop', *SERVICES)
            if not all(self._inactive(self._show(service)) for service in SERVICES):
                return False
            self.revoking = provider
            return True
        except Exception:
            return False

    def stopped(self, services):
        try:
            if tuple(services) != SERVICES or self.revoking not in PROVIDERS:
                return {'verified': False}
            expected = self._expected()
            verified = (expected.get(PROVIDERS[self.revoking]) == ''
                and all(self._inactive(self._show(service)) for service in SERVICES))
            return {'verified': verified, 'provider_file_saved': verified,
                    'services_stopped': verified, 'services': list(SERVICES)}
        except Exception:
            return {'verified': False}

    def restart(self, services):
        try:
            if tuple(services) != SERVICES:
                return {'verified': False}
            expected = self._expected()
            before = {unit: self._show(unit) for unit in SERVICES}
            if not all(self._active(state) or self._inactive(state) for state in before.values()):
                return {'verified': False}
            active = [unit for unit, state in before.items() if self._active(state)]
            if not active:
                return {'verified': False}  # No process can prove that the new file was loaded.
            started = self.monotonic() // 1000
            self._run('try-restart', *active)  # Never activates a previously stopped lane.
            for unit in SERVICES:
                after = self._show(unit)
                if unit not in active:
                    if not self._inactive(after):
                        return {'verified': False}
                    continue
                if (not self._active(after) or after['MainPID'] == before[unit]['MainPID']
                        or after['ExecMainStartTimestampMonotonic'] <= before[unit]['ExecMainStartTimestampMonotonic']
                        or after['ExecMainStartTimestampMonotonic'] < started
                        or not self._matches(after['MainPID'], expected)):
                    return {'verified': False}
                if self._show(unit) != after:
                    return {'verified': False}  # PID/configuration changed while reading /proc.
            return {'verified': True, 'provider_file_loaded': True, 'services': list(SERVICES),
                    'previously_stopped_preserved': True}
        except Exception:
            return {'verified': False}


def build_credential_callbacks(environ, *, runner=subprocess.run, opener=None, **service_options):
    if environ.get('CENTRAL_CREDENTIALS_ENABLED') != 'true':
        return {'verifier': None, 'restart': None, 'pause': None, 'stopped': None}
    services = CredentialServices(runner=runner, **service_options)
    return {'verifier': metadata_verifier(approved=environ.get('CENTRAL_CREDENTIAL_METADATA_PROBE_APPROVED') == 'true', opener=opener),
            'restart': services.restart, 'pause': services.pause, 'stopped': services.stopped}
