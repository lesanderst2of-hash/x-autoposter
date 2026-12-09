"""Reviewed, two-stage private LOGIN bootstrap. Rendering performs no DB access.

Passwords are random ASCII generated inside PostgreSQL. Only SCRAM verifiers
enter role DDL; only OpenPGP ciphertext leaves the DB. Reception writes new
root-private staging fragments and never activates a service or calls a provider.
"""

import argparse
import base64
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

GPG = '/usr/bin/gpg'
SCHEMAS = ('xautoposter', 'xstudio', 'xcontrol')
APPLICATION_ROLES = {
    'xcentral_console_login': ('xcontrol_reader', 'xcontrol_operator'),
    'xcentral_worker_login': ('xcontrol_worker',),
    'xcentral_manager_login': ('xcontrol_manager',),
    'xcentral_credentials_login': ('xcontrol_credential_manager',),
    'xcentral_release_login': ('xcontrol_release_observer',),
}
BACKUP_ROLE = 'xcentral_backup_login'
FRAGMENTS = {
    BACKUP_ROLE: ('backup.database.env', 'CENTRAL_BACKUP_DATABASE_URL'),
    'xcentral_console_login': ('console.database.env', 'CENTRAL_CONSOLE_DATABASE_URL'),
    'xcentral_worker_login': ('worker.database.env', 'CENTRAL_WORKER_DATABASE_URL'),
    'xcentral_manager_login': ('manager-control.database.env', 'CENTRAL_MANAGER_CONTROL_DATABASE_URL'),
    'xcentral_credentials_login': ('manager-credentials.database.env', 'CENTRAL_MANAGER_CREDENTIAL_DATABASE_URL'),
    'xcentral_release_login': ('manager-release.database.env', 'CENTRAL_RELEASE_OBSERVER_DATABASE_URL'),
}


