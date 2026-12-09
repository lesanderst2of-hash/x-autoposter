"""Encrypted owner-only provider mailbox and separately privileged application.

Only the root maintenance manager decrypts. Browser/Worker/task receipts contain
no provider credential plaintext. Default verification is pending, not success.
No constructor creates production files, keys, schema or network requests.
"""
from datetime import UTC, datetime, timedelta
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid

PROVIDERS = {'tikhub': 'TIKHUB_API_KEY', 'gemini': 'GEMINI_API_KEY'}
ALGORITHM = 'RSA-OAEP-256+A256GCM'
LABEL = b'x-central-provider-credentials-v1'
PRIVATE_KEY_PATH = '/etc/xautoposter/credential-manager-private.pem'
PROVIDER_ENV_PATH = '/etc/xautoposter/central-provider.env'
RECEIPT_DIRECTORY = '/var/lib/xautoposter-manager/credential-receipts'
SERVICES = ('x-central-worker.service', 'x-central-publisher.service')
KEY_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
TOKEN = re.compile(r'[A-Za-z0-9._~+/=-]{8,4096}')


class CredentialError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z', value):
        raise CredentialError('credential_context_invalid')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise CredentialError('credential_context_invalid') from None
    return result


def iso(now):
    return now.astimezone(UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def identifier(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise CredentialError('credential_authority_invalid') from None
    return value


def unbase(value, minimum, maximum):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value) or len(value) > maximum * 2:
        raise CredentialError('credential_envelope_invalid')
    try:
        raw = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
        if not minimum <= len(raw) <= maximum or base64.urlsafe_b64encode(raw).decode().rstrip('=') != value:
            raise ValueError
        return raw
    except (ValueError, OverflowError):
        raise CredentialError('credential_envelope_invalid') from None


def validate_envelope(envelope, *, operation_id, provider, actor, key_id, now, check_age=True):
    if (not isinstance(envelope, dict) or set(envelope) != {'version', 'algorithm', 'key_id',
            'context', 'nonce', 'wrapped_key', 'ciphertext'} or type(envelope['version']) is not int
            or envelope['version'] != 1 or envelope['algorithm'] != ALGORITHM
            or envelope['key_id'] != key_id or not isinstance(key_id, str) or not KEY_ID.fullmatch(key_id)):
        raise CredentialError('credential_envelope_invalid')
    context = envelope['context']
    if (not isinstance(context, dict) or set(context) != {'operation_id', 'provider', 'action',
            'actor', 'created_at', 'expires_at'} or context.get('operation_id') != operation_id
            or context.get('provider') != provider or context.get('actor') != actor
            or context.get('action') != 'rotate'):
        raise CredentialError('credential_context_invalid')
    created, expires = timestamp(context['created_at']), timestamp(context['expires_at'])
    if not timedelta(seconds=1) <= expires - created <= timedelta(minutes=30):
        raise CredentialError('credential_context_invalid')
    if check_age and (now < created - timedelta(minutes=5) or now >= expires):
        raise CredentialError('credential_request_expired')
    unbase(envelope['nonce'], 12, 12)
    unbase(envelope['wrapped_key'], 384, 512)
    unbase(envelope['ciphertext'], 24, 8192)
    if len(canonical(envelope).encode()) > 16384:
        raise CredentialError('credential_envelope_invalid')
    return envelope


def _crypto():
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return hashes, serialization, padding, rsa, AESGCM
    except ImportError:
        raise CredentialError('credential_crypto_unavailable') from None


def _private_file(path, *, owner_uid=0, missing=False):
    path = Path(path)
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise CredentialError('credential_file_policy')
    for p in (path.parent, *path.parent.parents):
        info = p.stat()
        if info.st_mode & 0o022 or info.st_uid not in (0, owner_uid):
            raise CredentialError('credential_file_policy')
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        if missing:
            return None
        raise CredentialError('credential_file_policy') from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != owner_uid or info.st_size > 32768:
            raise CredentialError('credential_file_policy')
        return os.read(descriptor, 32769)
    finally:
        os.close(descriptor)


def decrypt_envelope(envelope, *, private_key_path=PRIVATE_KEY_PATH, owner_uid=0):
    hashes, serialization, padding, rsa, AESGCM = _crypto()
    try:
        key = serialization.load_pem_private_key(_private_file(private_key_path, owner_uid=owner_uid), password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or not 3072 <= key.key_size <= 4096 or key.public_key().public_numbers().e != 65537:
            raise CredentialError('credential_key_invalid')
        wrapped = unbase(envelope['wrapped_key'], key.key_size // 8, key.key_size // 8)
        secret = key.decrypt(wrapped, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=LABEL))
        if len(secret) != 32:
            raise CredentialError('credential_decryption_failed')
        clear = AESGCM(secret).decrypt(unbase(envelope['nonce'], 12, 12),
            unbase(envelope['ciphertext'], 24, 8192), canonical(envelope['context']).encode())
        value = json.loads(clear)
        if (not isinstance(value, dict) or set(value) != {'credential'}
                or not isinstance(value['credential'], str) or not TOKEN.fullmatch(value['credential'])):
            raise CredentialError('credential_value_invalid')
        return value['credential']
    except CredentialError:
        raise
    except Exception:
        raise CredentialError('credential_decryption_failed') from None


def _atomic(path, raw):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix='.credential-', dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if Path(temporary).read_bytes() != raw:
            raise CredentialError('credential_write_failed')
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()


def _read_env(raw):
    if raw is None:
        return {}
    try:
        result = {}
        for line in raw.decode('ascii').splitlines():
            if not line:
                continue
            name, value = line.split('=', 1)
            if name not in PROVIDERS.values() or name in result or value != '' and not TOKEN.fullmatch(value):
                raise ValueError
            result[name] = value
        return result
    except (ValueError, UnicodeError):
        raise CredentialError('credential_file_policy') from None


def validate_credential_manager_role(db):
    """The private-key process uses a separate, single-purpose restricted LOGIN."""
    if not db.pg:
        raise CredentialError('credential_database_role_invalid')
    try:
        role = db.one("SELECT session_user AS name,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication,rolinherit FROM pg_roles WHERE rolname=session_user")
        membership = db.one("SELECT pg_has_role(session_user,'xcontrol_credential_manager','MEMBER') AS manager")
        other = db.one("SELECT EXISTS(SELECT 1 FROM pg_roles r WHERE pg_has_role(session_user,r.oid,'MEMBER') AND (r.rolname NOT IN (session_user,'xcontrol_credential_manager') OR r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication)) AS unsafe")
        authority = db.one("WITH targets AS (SELECT oid FROM pg_roles WHERE rolname IN (session_user,'xcontrol_credential_manager'))\nSELECT EXISTS(SELECT 1 FROM pg_database d JOIN targets t ON d.datdba=t.oid)\n OR EXISTS(SELECT 1 FROM pg_namespace n CROSS JOIN targets t WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND (n.nspowner=t.oid OR has_schema_privilege(t.oid,n.oid,'CREATE')))\n OR EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN targets t WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND (c.relowner=t.oid\n OR (c.relkind IN ('r','p','v','m','f') AND (has_table_privilege(t.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege(t.oid,c.oid,'INSERT,UPDATE,REFERENCES')))\n OR (c.relkind='S' AND has_sequence_privilege(t.oid,c.oid,'USAGE,UPDATE')))) AS unsafe")
        if (not role or not membership or not membership['manager'] or not other or other['unsafe']
                or not authority or authority['unsafe']
                or any(role[k] for k in ('rolsuper', 'rolbypassrls', 'rolcreatedb', 'rolcreaterole', 'rolreplication', 'rolinherit'))):
            raise CredentialError('credential_database_role_invalid')
        db.execute('SET ROLE xcontrol_credential_manager')
    except Exception:
        raise CredentialError('credential_database_role_invalid') from None


def load_authority(db, task_id):
    """The manager's own restricted DB connection calls this, never worker data."""
    identifier(task_id)
    prefix = 'xcontrol.' if db.pg else ''
    row = db.one(f'SELECT r.*,t.kind AS task_kind,t.status AS task_status,t.actor AS task_actor,'
        't.payload_json AS task_payload_json,t.cancel_requested,t.lease_expires_at,'
        'o.kind AS operation_kind,o.response_json AS operation_response_json,'
        f'(NOT EXISTS(SELECT 1 FROM {prefix}central_credential_requests newer WHERE newer.provider=r.provider '
        'AND newer.task_id<>r.task_id AND newer.created_at>=r.created_at)) AS is_latest_request '
        f'FROM {prefix}central_credential_requests r JOIN {prefix}central_tasks t ON t.id=r.task_id '
        f'JOIN {prefix}central_operations o ON o.id=r.operation_id WHERE r.task_id=?', (task_id,))
    return dict(row) if row else None


def verify_authority(value, task_id, now):
    if (not isinstance(value, dict) or value.get('task_id') != task_id
            or value.get('task_kind') != 'credential_change' or value.get('task_status') != 'running'
            or value.get('actor') != value.get('task_actor') or value.get('cancel_requested') not in (0, False)
            or value.get('provider') not in PROVIDERS or value.get('action') not in ('rotate', 'revoke')
            or value.get('operation_kind') != 'enqueue_task' or value.get('is_latest_request') not in (1, True)
            or not isinstance(value.get('actor'), str) or not re.fullmatch(r'[A-Za-z0-9@._:+-]{1,128}', value['actor'])):
        raise CredentialError('credential_authority_invalid')
    identifier(value.get('operation_id'))
    created = timestamp(value.get('created_at'))
    if now < created - timedelta(minutes=5) or now >= created + timedelta(minutes=30):
        raise CredentialError('credential_request_expired')
    try:
        payload, response = json.loads(value['task_payload_json']), json.loads(value['operation_response_json'])
        if (not isinstance(response, dict) or payload != {'request_id': value['operation_id']} or response.get('operation_id') != value['operation_id']
                or response.get('task_id') != task_id or response.get('kind') != 'enqueue_task'
                or response.get('accepted') is not True or timestamp(value['lease_expires_at']) <= now):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise CredentialError('credential_authority_invalid') from None
    if value['action'] == 'rotate':
        try:
            envelope = json.loads(value['envelope_json'])
        except (ValueError, TypeError, KeyError):
            raise CredentialError('credential_envelope_invalid') from None
        validate_envelope(envelope, operation_id=value['operation_id'], provider=value['provider'],
            actor=value['actor'], key_id=value['key_id'], now=now)
        if digest(envelope) != value['envelope_hash']:
            raise CredentialError('credential_authority_invalid')
    elif any(value.get(k) is not None for k in ('envelope_json', 'envelope_hash', 'key_id')):
        raise CredentialError('credential_authority_invalid')
    return value


class CredentialManager:
    def __init__(self, *, authority_loader, key_id, verifier=None, restart=None, pause=None, stopped=None,
                 private_key_path=PRIVATE_KEY_PATH, env_path=PROVIDER_ENV_PATH,
                 receipts=RECEIPT_DIRECTORY, owner_uid=0, clock=None):
        if not callable(authority_loader) or not isinstance(key_id, str) or not KEY_ID.fullmatch(key_id):
            raise CredentialError('credential_manager_unavailable')
        self.loader, self.key_id, self.verifier = authority_loader, key_id, verifier
        self.restart, self.pause, self.stopped = restart, pause, stopped
        self.key_path, self.env_path = Path(private_key_path), Path(env_path)
        self.receipts, self.owner_uid, self.clock = Path(receipts), owner_uid, clock

    def _receipt_path(self, task_id):
        if not self.receipts.is_dir() or self.receipts.is_symlink() or self.receipts.stat().st_uid != self.owner_uid or self.receipts.stat().st_mode & 0o077:
            raise CredentialError('credential_file_policy')
        _private_file(self.receipts / '.policy-check', owner_uid=self.owner_uid, missing=True)
        return self.receipts / (task_id + '.json')

    def _load(self, task_id, now):
        return verify_authority(self.loader(task_id), task_id, now)

    def _restarted(self):
        if not callable(self.restart):
            return False
        try:
            result = self.restart(SERVICES)
            return (isinstance(result, dict) and result.get('verified') is True
                and result.get('provider_file_loaded') is True
                and result.get('services') == list(SERVICES))
        except Exception:
            return False

    def _stopped(self):
        if not callable(self.stopped):
            return False
        try:
            result = self.stopped(SERVICES)
            return (isinstance(result, dict) and result.get('verified') is True
                and result.get('provider_file_saved') is True and result.get('services_stopped') is True
                and result.get('services') == list(SERVICES))
        except Exception:
            return False

    def _rollback(self, old_raw, result, action):
        try:
            _atomic(self.env_path, old_raw if old_raw is not None else b'')
            result.update(old_file_restored=True, old_services_verified=self._stopped() if action == 'revoke' else self._restarted())
            result['status'] = 'failed' if result['old_services_verified'] else 'uncertain'
        except Exception:
            result.update(status='uncertain', error_code='credential_restore_unknown')

    @contextmanager
    def _single_writer(self):
        # The manager runs several independent commands; credential writes serialize.
        import fcntl
        self._receipt_path('00000000-0000-0000-0000-000000000000')
        path = self.receipts / '.write-lock'
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != self.owner_uid:
                raise CredentialError('credential_file_policy')
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CredentialError('credential_manager_busy') from None
            yield
        finally:
            os.close(descriptor)

    def handle(self, task_id, now):
        """Only a task id crosses the Unix socket; no arbitrary path/provider/shell."""
        identifier(task_id)
        started = time.monotonic()
        current = self.clock or (lambda: now + timedelta(seconds=time.monotonic() - started))
        with self._single_writer():
            return self._handle(task_id, current)

    def _handle(self, task_id, current):
        now = current()
        authority = self._load(task_id, now)
        path = self._receipt_path(task_id)
        previous = _private_file(path, owner_uid=self.owner_uid, missing=True)
        if previous is not None:
            try:
                value = json.loads(previous)
                if value.get('task_id') != task_id or value.get('operation_id') != authority['operation_id']:
                    raise ValueError
                if value.get('status') in ('processing', 'restart_pending', 'stop_readback_pending'):
                    value.update(status='uncertain', applied=False, error_code='credential_change_unknown')
                    _atomic(path, canonical(value).encode())
                return value  # Never replay a verification, file write or restart.
            except (ValueError, TypeError):
                raise CredentialError('credential_receipt_invalid') from None
        result = {'task_id': task_id, 'operation_id': authority['operation_id'],
                  'provider': authority['provider'], 'action': authority['action'], 'applied': False,
                  'status': 'processing', 'authentication': 'unknown', 'inference_verified': False,
                  'scope': 'metadata_only', 'billing_ready': False, 'cost_status': 'unknown',
                  'observed_at': iso(now), 'error_code': None}
        _atomic(path, canonical(result).encode())
        old_raw = _private_file(self.env_path, owner_uid=self.owner_uid, missing=True)
        values = _read_env(old_raw)
        write_attempted = False
        try:
            if authority['action'] == 'rotate':
                if not callable(self.verifier):
                    result.update(status='pending_verification', error_code='credential_verification_not_approved')
                    _atomic(path, canonical(result).encode())
                    return result
                if authority['key_id'] != self.key_id:
                    raise CredentialError('credential_key_invalid')
                clear = decrypt_envelope(json.loads(authority['envelope_json']), private_key_path=self.key_path, owner_uid=self.owner_uid)
                try:
                    verified = self.verifier(authority['provider'], clear)
                except Exception:
                    result.update(status='uncertain', error_code='credential_verification_unknown')
                    _atomic(path, canonical(result).encode())
                    return result
                if (not isinstance(verified, dict) or verified.get('scope') != 'metadata_only'
                        or type(verified.get('authenticated')) is not bool):
                    raise CredentialError('credential_verification_invalid')
                if not verified['authenticated']:
                    result.update(status='failed', authentication='rejected', error_code='credential_authentication_failed')
                    _atomic(path, canonical(result).encode())
                    return result
                result['authentication'] = 'metadata_authenticated'
                values[PROVIDERS[authority['provider']]] = clear
                del clear
            else:
                if not callable(self.pause) or self.pause(authority['provider']) is not True:
                    raise CredentialError('credential_pause_unconfirmed')
                # A later EnvironmentFile must override any older file with an empty value.
                values[PROVIDERS[authority['provider']]] = ''
                result['authentication'] = 'revoked_locally'
            if authority['action'] == 'revoke':
                if not callable(self.stopped):
                    raise CredentialError('credential_stop_verifier_unavailable')
            elif not callable(self.restart):
                raise CredentialError('credential_restart_unavailable')
            self._load(task_id, current())  # Recheck live lease, expiry and owner cancellation.
            raw = ''.join(k + '=' + v + '\n' for k, v in sorted(values.items())).encode('ascii')
            write_attempted = True
            _atomic(self.env_path, raw)
            revoked = authority['action'] == 'revoke'
            result.update(status='stop_readback_pending' if revoked else 'restart_pending')
            _atomic(path, canonical(result).encode())
            if not (self._stopped() if revoked else self._restarted()):
                result['error_code'] = 'credential_stop_unconfirmed' if revoked else 'credential_restart_unconfirmed'
                self._rollback(old_raw, result, authority['action'])
            else:
                result.update(status='applied', applied=True, services_verified=True)
                if revoked:
                    result['services_stopped'] = True
        except CredentialError as error:
            result.update(status='failed', error_code=error.code)
            if write_attempted:
                self._rollback(old_raw, result, authority['action'])
        except Exception:
            result.update(status='uncertain', error_code='credential_change_unknown')
            if write_attempted:
                self._rollback(old_raw, result, authority['action'])
        result['observed_at'] = iso(current())
        _atomic(path, canonical(result).encode())
        return result
