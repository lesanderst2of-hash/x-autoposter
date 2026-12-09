import base64
from datetime import UTC, datetime, timedelta
import os
import json
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from xautoposter.central_credentials import (ALGORITHM, LABEL, SERVICES, CredentialError,
    CredentialManager, canonical, decrypt_envelope, digest, iso, validate_envelope, verify_authority, validate_credential_manager_role)

NOW = datetime(2026, 10, 27, tzinfo=UTC)
TASK = '11111111-1111-4111-8111-111111111111'
OP = '22222222-2222-4222-8222-222222222222'
ACTOR = 'owner@example.com'
TOKEN = 'offline-fixture-never-a-real-api-key'


def base(value):
    return base64.urlsafe_b64encode(value).decode().rstrip('=')


class CredentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        # A private file policy must reject world-writable /tmp ancestors.
        cls.fixture_root = Path(tempfile.mkdtemp(prefix='.credential-offline-tests-',
            dir=Path(__file__).resolve().parents[1]))

    @classmethod
    def tearDownClass(cls):
        cls.fixture_root.rmdir()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=self.fixture_root)
        self.directory = Path(self.temp.name)
        self.env = self.directory / 'providers.env'
        self.private = self.directory / 'fixture.pem'
        self.private.write_bytes(self.key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.private.chmod(0o600)
        self.receipts = self.directory / 'receipts'
        self.receipts.mkdir(mode=0o700)
        self.envelope = self.encrypt(TOKEN)
        self.authority = {'task_id': TASK, 'operation_id': OP, 'provider': 'gemini', 'action': 'rotate',
            'actor': ACTOR, 'key_id': 'offline-key', 'envelope_json': canonical(self.envelope),
            'envelope_hash': digest(self.envelope), 'task_kind': 'credential_change',
            'task_status': 'running', 'task_actor': ACTOR, 'task_payload_json': canonical({'request_id': OP}),
            'cancel_requested': 0, 'lease_expires_at': iso(NOW + timedelta(minutes=2)),
            'operation_kind': 'enqueue_task', 'created_at': iso(NOW), 'is_latest_request': True,
            'operation_response_json': canonical({
                'operation_id': OP, 'kind': 'enqueue_task', 'task_id': TASK, 'accepted': True})}
        self.calls = []

    def tearDown(self):
        self.temp.cleanup()

    def encrypt(self, token, context=None):
        context = context or {'operation_id': OP, 'provider': 'gemini', 'action': 'rotate',
            'actor': ACTOR, 'created_at': iso(NOW), 'expires_at': iso(NOW + timedelta(minutes=30))}
        secret, nonce = os.urandom(32), os.urandom(12)
        wrapped = self.key.public_key().encrypt(secret,
            padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=LABEL))
        cipher = AESGCM(secret).encrypt(nonce, canonical({'credential': token}).encode(), canonical(context).encode())
        return {'version': 1, 'algorithm': ALGORITHM, 'key_id': 'offline-key', 'context': context,
            'nonce': base(nonce), 'wrapped_key': base(wrapped), 'ciphertext': base(cipher)}

    def crypto_decrypt(self, envelope):
        # Exercise real RSA/AES on every OS; filesystem authorization has its
        # own unmocked POSIX tests and is not part of this crypto-only fixture.
        with patch('xautoposter.central_credentials._private_file', return_value=self.private.read_bytes()):
            return decrypt_envelope(envelope, private_key_path=self.private)

    def manager(self, **kwargs):
        return CredentialManager(authority_loader=lambda task: self.authority, key_id='offline-key',
            private_key_path=self.private, env_path=self.env, receipts=self.receipts,
            owner_uid=os.getuid(), clock=lambda: NOW, **kwargs)

    def restart(self, services):
        self.calls.append(('restart', services))
        return {'verified': True, 'provider_file_loaded': True, 'services': list(services)}

    def stopped(self, services):
        self.calls.append(('stopped', services))
        return {'verified': True, 'provider_file_saved': True, 'services_stopped': True,
                'services': list(services)}

    def verified(self, provider, value):
        self.calls.append(('verify', provider))
        self.assertEqual(value, TOKEN)
        return {'authenticated': True, 'scope': 'metadata_only'}

    def seed_old(self):
        self.env.write_text('GEMINI_API_KEY=old-fixture-key\nTIKHUB_API_KEY=other-fixture-key\n')
        self.env.chmod(0o600)
        return self.env.read_bytes()

    def test_real_aes_rsa_roundtrip_long_token(self):
        token = 'A' * 4096
        self.assertEqual(self.crypto_decrypt(self.encrypt(token)), token)

    def test_actual_browser_webcrypto_envelope_decrypts_in_python(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('Node is unavailable; Python real AES/RSA roundtrip runs independently')
        number = self.key.public_key().public_numbers().n
        public_key = {'key_id': 'offline-key', 'jwk': {'kty': 'RSA', 'n': base(number.to_bytes(384)),
            'e': 'AQAB', 'alg': 'RSA-OAEP-256', 'key_ops': ['encrypt'], 'ext': True}}
        module = (Path(__file__).resolve().parents[1] / 'cloud-console/central-credentials.mjs').as_uri()
        script = f"""import {{encryptCredential}} from {json.dumps(module)};
import {{webcrypto}} from 'node:crypto';
let data='';for await(const chunk of process.stdin)data+=chunk;
const input=JSON.parse(data);console.log(JSON.stringify(await encryptCredential(input.token,input.options,webcrypto)));"""
        result = subprocess.run([node, '--input-type=module', '-e', script],
            input=json.dumps({'token': TOKEN, 'options': {'public_key': public_key, 'actor': ACTOR,
                'provider': 'gemini', 'operation_id': OP, 'now': NOW.timestamp() * 1000}}),
            text=True, capture_output=True, timeout=15, check=True)
        envelope = json.loads(result.stdout)
        self.assertNotIn(TOKEN, result.stdout)
        validate_envelope(envelope, operation_id=OP, provider='gemini', actor=ACTOR,
            key_id='offline-key', now=NOW)
        self.assertEqual(self.crypto_decrypt(envelope), TOKEN)

    def test_aad_tampering_cannot_decrypt(self):
        self.envelope['context']['provider'] = 'tikhub'
        with self.assertRaisesRegex(CredentialError, 'credential_decryption_failed'):
            self.crypto_decrypt(self.envelope)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_no_verifier_is_pending_without_decrypt_or_write(self):
        old = self.seed_old()
        with patch('xautoposter.central_credentials.decrypt_envelope', side_effect=AssertionError):
            result = self.manager(restart=self.restart).handle(TASK, NOW)
        self.assertEqual(result['status'], 'pending_verification')
        self.assertFalse(result['applied'])
        self.assertEqual(self.env.read_bytes(), old)
        self.assertFalse(self.calls)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_success_atomic_mode600_preserves_other_provider_and_receipt_no_secret(self):
        self.seed_old()
        result = self.manager(verifier=self.verified, restart=self.restart).handle(TASK, NOW)
        self.assertTrue(result['applied'])
        self.assertFalse(result['inference_verified'])
        self.assertIn('TIKHUB_API_KEY=other-fixture-key', self.env.read_text())
        self.assertIn(TOKEN, self.env.read_text())
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(TOKEN, (self.receipts / (TASK + '.json')).read_text())
        self.assertEqual(self.calls, [('verify', 'gemini'), ('restart', SERVICES)])

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_rejected_auth_keeps_previous_file(self):
        old = self.seed_old()
        r = self.manager(verifier=lambda *args: {'authenticated': False, 'scope': 'metadata_only'},
            restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['status'], 'failed')
        self.assertEqual(self.env.read_bytes(), old)
        self.assertFalse(self.calls)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_uncertain_auth_never_echoes_provider_exception_or_writes(self):
        old = self.seed_old()
        def raises(*args):
            raise RuntimeError(TOKEN)
        r = self.manager(verifier=raises, restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['status'], 'uncertain')
        self.assertNotIn(TOKEN, canonical(r))
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_metadata_result_must_be_explicit(self):
        r = self.manager(verifier=lambda *args: {'authenticated': True}, restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['error_code'], 'credential_verification_invalid')
        self.assertFalse(self.env.exists())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_no_restart_handler_cannot_write(self):
        old = self.seed_old()
        r = self.manager(verifier=self.verified).handle(TASK, NOW)
        self.assertEqual(r['error_code'], 'credential_restart_unavailable')
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_restart_failure_restores_previous_key_and_uncertainty(self):
        old = self.seed_old()
        r = self.manager(verifier=self.verified, restart=lambda *args: {'verified': True}).handle(TASK, NOW)
        self.assertEqual(r['status'], 'uncertain')
        self.assertFalse(r['applied'])
        self.assertTrue(r['old_file_restored'])
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_restart_failure_then_old_services_verified_is_failed(self):
        old = self.seed_old()
        sequence = iter([{}, {'verified': True, 'provider_file_loaded': True, 'services': list(SERVICES)}])
        r = self.manager(verifier=self.verified, restart=lambda *args: next(sequence)).handle(TASK, NOW)
        self.assertEqual(r['status'], 'failed')
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_replace_succeeds_then_fsync_error_restores_old_file(self):
        from xautoposter.central_credentials import _atomic
        old = self.seed_old()
        failed = False
        def write(path, raw):
            nonlocal failed
            _atomic(path, raw)
            if Path(path) == self.env and not failed:
                failed = True
                raise OSError('simulated directory fsync failure')
        with patch('xautoposter.central_credentials._atomic', side_effect=write):
            r = self.manager(verifier=self.verified, restart=self.restart).handle(TASK, NOW)
        self.assertFalse(r['applied'])
        self.assertEqual(r['status'], 'failed')
        self.assertTrue(r['old_file_restored'])
        self.assertEqual(self.env.read_bytes(), old)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_repeat_receipt_does_not_probe_or_restart(self):
        m = self.manager(verifier=self.verified, restart=self.restart)
        first = m.handle(TASK, NOW)
        self.assertEqual(first, m.handle(TASK, NOW))
        self.assertEqual(len(self.calls), 2)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_crashed_intent_is_uncertain_not_replayed(self):
        (self.receipts / (TASK + '.json')).write_text(canonical({'task_id': TASK, 'operation_id': OP,
            'status': 'processing', 'applied': False}))
        (self.receipts / (TASK + '.json')).chmod(0o600)
        r = self.manager(verifier=self.verified, restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['status'], 'uncertain')
        self.assertFalse(self.calls)
        self.assertFalse(self.env.exists())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_revocation_pauses_before_file_and_restart(self):
        self.seed_old()
        self.authority.update(action='revoke', key_id=None, envelope_json=None, envelope_hash=None)
        def pause(provider):
            self.assertIn('GEMINI_API_KEY', self.env.read_text())
            self.calls.append(('pause', provider))
            return True
        r = self.manager(pause=pause, restart=self.restart, stopped=self.stopped).handle(TASK, NOW)
        self.assertTrue(r['applied'])
        self.assertEqual(r['authentication'], 'revoked_locally')
        self.assertIn('GEMINI_API_KEY=\n', self.env.read_text())
        self.assertEqual(self.calls[0], ('pause', 'gemini'))
        self.assertTrue(r['services_stopped'])
        self.assertFalse(any(c[0] == 'restart' for c in self.calls))

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_revoke_requires_stopped_readback_and_never_uses_restart(self):
        old = self.seed_old()
        self.authority.update(action='revoke', key_id=None, envelope_json=None, envelope_hash=None)
        r = self.manager(pause=lambda provider: True, restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['error_code'], 'credential_stop_verifier_unavailable')
        self.assertFalse(r['applied'])
        self.assertEqual(self.env.read_bytes(), old)
        self.assertFalse(self.calls)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_revoke_readback_failure_restores_file_but_never_starts_services(self):
        old = self.seed_old()
        self.authority.update(action='revoke', key_id=None, envelope_json=None, envelope_hash=None)
        r = self.manager(pause=lambda provider: True, restart=self.restart,
            stopped=lambda services: {'verified': False}).handle(TASK, NOW)
        self.assertFalse(r['applied'])
        self.assertEqual(r['status'], 'uncertain')
        self.assertTrue(r['old_file_restored'])
        self.assertEqual(self.env.read_bytes(), old)
        self.assertFalse(self.calls)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_rotation_preserves_other_provider_revocation_tombstone(self):
        self.env.write_text('GEMINI_API_KEY=old-fixture-key\nTIKHUB_API_KEY=\n')
        self.env.chmod(0o600)
        result = self.manager(verifier=self.verified, restart=self.restart).handle(TASK, NOW)
        self.assertTrue(result['applied'])
        self.assertIn('TIKHUB_API_KEY=\n', self.env.read_text())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_revocation_without_pause_keeps_previous_file(self):
        old = self.seed_old()
        self.authority.update(action='revoke', key_id=None, envelope_json=None, envelope_hash=None)
        r = self.manager(restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['error_code'], 'credential_pause_unconfirmed')
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_recheck_cancel_after_verified_no_write(self):
        old = self.seed_old()
        def verifier(*args):
            self.authority['cancel_requested'] = 1
            return {'authenticated': True, 'scope': 'metadata_only'}
        r = self.manager(verifier=verifier, restart=self.restart).handle(TASK, NOW)
        self.assertFalse(r['applied'])
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_recheck_actual_clock_expired_lease(self):
        old = self.seed_old()
        times = iter([NOW, NOW + timedelta(minutes=3), NOW + timedelta(minutes=3)])
        m = self.manager(verifier=self.verified, restart=self.restart)
        m.clock = lambda: next(times)
        r = m.handle(TASK, NOW)
        self.assertFalse(r['applied'])
        self.assertEqual(old, self.env.read_bytes())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_concurrent_writes_fail_closed(self):
        m = self.manager()
        with m._single_writer():
            with self.assertRaisesRegex(CredentialError, 'credential_manager_busy'):
                m.handle(TASK, NOW)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_private_key_world_readable_rejected(self):
        self.private.chmod(0o644)
        with self.assertRaisesRegex(CredentialError, 'credential_file_policy'):
            decrypt_envelope(self.envelope, private_key_path=self.private, owner_uid=os.getuid())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_symlink_private_key_rejected(self):
        link = self.directory / 'alias.pem'
        link.symlink_to(self.private)
        with self.assertRaisesRegex(CredentialError, 'credential_file_policy'):
            decrypt_envelope(self.envelope, private_key_path=link, owner_uid=os.getuid())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_unsafe_existing_env_rejected(self):
        self.env.write_text('UNAPPROVED=value\n')
        self.env.chmod(0o600)
        with self.assertRaisesRegex(CredentialError, 'credential_file_policy'):
            self.manager().handle(TASK, NOW)

    def test_authority_binding_refuses_task_actor_payload_receipt_and_hash_mismatch(self):
        cases = [('actor', 'attacker'), ('task_kind', 'diagnostic_snapshot'), ('task_status', 'queued'),
            ('task_payload_json', '{}'), ('operation_response_json', '{}'), ('envelope_hash', '0' * 64),
            ('cancel_requested', 1), ('lease_expires_at', iso(NOW)), ('is_latest_request', False),
            ('created_at', iso(NOW - timedelta(minutes=31)))]
        for k, value in cases:
            with self.subTest(k=k):
                item = {**self.authority, k: value}
                with self.assertRaises(CredentialError):
                    verify_authority(item, TASK, NOW)

    def test_bad_context_and_expiry_rejected(self):
        for field, value in [('actor', 'someoneelse'), ('provider', 'tikhub'), ('operation_id', TASK),
                ('expires_at', iso(NOW))]:
            with self.subTest(field=field):
                e = {**self.envelope, 'context': {**self.envelope['context'], field: value}}
                with self.assertRaises(CredentialError):
                    validate_envelope(e, operation_id=OP, provider='gemini', actor=ACTOR,
                        key_id='offline-key', now=NOW)

    def test_envelope_rejects_plaintext_extra_fields(self):
        for e in [{**self.envelope, 'credential': TOKEN}, {**self.envelope, 'nonce': 'bad'}]:
            with self.assertRaises(CredentialError):
                validate_envelope(e, operation_id=OP, provider='gemini', actor=ACTOR,
                    key_id='offline-key', now=NOW)

    def test_none_key_id_never_becomes_string_none(self):
        with self.assertRaises(CredentialError):
            CredentialManager(authority_loader=lambda _: self.authority, key_id=None)
        envelope = {**self.envelope, 'key_id': None}
        with self.assertRaises(CredentialError):
            validate_envelope(envelope, operation_id=OP, provider='gemini', actor=ACTOR,
                key_id=None, now=NOW)

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'getuid'),
        'Requires POSIX private-file permissions, owner IDs and fcntl manager lock')
    def test_crypto_missing_is_fixed_fail_closed(self):
        with patch('xautoposter.central_credentials._crypto', side_effect=CredentialError('credential_crypto_unavailable')):
            r = self.manager(verifier=self.verified, restart=self.restart).handle(TASK, NOW)
        self.assertEqual(r['error_code'], 'credential_crypto_unavailable')
        self.assertFalse(self.env.exists())

    def test_manager_role_check_only_accepts_single_purpose_restricted_login(self):
        class DB:
            pg = True
            role = {'name': 'fixture-login', 'rolsuper': False, 'rolbypassrls': False,
                'rolcreatedb': False, 'rolcreaterole': False, 'rolreplication': False, 'rolinherit': False}
            manager, other, selected = True, False, False
            def one(self, sql):
                if 'session_user AS name' in sql:
                    return self.role
                if 'AS manager' in sql:
                    return {'manager': self.manager}
                return {'unsafe': self.other}
            def execute(self, sql):
                self.selected = sql == 'SET ROLE xcontrol_credential_manager'
        db = DB()
        validate_credential_manager_role(db)
        self.assertTrue(db.selected)
        for flag in db.role:
            if flag == 'name':
                continue
            with self.subTest(flag=flag):
                changed = DB()
                changed.role = {**db.role, flag: True}
                with self.assertRaises(CredentialError):
                    validate_credential_manager_role(changed)
        for field, value in [('pg', False), ('other', True), ('manager', False)]:
            changed = DB()
            setattr(changed, field, value)
            with self.assertRaises(CredentialError):
                validate_credential_manager_role(changed)

    def test_sql_immutable_operator_mailbox_worker_ciphertext_denied(self):
        sql = (Path(__file__).resolve().parents[1] / 'sql/central-credentials-install.sql').read_text()
        self.assertIn('FOR INSERT TO xcontrol_operator WITH CHECK', sql)
        self.assertIn('FORCE ROW LEVEL SECURITY', sql)
        self.assertNotIn('GRANT SELECT ON central_credential_requests TO xcontrol_worker', sql)
        self.assertNotIn('GRANT UPDATE', sql)
        self.assertNotIn('GRANT DELETE', sql)
        self.assertIn('NOLOGIN NOSUPERUSER', sql)