class BootstrapError(ValueError):
    pass


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def identifier(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise BootstrapError('invalid_bootstrap_id') from None
    return value


def fingerprint(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-F0-9]{40}', value):
        raise BootstrapError('invalid_key_fingerprint')
    return value


def project(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9]{20}', value):
        raise BootstrapError('invalid_project_reference')
    return value


def roles(stage):
    if stage not in ('backup', 'application'):
        raise BootstrapError('invalid_bootstrap_stage')
    return (BACKUP_ROLE,) if stage == 'backup' else tuple(APPLICATION_ROLES)


def sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


SCRAM_SQL = r'''
CREATE FUNCTION pg_temp.central_bootstrap_scram(p_password TEXT,p_salt BYTEA,p_iterations INTEGER)
RETURNS TEXT LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,extensions AS $scram$
DECLARE u BYTEA; salted BYTEA; client_key BYTEA; stored_key BYTEA; server_key BYTEA; i INTEGER; j INTEGER;
BEGIN
 IF p_iterations<>4096 OR octet_length(p_salt)<>16 OR p_password IS NULL
    OR p_password!~'^[ -~]{1,128}$' THEN RAISE EXCEPTION 'invalid_scram_input'; END IF;
 u:=extensions.hmac(p_salt||decode('00000001','hex'),convert_to(p_password,'UTF8'),'sha256');
 salted:=u;
 FOR j IN 2..p_iterations LOOP
  u:=extensions.hmac(u,convert_to(p_password,'UTF8'),'sha256');
  FOR i IN 0..31 LOOP salted:=set_byte(salted,i,get_byte(salted,i)#get_byte(u,i)); END LOOP;
 END LOOP;
 client_key:=extensions.hmac(convert_to('Client Key','UTF8'),salted,'sha256');
 stored_key:=extensions.digest(client_key,'sha256');
 server_key:=extensions.hmac(convert_to('Server Key','UTF8'),salted,'sha256');
 RETURN 'SCRAM-SHA-256$4096:'||replace(encode(p_salt,'base64'),E'\n','')||'$'
  ||replace(encode(stored_key,'base64'),E'\n','')||':'||replace(encode(server_key,'base64'),E'\n','');
END $scram$;
REVOKE ALL ON FUNCTION pg_temp.central_bootstrap_scram(TEXT,BYTEA,INTEGER) FROM PUBLIC;
'''


def scram_fixture(password, salt, iterations=4096):
    """Independent Python reference used only by offline native-PG verification."""
    import hmac
    salted = hashlib.pbkdf2_hmac('sha256', password.encode('ascii'), salt, iterations)
    client = hmac.digest(salted, b'Client Key', 'sha256')
    stored = hashlib.sha256(client).digest()
    server = hmac.digest(salted, b'Server Key', 'sha256')
    def b64(value):
        return base64.b64encode(value).decode('ascii')
    return f'SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored)}:{b64(server)}'


def generate_sql(*, stage, public_key, bootstrap_id, project_ref, key_fingerprint, expires_at, now=None):
    """Public-key-only SQL source: no credentials or arbitrary role/path inputs."""
    names = roles(stage)
    identifier(bootstrap_id)
    project(project_ref)
    fingerprint(key_fingerprint)
    now = now or datetime.now(UTC)
    if (not isinstance(now, datetime) or now.tzinfo is None
            or not isinstance(expires_at, datetime) or expires_at.tzinfo is None
            or not timedelta(0) < expires_at - now <= timedelta(hours=1)):
        raise BootstrapError('invalid_bootstrap_expiry')
    if (not isinstance(public_key, str) or len(public_key.encode()) > 16384
            or not re.fullmatch(r'-----BEGIN PGP PUBLIC KEY BLOCK-----\r?\n\r?\n'
                                r'(?:[A-Za-z0-9+/]{1,76}={0,2}\r?\n)+'
                                r'(?:=[A-Za-z0-9+/]{4}\r?\n)?'
                                r'-----END PGP PUBLIC KEY BLOCK-----\s*', public_key)):
        raise BootstrapError('invalid_public_key')
    role_list = ','.join(sql_literal(name) for name in names)
    membership = []
    if stage == 'application':
        for name, groups in APPLICATION_ROLES.items():
            membership.extend(f' GRANT {group} TO {name};' for group in groups)
    else:
        membership.append(''' FOR item IN SELECT nspname FROM pg_namespace WHERE nspname IN ('xautoposter','xstudio','xcontrol') LOOP
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO xcentral_backup_login',item.nspname);
  EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO xcentral_backup_login',item.nspname);
  EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO xcentral_backup_login',item.nspname);
 END LOOP;
 ALTER ROLE xcentral_backup_login SET default_transaction_read_only=on;
 -- SELECT ACL plus BYPASSRLS must not accidentally acquire PUBLIC app writes.
 IF EXISTS(SELECT FROM pg_namespace n WHERE n.nspname IN ('xautoposter','xstudio','xcontrol')
    AND has_schema_privilege('xcentral_backup_login',n.oid,'CREATE'))
 OR EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname IN ('xautoposter','xstudio','xcontrol') AND c.relkind IN ('r','p','v','m','f')
   AND (has_table_privilege('xcentral_backup_login',c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR has_any_column_privilege('xcentral_backup_login',c.oid,'INSERT,UPDATE,REFERENCES')))
 OR EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname IN ('xautoposter','xstudio','xcontrol') AND c.relkind='S'
   AND CASE WHEN c.relkind='S' THEN has_sequence_privilege('xcentral_backup_login',c.oid,'USAGE,UPDATE') ELSE FALSE END) THEN
  RAISE EXCEPTION 'backup_effective_write_privilege_requires_review';
 END IF;''')
    required = ','.join(sql_literal(group) for groups in APPLICATION_ROLES.values() for group in groups)
    preconditions = """ IF to_regnamespace('xautoposter') IS NULL OR to_regnamespace('xstudio') IS NULL THEN
  RAISE EXCEPTION 'existing_application_schema_required'; END IF;"""
    if stage == 'application':
        preconditions += f'''
 IF (SELECT count(*) FROM pg_roles WHERE rolname IN ({required}))<>{len(set(group for groups in APPLICATION_ROLES.values() for group in groups))} THEN
  RAISE EXCEPTION 'central_role_installation_required'; END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname IN ({required})
    AND (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN
  RAISE EXCEPTION 'central_role_isolation_requires_review'; END IF;'''
    bypass = 'BYPASSRLS' if stage == 'backup' else 'NOBYPASSRLS'
    # The comment is on a newly created fixed role. It stores ciphertext only,
    # readable later with shobj_description; no permanent mailbox/helper exists.
    return f'''-- Private central bootstrap v1. Stage={stage}; id={bootstrap_id}.
-- Review and execute only after the approved pre-migration backup boundary.
BEGIN;
SET LOCAL search_path TO pg_catalog,extensions;
SET LOCAL timezone TO 'UTC';
SELECT pg_advisory_xact_lock(739102461);
CREATE TEMP TABLE central_bootstrap_guard(id INTEGER) ON COMMIT DROP;
{SCRAM_SQL}
DO $bootstrap$
DECLARE name TEXT; password_value TEXT; verifier TEXT; secrets JSONB:='{{}}'::jsonb;
 encrypted BYTEA; payload JSONB; item RECORD;
BEGIN
{preconditions}
 -- Internal plaintext must not be captured by nested query/parameter logging.
 IF lower(coalesce(current_setting('pgaudit.log_parameter',true),'off')) IN ('on','true','1')
 OR (lower(coalesce(current_setting('auto_explain.log_nested_statements',true),'off')) IN ('on','true','1')
     AND coalesce(current_setting('auto_explain.log_parameter_max_length',true),'-1')<>'0')
 OR coalesce(current_setting('log_parameter_max_length_on_error',true),'0')<>'0' THEN
  RAISE EXCEPTION 'sensitive_parameter_logging_requires_review'; END IF;
 IF statement_timestamp()>={sql_literal(stamp(expires_at))}::timestamptz THEN
  RAISE EXCEPTION 'bootstrap_expired'; END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname IN ({role_list})) THEN
  RAISE EXCEPTION 'bootstrap_role_already_exists'; END IF;
 FOREACH name IN ARRAY ARRAY[{role_list}] LOOP
  password_value:=encode(extensions.gen_random_bytes(48),'hex');
  verifier:=pg_temp.central_bootstrap_scram(password_value,extensions.gen_random_bytes(16),4096);
  EXECUTE format('CREATE ROLE %I LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION {bypass} CONNECTION LIMIT 8 PASSWORD %L',name,verifier);
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I',current_database(),name);
  secrets:=secrets||jsonb_build_object(name,password_value);
  password_value:=NULL; verifier:=NULL;
 END LOOP;
{chr(10).join(membership)}
 payload:=jsonb_build_object('format','x-central-bootstrap-private-v1','bootstrap_id',{sql_literal(bootstrap_id)},
  'stage',{sql_literal(stage)},'project_ref',{sql_literal(project_ref)},'key_fingerprint',{sql_literal(key_fingerprint)},
  'created_at',to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'),
  'expires_at',{sql_literal(stamp(expires_at))},'roles',secrets);
 encrypted:=extensions.pgp_pub_encrypt(payload::text,extensions.dearmor({sql_literal(public_key)}),
  'cipher-algo=aes256,compress-algo=0,disable-mdc=0');
 EXECUTE format('COMMENT ON ROLE %I IS %L',{sql_literal(names[0])},
  jsonb_build_object('format','x-central-bootstrap-cipher-v1','bootstrap_id',{sql_literal(bootstrap_id)},
   'stage',{sql_literal(stage)},'ciphertext',replace(encode(encrypted,'base64'),E'\\n',''))::text);
 secrets:=NULL; payload:=NULL; encrypted:=NULL;
END $bootstrap$;
DROP FUNCTION pg_temp.central_bootstrap_scram(TEXT,BYTEA,INTEGER);
COMMIT;
'''


def backup_refresh_sql():
    """Explicit post-migration refresh; no default privileges or outside schemas."""
    return '''BEGIN;
SELECT pg_advisory_xact_lock(739102461);
DO $backup_refresh$ DECLARE item RECORD; BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='xcentral_backup_login' AND rolcanlogin
   AND NOT rolinherit AND rolbypassrls AND NOT rolsuper AND NOT rolcreatedb
   AND NOT rolcreaterole AND NOT rolreplication)
 OR EXISTS(SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member
   WHERE r.rolname='xcentral_backup_login') THEN
  RAISE EXCEPTION 'backup_role_isolation_requires_review'; END IF;
 FOR item IN SELECT nspname FROM pg_namespace WHERE nspname IN ('xautoposter','xstudio','xcontrol') LOOP
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO xcentral_backup_login',item.nspname);
  EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO xcentral_backup_login',item.nspname);
  EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO xcentral_backup_login',item.nspname);
 END LOOP;
END $backup_refresh$;
COMMIT;
'''


def private_path(path, *, directory=False, owner=0):
    path = Path(path).absolute()
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise BootstrapError('private_path_required')
    info = path.stat()
    if info.st_uid != owner or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600):
        raise BootstrapError('private_permissions_required')
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise BootstrapError('private_path_required')
    return path


