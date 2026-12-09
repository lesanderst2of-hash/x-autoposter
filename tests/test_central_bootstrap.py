"""Private LOGIN bootstrap contracts. Real role creation uses disposable local PG only."""

import base64
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('central_bootstrap_fixture', ROOT / 'deploy/central-bootstrap/bootstrap.py')
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)
NOW = datetime(2026, 10, 27, 12, tzinfo=UTC)
BOOTSTRAP_ID = 'f6ccf652-8bca-49aa-b020-659de4d54141'
PROJECT = 'ytsnrwdmalcnsazczefk'
FINGERPRINT = 'A' * 40
PUBLIC = '-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nQUJDRA==\n-----END PGP PUBLIC KEY BLOCK-----\n'


class BootstrapSQLTests(unittest.TestCase):
    def generate(self, **kwargs):
        return bootstrap.generate_sql(**{'stage': 'backup', 'public_key': PUBLIC,
            'bootstrap_id': BOOTSTRAP_ID, 'project_ref': PROJECT, 'key_fingerprint': FINGERPRINT,
            'expires_at': NOW + timedelta(minutes=30), 'now': NOW, **kwargs})

    def test_sql_never_embeds_password_and_only_scram_verifier_enters_role_ddl(self):
        sql = self.generate()
        self.assertIn('password_value:=encode(extensions.gen_random_bytes(48)', sql)
        self.assertIn('name,verifier)', sql)
        self.assertNotIn('password_value', next(line for line in sql.splitlines() if 'CREATE ROLE %I' in line))
        self.assertIn('SCRAM-SHA-256$4096:', sql)
        self.assertIn('CREATE FUNCTION pg_temp.', sql)
        self.assertIn('DROP FUNCTION pg_temp.', sql)
        self.assertNotIn('SECURITY DEFINER', sql)
        self.assertNotIn('CREATE SCHEMA', sql)
        self.assertNotIn('pg_read_all_data', sql)
        self.assertNotIn('ALTER DEFAULT PRIVILEGES', sql)
        self.assertIn('BYPASSRLS CONNECTION LIMIT 8', sql)
        self.assertIn("'xautoposter','xstudio','xcontrol'", sql)
        self.assertIn('backup_effective_write_privilege_requires_review', sql)
        self.assertIn('bootstrap_role_already_exists', sql)
        self.assertIn("'ciphertext',replace(encode(encrypted,'base64'),E'\\n','')", sql)
        self.assertNotIn('VALID UNTIL', sql)
        self.assertIn('bootstrap_expired', sql)
        self.assertIn('sensitive_parameter_logging_requires_review', sql)

    def test_application_roles_fixed_separate_and_nobypass(self):
        sql = self.generate(stage='application')
        for role, groups in bootstrap.APPLICATION_ROLES.items():
            self.assertIn("'" + role + "'", sql)
            for group in groups:
                self.assertIn('GRANT ' + group + ' TO ' + role, sql)
        self.assertIn('NOBYPASSRLS CONNECTION LIMIT 8', sql)
        self.assertNotIn('REPLICATION BYPASSRLS CONNECTION', sql)
        self.assertNotIn('GRANT xcontrol_operator TO xcentral_worker_login', sql)
        self.assertNotIn('GRANT xcontrol_manager TO xcentral_worker_login', sql)
        self.assertNotIn('GRANT SELECT ON ALL TABLES', sql)
        refresh = bootstrap.backup_refresh_sql()
        self.assertIn('backup_role_isolation_requires_review', refresh)
        self.assertNotIn('PASSWORD', refresh)
        self.assertNotIn('ALTER DEFAULT PRIVILEGES', refresh)

    def test_injection_unknown_stage_and_unbounded_expiry_rejected(self):
        for key, value in (('stage', 'arbitrary'), ('project_ref', "x';SELECT 1"),
                ('bootstrap_id', "x';SELECT 1"), ('key_fingerprint', 'bad'),
                ('expires_at', NOW), ('expires_at', NOW + timedelta(hours=2)),
                ('public_key', PUBLIC.replace('QUJDRA==', "$bootstrap$; SELECT 'x'")),
                ('public_key', PUBLIC.replace('PUBLIC', 'PRIVATE'))):
            with self.subTest(key=key), self.assertRaises(bootstrap.BootstrapError):
                self.generate(**{key: value})

    def test_python_reference_is_fixed_known_scram_fixture(self):
        # Independently calculated RFC-style ASCII password, 16-byte salt,
        # PBKDF2-SHA256 4096; the native test executes the actual SQL function.
        self.assertEqual(bootstrap.scram_fixture('pencil', bytes.fromhex('000102030405060708090a0b0c0d0e0f')),
            'SCRAM-SHA-256$4096:AAECAwQFBgcICQoLDA0ODw==$'
            'zHCdol2044/ZyWzPLi7oxApCkamKw9Z+E4U/QApd/5Y=:dd5peBOitVnLNFu7VmwP+HiDaaw4OUCv396eVCWhYiE=')