def ca_certificate(value, *, owner=0):
    """A CA from the administrator's private endpoint, never a console input."""
    if value == 'system':
        return value
    if (not isinstance(value, str) or value != value.strip()
            or any(character in value for character in ('\n', '\r', '\x00', '\\', '#', '='))):
        raise BootstrapError('trusted_database_ca_required')
    path = Path(value)
    if not path.is_absolute() or str(path) != value or '..' in path.parts:
        raise BootstrapError('trusted_database_ca_required')
    try:
        for entry in (path, *path.parents):
            info = entry.lstat()
            if (stat.S_ISLNK(info.st_mode) or info.st_uid not in (0, owner) or info.st_mode & 0o022
                    or (entry == path and not stat.S_ISREG(info.st_mode))):
                raise BootstrapError('trusted_database_ca_required')
    except OSError:
        raise BootstrapError('trusted_database_ca_required') from None
    return value


def connection_url(base_url, name, password_value, project_ref, *, owner=0):
    parsed = urlsplit(base_url)
    if (parsed.scheme not in ('postgres', 'postgresql') or parsed.fragment
            or parsed.path != '/postgres' or parsed.port not in (None, 5432)):
        raise BootstrapError('session_database_endpoint_required')
    host = parsed.hostname or ''
    if host == f'db.{project_ref}.supabase.co':
        user = name
    elif re.fullmatch(r'[a-z0-9-]+\.pooler\.supabase\.com', host):
        user = name + '.' + project_ref
    else:
        raise BootstrapError('project_database_endpoint_required')
    options = parse_qs(parsed.query, keep_blank_values=True)
    if (set(options) - {'sslmode', 'sslrootcert'}
            or any(len(values) != 1 for values in options.values())):
        raise BootstrapError('encrypted_database_endpoint_required')
    ssl = options.get('sslmode', ['require'])
    if len(ssl) != 1 or ssl[0] not in ('require', 'verify-ca', 'verify-full'):
        raise BootstrapError('encrypted_database_endpoint_required')
    tls = {'sslmode': ssl[0]}
    if 'sslrootcert' in options:
        tls['sslrootcert'] = ca_certificate(options['sslrootcert'][0], owner=owner)
        if tls['sslrootcert'] == 'system' and tls['sslmode'] != 'verify-full':
            raise BootstrapError('encrypted_database_endpoint_required')
    authority = quote(user, safe='') + ':' + quote(password_value, safe='') + '@' + host + ':5432'
    return urlunsplit(('postgresql', authority, '/postgres', urlencode(tls), ''))


def receive(*, ciphertext, stage, bootstrap_id, project_ref, key_fingerprint, gpg_home,
            base_env, output_dir, now=None, runner=subprocess.run, owner=0):
    """Decrypt in memory and create a new private staging directory, never live envs."""
    expected = roles(stage)
    identifier(bootstrap_id)
    project(project_ref)
    fingerprint(key_fingerprint)
    if os.geteuid() != owner:
        raise BootstrapError('root_receiver_required')
    home = private_path(gpg_home, directory=True, owner=owner)
    source = private_path(base_env, owner=owner)
    if source.parent.stat().st_uid != owner or stat.S_IMODE(source.parent.stat().st_mode) & 0o022:
        raise BootstrapError('private_path_required')
    output = Path(output_dir).absolute()
    parent = private_path(output.parent, directory=True, owner=owner)
    if output.name != bootstrap_id:
        raise BootstrapError('bootstrap_staging_name_required')
    if output.exists() or output.is_symlink():
        raise BootstrapError('staging_destination_exists')
    try:
        packet = base64.b64decode(ciphertext, validate=True)
    except (ValueError, TypeError):
        raise BootstrapError('invalid_bootstrap_cipher') from None
    if not 128 <= len(packet) <= 32768:
        raise BootstrapError('invalid_bootstrap_cipher')
    # No shell, passphrase, secret argv, external key retrieval, or raw GPG logs.
    try:
        result = runner([GPG, '--no-options', '--homedir', str(home), '--batch', '--no-tty',
            '--pinentry-mode', 'error', '--no-auto-key-retrieve', '--no-auto-key-import',
            '--status-fd=2', '--quiet', '--decrypt'], input=packet,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=30,
            env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        statuses = result.stderr.decode('utf-8', errors='replace').splitlines()
        key_ok = any(line.startswith('[GNUPG:] DECRYPTION_KEY ') and
            key_fingerprint in line.split()[2:4] for line in statuses)
        if (result.returncode or not key_ok or '[GNUPG:] DECRYPTION_OKAY' not in statuses
                or '[GNUPG:] GOODMDC' not in statuses or len(result.stdout) > 16384):
            raise ValueError
        payload = json.loads(result.stdout)
        required = {'format','bootstrap_id','stage','project_ref','key_fingerprint','created_at','expires_at','roles'}
        if (not isinstance(payload, dict) or set(payload) != required
                or payload['format'] != 'x-central-bootstrap-private-v1'
                or payload['bootstrap_id'] != bootstrap_id or payload['stage'] != stage
                or payload['project_ref'] != project_ref or payload['key_fingerprint'] != key_fingerprint
                or not isinstance(payload['roles'], dict) or set(payload['roles']) != set(expected)
                or any(not isinstance(value, str) or not re.fullmatch('[a-f0-9]{96}', value)
                       for value in payload['roles'].values())):
            raise ValueError
        created = datetime.fromisoformat(payload['created_at'].replace('Z', '+00:00'))
        expiry = datetime.fromisoformat(payload['expires_at'].replace('Z', '+00:00'))
        now = now or datetime.now(UTC)
        if (not created.tzinfo or not expiry.tzinfo or not created - timedelta(seconds=30) <= now < expiry
                or not timedelta(0) < expiry-created <= timedelta(hours=1)):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.SubprocessError):
        raise BootstrapError('bootstrap_decryption_rejected') from None
    base_values = {}
    for line in source.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#') and '=' in line:
            name, value = line.split('=', 1)
            base_values[name.strip()] = value.strip().strip('"\'')
    base_url = base_values.get('DATABASE_URL')
    if not base_url:
        raise BootstrapError('existing_database_endpoint_required')
    content = {}
    for name, password_value in payload['roles'].items():
        filename, key = FRAGMENTS[name]
        content[filename] = key + '=' + connection_url(base_url, name, password_value, project_ref, owner=owner) + '\n'
    temporary = parent / ('.pending-' + bootstrap_id)
    temporary.mkdir(mode=0o700)
    try:
        for filename, value in content.items():
            descriptor = os.open(temporary / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w') as handle:
                handle.write(value)
                handle.flush()
                os.fsync(handle.fileno())
        receipt = {'state': 'staged', 'stage': stage, 'bootstrap_id': bootstrap_id,
            'files': sorted(content), 'activated': False}
        descriptor = os.open(temporary / 'receipt.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w') as handle:
            json.dump(receipt, handle, sort_keys=True)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        descriptor = os.open(temporary, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        # Recheck before the final rename; no existing live file is replaced.
        if output.exists() or output.is_symlink():
            raise BootstrapError('staging_destination_exists')
        temporary.rename(output)
        descriptor = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return receipt
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    generate = commands.add_parser('generate')
    for option in ('stage', 'bootstrap-id', 'project-ref', 'key-fingerprint'):
        generate.add_argument('--' + option, required=True)
    generate.add_argument('--public-key', required=True)
    generate.add_argument('--output', required=True)
    generate.add_argument('--expires-minutes', type=int, default=30)
    refresh = commands.add_parser('backup-refresh')
    refresh.add_argument('--output', required=True)
    receiver = commands.add_parser('receive')
    for option in ('stage', 'bootstrap-id', 'project-ref', 'key-fingerprint', 'gpg-home', 'base-env', 'output-dir'):
        receiver.add_argument('--' + option, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in ('generate', 'backup-refresh'):
            now = datetime.now(UTC)
            sql = backup_refresh_sql() if args.command == 'backup-refresh' else generate_sql(
                stage=args.stage, public_key=Path(args.public_key).read_text(),
                bootstrap_id=args.bootstrap_id, project_ref=args.project_ref,
                key_fingerprint=args.key_fingerprint,
                expires_at=now + timedelta(minutes=args.expires_minutes), now=now)
            descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w') as handle:
                handle.write(sql)
            print(json.dumps({'state': 'prepared', 'action': args.command}))
        else:
            cipher = sys.stdin.buffer.read(65537)
            if len(cipher) > 65536:
                raise BootstrapError('invalid_bootstrap_cipher')
            result = receive(ciphertext=cipher.strip(), stage=args.stage, bootstrap_id=args.bootstrap_id,
                project_ref=args.project_ref, key_fingerprint=args.key_fingerprint, gpg_home=args.gpg_home,
                base_env=args.base_env, output_dir=args.output_dir)
            print(json.dumps(result))
        return 0
    except (BootstrapError, OSError, ValueError):
        # Never echo source files, decrypted JSON, command stderr, passwords or DSNs.
        print(json.dumps({'state': 'rejected', 'error': 'bootstrap_rejected'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