@unittest.skipUnless(os.name == 'posix', 'Private receiver uses POSIX owner/mode controls')
class BootstrapReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.base.chmod(0o700)
        self.home = self.base / 'gpg'
        self.home.mkdir(mode=0o700)
        self.env = self.base / 'runtime.env'
        self.env.write_text('DATABASE_URL="postgresql://old_admin:old-private@aws-0-test.pooler.supabase.com:5432/postgres?sslmode=require"\nOLD_API_KEY=old-provider-secret\n')
        self.env.chmod(0o600)
        self.payload = {'format': 'x-central-bootstrap-private-v1', 'bootstrap_id': BOOTSTRAP_ID,
            'stage': 'application', 'project_ref': PROJECT, 'key_fingerprint': FINGERPRINT,
            'created_at': bootstrap.stamp(NOW), 'expires_at': bootstrap.stamp(NOW + timedelta(minutes=30)),
            'roles': {name: ('a' * 95 + str(index)) for index, name in enumerate(bootstrap.APPLICATION_ROLES)}}
        self.calls = []

    def runner(self, args, **kwargs):
        self.calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(self.payload).encode(), stderr=(
            '[GNUPG:] DECRYPTION_KEY ' + FINGERPRINT + ' ' + FINGERPRINT + ' u\n'
            '[GNUPG:] GOODMDC\n[GNUPG:] DECRYPTION_OKAY\n').encode())

    def receive(self, **kwargs):
        return bootstrap.receive(**{'ciphertext': base64.b64encode(b'cipher' * 100),
            'stage': 'application', 'bootstrap_id': BOOTSTRAP_ID, 'project_ref': PROJECT,
            'key_fingerprint': FINGERPRINT, 'gpg_home': self.home, 'base_env': self.env,
            'output_dir': self.base / BOOTSTRAP_ID, 'now': NOW, 'runner': self.runner,
            'owner': os.geteuid(), **kwargs})

    def test_private_fragments_are_separate_no_old_secret_copied_no_activation(self):
        receipt = self.receive()
        staged = self.base / BOOTSTRAP_ID
        self.assertFalse(receipt['activated'])
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o700)
        self.assertEqual(len(receipt['files']), 5)
        self.assertEqual(json.loads((staged/'receipt.json').read_text()), receipt)
        for role, secret in self.payload['roles'].items():
            filename, key = bootstrap.FRAGMENTS[role]
            path = staged/filename
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            name, url = path.read_text().strip().split('=', 1)
            self.assertEqual(name, key)
            parsed = urlsplit(url)
            self.assertEqual(unquote(parsed.username), role + '.' + PROJECT)
            self.assertEqual(unquote(parsed.password), secret)
            self.assertNotIn('old-private', url)
            self.assertNotIn('old-provider-secret', url)
        self.assertNotIn('a' * 95, json.dumps(receipt))
        self.assertNotIn('postgresql://', json.dumps(receipt))
        args, parameters = self.calls[0]
        self.assertEqual(args[0], '/usr/bin/gpg')
        self.assertIn('--no-options', args)
        self.assertIn('--no-auto-key-retrieve', args)
        self.assertNotIn('shell', parameters)
        self.assertFalse(any('a' * 95 in arg for arg in args))
        self.assertEqual(parameters['env'], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        with self.assertRaisesRegex(bootstrap.BootstrapError, 'staging_destination_exists'):
            self.receive()

    def test_system_ca_and_strong_tls_survive_every_login_fragment(self):
        self.env.write_text('DATABASE_URL=postgresql://old:old@aws-0-test.pooler.supabase.com:5432/postgres?sslmode=verify-full&sslrootcert=system\n')
        receipt = self.receive()
        for filename in receipt['files']:
            value = (self.base / BOOTSTRAP_ID / filename).read_text().strip().split('=', 1)[1]
            self.assertEqual(parse_qs(urlsplit(value).query), {'sslmode': ['verify-full'], 'sslrootcert': ['system']})

    def test_root_configured_ca_file_is_preserved_in_private_fragments(self):
        ca = '/usr/local/share/ca-certificates/supabase.crt'
        query = urlencode({'sslmode': 'verify-full', 'sslrootcert': ca})
        self.env.write_text('DATABASE_URL=postgresql://old:old@aws-0-test.pooler.supabase.com:5432/postgres?' + query + '\n')
        # File ownership/ancestor checks have their own negative tests below;
        # this verifies the real receive path does not drop its validated value.
        with patch.object(bootstrap, 'ca_certificate', return_value=ca) as validate:
            receipt = self.receive()
        self.assertEqual(validate.call_count, len(bootstrap.APPLICATION_ROLES))
        for filename in receipt['files']:
            value = (self.base / BOOTSTRAP_ID / filename).read_text().strip().split('=', 1)[1]
            self.assertEqual(parse_qs(urlsplit(value).query), {'sslmode': ['verify-full'], 'sslrootcert': [ca]})

    def test_ambiguous_tls_arbitrary_options_and_unsafe_ca_fail_before_any_write(self):
        queries = ('sslmode=verify-full&sslrootcert=system&sslrootcert=system',
            'sslmode=verify-full&sslmode=require', 'sslmode=require&sslrootcert=system',
            'sslmode=verify-full&sslrootcert=relative.crt',
            'sslmode=verify-full&sslrootcert=%2Fetc%2F..%2Ftmp%2Fprivate-secret.crt',
            'sslmode=verify-full&sslrootcert=', 'sslmode=verify-full&options=private-secret',
            'sslmode=verify-full&role=private-secret')
        for query in queries:
            with self.subTest(query=query):
                self.env.write_text('DATABASE_URL=postgresql://old:old@aws-0-test.pooler.supabase.com:5432/postgres?' + query + '\n')
                with self.assertRaises(bootstrap.BootstrapError) as rejected:
                    self.receive()
                self.assertNotIn('private-secret', str(rejected.exception))
                self.assertFalse((self.base / BOOTSTRAP_ID).exists())
                self.assertEqual(list(self.base.glob('.pending-*')), [])

    def test_ca_must_be_a_regular_root_controlled_file_with_trusted_ancestors(self):
        ca = '/etc/ssl/certs/supabase.crt'
        path, parent = MagicMock(), MagicMock()
        path.__str__.return_value = ca
        path.is_absolute.return_value = True
        path.parts = ('/', 'etc', 'ssl', 'certs', 'supabase.crt')
        path.parents = (parent,)
        path.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644)
        parent.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
        with patch.object(bootstrap, 'Path', return_value=path):
            self.assertEqual(bootstrap.ca_certificate(ca), ca)
            for entry in (path, parent):
                safe = entry.lstat.return_value
                for unsafe in (SimpleNamespace(st_uid=1001, st_mode=safe.st_mode),
                        SimpleNamespace(st_uid=0, st_mode=safe.st_mode | 0o022),
                        SimpleNamespace(st_uid=0, st_mode=stat.S_IFLNK | 0o777)):
                    entry.lstat.return_value = unsafe
                    with self.assertRaisesRegex(bootstrap.BootstrapError, '^trusted_database_ca_required$'):
                        bootstrap.ca_certificate(ca)
                entry.lstat.return_value = safe
            path.lstat.return_value = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
            with self.assertRaisesRegex(bootstrap.BootstrapError, '^trusted_database_ca_required$'):
                bootstrap.ca_certificate(ca)

    def test_invalid_context_expired_unknown_or_missing_login_never_writes(self):
        original = json.loads(json.dumps(self.payload))
        variants = [('bootstrap_id', str(uuid.uuid4())), ('stage', 'backup'), ('project_ref', 'b'*20),
            ('key_fingerprint', 'B'*40), ('created_at', bootstrap.stamp(NOW + timedelta(minutes=2))),
            ('expires_at', bootstrap.stamp(NOW)), ('roles', {**self.payload['roles'], 'postgres': 'a'*96}),
            ('roles', {'xcentral_worker_login': 'a'*96})]
        for field, value in variants:
            with self.subTest(field=field):
                self.payload = {**original, field: value}
                with self.assertRaisesRegex(bootstrap.BootstrapError, '^bootstrap_decryption_rejected$'):
                    self.receive()
                self.assertFalse((self.base/BOOTSTRAP_ID).exists())
        self.assertEqual(list(self.base.glob('.pending-*')), [])

    def test_failure_messages_do_not_echo_gpg_plaintext_or_stderr(self):
        def failed(*args, **kwargs):
            return SimpleNamespace(returncode=1, stdout=b'password:do-not-print', stderr=b'private:error-details')
        with self.assertRaisesRegex(bootstrap.BootstrapError, '^bootstrap_decryption_rejected$'):
            self.receive(runner=failed)
        with self.assertRaisesRegex(bootstrap.BootstrapError, '^invalid_bootstrap_cipher$'):
            self.receive(ciphertext=b'not valid base64!')
        def wrong_key(*args, **kwargs):
            result = self.runner(*args, **kwargs)
            result.stderr = result.stderr.replace(FINGERPRINT.encode(), b'B'*40)
            return result
        with self.assertRaisesRegex(bootstrap.BootstrapError, '^bootstrap_decryption_rejected$'):
            self.receive(runner=wrong_key)

    def test_symlink_permissive_files_and_arbitrary_endpoint_rejected(self):
        self.env.chmod(0o644)
        with self.assertRaisesRegex(bootstrap.BootstrapError, '^private_permissions_required$'):
            self.receive()
        self.env.chmod(0o600)
        self.home.chmod(0o755)
        with self.assertRaisesRegex(bootstrap.BootstrapError, '^private_permissions_required$'):
            self.receive()
        self.home.chmod(0o700)
        link = self.base/'linked.env'
        link.symlink_to(self.env)
        with self.assertRaisesRegex(bootstrap.BootstrapError, '^private_path_required$'):
            self.receive(base_env=link)
        for url in ('postgresql://user:old@attacker.invalid:5432/postgres',
                'postgresql://user:old@aws-0-test.pooler.supabase.com:6543/postgres',
                'postgresql://user:old@aws-0-test.pooler.supabase.com:5432/postgres?sslmode=disable'):
            with self.subTest(url=url), self.assertRaises(bootstrap.BootstrapError):
                bootstrap.connection_url(url, 'xcentral_worker_login', 'a'*96, PROJECT)
        direct = bootstrap.connection_url('postgresql://old:old@db.' + PROJECT + '.supabase.co/postgres',
            'xcentral_worker_login', 'a'*96, PROJECT)
        self.assertEqual(urlsplit(direct).username, 'xcentral_worker_login')


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL') and importlib.util.find_spec('psycopg'),
                     'Native bootstrap only uses disposable loopback PostgreSQL')
class BootstrapNativePostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        cls.psycopg, cls.sql = psycopg, sql
        cls.params = conninfo_to_dict(os.environ['TEST_DATABASE_URL'])
        if cls.params.get('host') not in ('127.0.0.1','localhost') or 'test' not in cls.params.get('dbname',''):
            raise AssertionError('Native bootstrap fixture rejects non-local or non-test databases')
        cls.admin = psycopg.connect(os.environ['TEST_DATABASE_URL'], autocommit=True)
        cls.names = tuple(bootstrap.APPLICATION_ROLES) + (bootstrap.BACKUP_ROLE,)
        cls.groups = tuple(dict.fromkeys(group for groups in bootstrap.APPLICATION_ROLES.values() for group in groups))
        if cls.admin.execute('SELECT 1 FROM pg_roles WHERE rolname=ANY(%s)', (list(cls.names+cls.groups),)).fetchone():
            cls.admin.close()
            raise AssertionError('Native bootstrap fixture refuses pre-existing fixed roles')
        cls.database = 'test_central_bootstrap_' + uuid.uuid4().hex
        cls.admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(cls.database)))
        cls.params['dbname'] = cls.database
        cls.uri = make_conninfo(**cls.params)
        cls.db = psycopg.connect(cls.uri, autocommit=True)
        try:
            cls.db.execute('CREATE SCHEMA extensions; CREATE EXTENSION pgcrypto WITH SCHEMA extensions;', prepare=False)
            cls.db.execute('CREATE SCHEMA xautoposter; CREATE SCHEMA xstudio; '
                'CREATE TABLE xautoposter.posts_probe(id SERIAL PRIMARY KEY,body TEXT); '
                "INSERT INTO xautoposter.posts_probe(body) VALUES('one'),('two'); "
                'CREATE TABLE xstudio.forced_probe(id INTEGER,data TEXT); '
                "INSERT INTO xstudio.forced_probe VALUES(1,'one'),(2,'two'); "
                'ALTER TABLE xstudio.forced_probe ENABLE ROW LEVEL SECURITY; '
                'ALTER TABLE xstudio.forced_probe FORCE ROW LEVEL SECURITY; '
                'CREATE POLICY none ON xstudio.forced_probe FOR SELECT TO PUBLIC USING(false); '
                'CREATE SCHEMA outside_application; CREATE TABLE outside_application.private_probe(id INTEGER);', prepare=False)
            for group in cls.groups:
                cls.db.execute(sql.SQL('CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB '
                    'NOCREATEROLE NOREPLICATION NOBYPASSRLS').format(sql.Identifier(group)))
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls.admin.execute(cls.sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(cls.sql.Identifier(cls.database)))
        for name in cls.names + cls.groups:
            cls.admin.execute(cls.sql.SQL('DROP ROLE IF EXISTS {}').format(cls.sql.Identifier(name)))
        cls.admin.close()

    def test_actual_sql_scram_matches_known_python_pbkdf2_verifier(self):
        self.db.execute('CREATE TEMP TABLE central_bootstrap_fixture_guard(id INTEGER)')
        try:
            self.db.execute(bootstrap.SCRAM_SQL, prepare=False)
            row = self.db.execute('SELECT pg_temp.central_bootstrap_scram(%s,%s,4096)',
                ('pencil', bytes.fromhex('000102030405060708090a0b0c0d0e0f'))).fetchone()
            self.assertEqual(row[0], bootstrap.scram_fixture('pencil', bytes.fromhex('000102030405060708090a0b0c0d0e0f')))
        finally:
            self.db.execute('DROP FUNCTION IF EXISTS pg_temp.central_bootstrap_scram(TEXT,BYTEA,INTEGER)')
            self.db.execute('DROP TABLE central_bootstrap_fixture_guard')

    def test_backup_sequence_guard_handles_toast_tables_and_still_denies_sequence_writes(self):
        # Execute the actual rendered guard, independently of GPG availability.
        # The optimizer may evaluate privileges before WHERE relkind filters;
        # CASE must keep non-sequences (including pg_toast) out of that function.
        generated = bootstrap.generate_sql(stage='backup', public_key=PUBLIC, bootstrap_id=BOOTSTRAP_ID,
            project_ref=PROJECT, key_fingerprint=FINGERPRINT, now=NOW,
            expires_at=NOW+timedelta(minutes=30))
        guard = re.search(r' -- SELECT ACL.*?\n( IF EXISTS.*?END IF;)', generated, re.S).group(1)
        query = 'DO $guard$ BEGIN\n' + guard + '\nEND $guard$;'
        self.assertTrue(self.db.execute("SELECT EXISTS(SELECT FROM pg_class t JOIN pg_class p "
            "ON p.reltoastrelid=t.oid JOIN pg_namespace n ON n.oid=p.relnamespace "
            "WHERE n.nspname='xautoposter' AND t.relkind='t')").fetchone()[0])
        self.assertTrue(self.db.execute("SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname='xautoposter' AND c.relkind='S')").fetchone()[0])
        self.db.execute('BEGIN')
        try:
            self.db.execute('CREATE ROLE xcentral_backup_login NOLOGIN NOINHERIT BYPASSRLS; '
                'GRANT USAGE ON SCHEMA xautoposter,xstudio TO xcentral_backup_login; '
                'GRANT SELECT ON ALL TABLES IN SCHEMA xautoposter,xstudio TO xcentral_backup_login; '
                'GRANT SELECT ON ALL SEQUENCES IN SCHEMA xautoposter,xstudio TO xcentral_backup_login;', prepare=False)
            self.db.execute(query, prepare=False)
            self.db.execute('SAVEPOINT sequence_write_probe')
            self.db.execute('GRANT USAGE ON SEQUENCE xautoposter.posts_probe_id_seq TO xcentral_backup_login')
            with self.assertRaisesRegex(self.psycopg.errors.RaiseException,
                    'backup_effective_write_privilege_requires_review'):
                self.db.execute(query, prepare=False)
            self.db.execute('ROLLBACK TO SAVEPOINT sequence_write_probe')
            self.db.execute(query, prepare=False)
        finally:
            self.db.execute('ROLLBACK')

    @unittest.skipUnless(Path(bootstrap.GPG).is_file(), 'Native OpenPGP roundtrip needs existing GPG')
    def test_real_pgcrypto_gpg_account_isolation_and_forced_rls_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            base.chmod(0o700)
            home = base/'gpg'
            home.mkdir(mode=0o700)
            fixed = [bootstrap.GPG, '--no-options', '--homedir', str(home), '--batch', '--no-tty']
            try:
                subprocess.run(fixed + ['--pinentry-mode','loopback','--passphrase','',
                    '--quick-generate-key','X Central Bootstrap Fixture <fixture@localhost>',
                    'rsa3072','sign','1d'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60)
                listing = subprocess.run(fixed+['--with-colons','--list-keys'],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=15).stdout.decode()
                key_fingerprint = next(line.split(':')[9] for line in listing.splitlines() if line.startswith('fpr:'))
                # pgcrypto does not support an encryption-capable master key;
                # it requires a sign/cert primary plus one encryption subkey.
                subprocess.run(fixed + ['--pinentry-mode','loopback','--passphrase','',
                    '--quick-add-key',key_fingerprint,'rsa3072','encr','1d'],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60)
                listing = subprocess.run(fixed+['--with-colons','--list-keys',key_fingerprint],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=15).stdout.decode()
                key_rows = [line.split(':') for line in listing.splitlines() if line.startswith(('pub:','sub:'))]
                self.assertEqual(len(key_rows), 2)
                self.assertEqual(key_rows[0][0], 'pub')
                self.assertEqual(key_rows[0][3], '1')
                self.assertGreaterEqual(int(key_rows[0][2]), 3072)
                self.assertIn('s', key_rows[0][11])
                self.assertNotIn('e', key_rows[0][11])
                self.assertEqual(key_rows[1][0], 'sub')
                self.assertEqual(key_rows[1][3], '1')  # OpenPGP RSA, not ECC.
                self.assertGreaterEqual(int(key_rows[1][2]), 3072)
                self.assertIn('e', key_rows[1][11])
                public = subprocess.run(fixed+['--armor','--export',key_fingerprint],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=15).stdout.decode()
                source = base/'runtime.env'
                source.write_text('DATABASE_URL=postgresql://old:old@aws-0-test.pooler.supabase.com:5432/postgres?sslmode=require\n')
                source.chmod(0o600)
                for stage in ('backup','application'):
                    boot_id = str(uuid.uuid4())
                    now = datetime.now(UTC)
                    query = bootstrap.generate_sql(stage=stage, public_key=public, bootstrap_id=boot_id,
                        project_ref=PROJECT, key_fingerprint=key_fingerprint, now=now,
                        expires_at=now+timedelta(minutes=30))
                    self.db.execute(query, prepare=False)
                    name = bootstrap.roles(stage)[0]
                    row = self.db.execute("SELECT shobj_description(oid,'pg_authid') FROM pg_roles WHERE rolname=%s", (name,)).fetchone()
                    box = json.loads(row[0])
                    self.assertEqual(box['format'], 'x-central-bootstrap-cipher-v1')
                    self.assertNotIn('password', json.dumps(box))
                    bootstrap.receive(ciphertext=box['ciphertext'], stage=stage, bootstrap_id=boot_id,
                        project_ref=PROJECT, key_fingerprint=key_fingerprint, gpg_home=home,
                        base_env=source, output_dir=base/boot_id, owner=os.geteuid(), now=now)
                    for role in bootstrap.roles(stage):
                        filename, _ = bootstrap.FRAGMENTS[role]
                        url = (base/boot_id/filename).read_text().strip().split('=',1)[1]
                        params = {**self.params, 'user': role, 'password': unquote(urlsplit(url).password)}
                        self.assertTrue(self.db.execute('SELECT rolpassword LIKE %s FROM pg_authid WHERE rolname=%s',
                            ('SCRAM-SHA-256$%', role)).fetchone()[0])
                        with self.assertRaises(self.psycopg.OperationalError):
                            self.psycopg.connect(**{**params, 'password': 'intentionally-wrong-local-test-password'})
                        with self.psycopg.connect(**params) as login:
                            attributes = login.execute('SELECT rolcanlogin,rolinherit,rolsuper,rolbypassrls,rolcreaterole,rolcreatedb,rolreplication '
                                'FROM pg_roles WHERE rolname=session_user').fetchone()
                            self.assertEqual(attributes, (True,False,False,stage=='backup',False,False,False))
                            memberships = login.execute('SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid '
                                'WHERE m.member=(SELECT oid FROM pg_roles WHERE rolname=session_user)').fetchall()
                            self.assertEqual({r[0] for r in memberships}, set() if stage=='backup' else set(bootstrap.APPLICATION_ROLES[role]))
                            if stage == 'backup':
                                self.assertEqual(login.execute('SELECT count(*) FROM xstudio.forced_probe').fetchone()[0], 2)
                                self.assertEqual(login.execute('SELECT count(*) FROM xautoposter.posts_probe').fetchone()[0], 2)
                                login.execute('ROLLBACK')
                                login.execute('SET default_transaction_read_only=off')
                                login.commit()
                                for prohibited in ('INSERT INTO xautoposter.posts_probe(body) VALUES(\'no\')',
                                        'SELECT * FROM outside_application.private_probe'):
                                    with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
                                        login.execute(prohibited)
                                    login.rollback()
                    with self.assertRaisesRegex(self.psycopg.errors.RaiseException, 'bootstrap_role_already_exists'):
                        self.db.execute(query, prepare=False)
                    self.db.execute('ROLLBACK')
                self.db.execute('CREATE SCHEMA xcontrol; CREATE TABLE xcontrol.new_snapshot(id INTEGER);')
                self.db.execute(bootstrap.backup_refresh_sql(), prepare=False)
                self.assertTrue(self.db.execute("SELECT has_table_privilege('xcentral_backup_login','xcontrol.new_snapshot','SELECT')").fetchone()[0])
            finally:
                if shutil.which('gpgconf'):
                    subprocess.run(['gpgconf','--homedir',str(home),'--kill','gpg-agent'],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=10)


if __name__ == '__main__':
    unittest.main()
