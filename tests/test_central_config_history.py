"""Append-only configuration provenance and explicit CAS restoration; no providers."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

from test_central_control import NOW, operation
from xautoposter.central_config import validate_config
from xautoposter.central_control import CentralControlError, Store, encoded, request_hash
from xautoposter.database import Database

ROOT = Path(__file__).resolve().parents[1]


class ConfigurationHistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = Database('sqlite:///:memory:')
        self.addCleanup(self.db.close)
        self.store = Store(self.db)
        self.store.initialize_local()

    def set_configuration(self, value, expected=1, op=None):
        return self.store.set_config(value=value, expected_version=expected,
            operation_id=op or operation(), now=NOW, actor='owner:alice')

    def test_metadata_pagination_detail_and_original_hash_are_preserved(self):
        value = {'gemini': {'style': '记录来源', 'temperature': 1.0}}
        op = operation()
        receipt = self.set_configuration(value, op=op)
        self.assertEqual(receipt, self.set_configuration(value, op=op))
        row = self.db.one('SELECT request_hash FROM central_operations WHERE id=?', (op,))
        self.assertEqual(row['request_hash'], request_hash({'kind': 'set_config',
            'value': validate_config(value), 'expected_version': 1, 'actor': 'owner:alice'}))
        self.assertEqual(self.store.config_version(2)['value'], validate_config(value))
        first = self.store.config_history(limit=1)
        self.assertEqual(first, {'items': [{'version': 2, 'created_at': '2026-10-26T12:00:00.000Z',
            'actor': 'owner:alice', 'operation_id': op, 'restored_from': None}],
            'has_more': True, 'next_before_version': 2})
        last = self.store.config_history(limit=1, before_version=2)
        self.assertEqual(last['items'][0]['version'], 1)
        self.assertEqual(last['items'][0]['actor'], 'system:bootstrap')
        self.assertIsNone(last['items'][0]['operation_id'])
        self.assertFalse(last['has_more'])
        self.assertIsNone(last['next_before_version'])
        self.assertNotIn('value', first['items'][0])
        for args in ({'limit': 51}, {'limit': True}, {'before_version': 0}):
            with self.assertRaises(CentralControlError):
                self.store.config_history(**args)

    def test_restore_creates_new_pending_desired_without_applying_or_changing_authority(self):
        self.set_configuration({'budget': {'daily_micros': 10}})
        self.store.apply_config(version=2, now=NOW)
        self.set_configuration({'gemini': {'enabled': True}}, expected=2)
        before_control = self.db.one('SELECT * FROM central_control')
        before_switches = self.db.rows('SELECT * FROM central_switches')
        self.store.reserve_budget(reservation_id=operation(), provider='gemini_text', period='2026-10-26',
            amount_micros=5, limit_micros=10, now=NOW)
        before_budget = self.db.rows('SELECT * FROM central_budget')
        op = operation()
        result = self.store.restore_config(version=2, expected_version=3, operation_id=op,
            now=NOW, actor='owner:alice')
        self.assertEqual(result, {'operation_id': op, 'kind': 'set_config', 'accepted': True,
            'desired_version': 4, 'status': 'pending'})
        self.assertEqual(result, self.store.restore_config(version=2, expected_version=3,
            operation_id=op, now=NOW, actor='owner:alice'))
        state = self.store.config_state()
        self.assertEqual((state['desired_version'], state['applied_version'], state['status']), (4, 2, 'pending'))
        self.assertEqual(state['desired'], self.store.config_version(2)['value'])
        self.assertEqual(self.store.config_version(4)['restored_from'], 2)
        self.assertEqual(self.db.rows('SELECT * FROM central_budget'), before_budget)
        self.assertEqual(self.db.rows('SELECT * FROM central_switches'), before_switches)
        after_control = self.db.one('SELECT * FROM central_control')
        self.assertEqual({k: v for k, v in before_control.items() if k != 'event_seq'},
            {k: v for k, v in after_control.items() if k != 'event_seq'})
        self.assertEqual(len(self.store.config_history()['items']), 4)
        with self.assertRaisesRegex(CentralControlError, '^idempotency_conflict$'):
            self.store.set_config(value=state['desired'], expected_version=3,
                operation_id=op, now=NOW, actor='owner:alice')
        with self.assertRaisesRegex(CentralControlError, '^idempotency_conflict$'):
            self.store.restore_config(version=1, expected_version=3,
                operation_id=op, now=NOW, actor='owner:alice')
        with self.assertRaisesRegex(CentralControlError, '^revision_conflict$'):
            self.store.restore_config(version=1, expected_version=3,
                operation_id=operation(), now=NOW, actor='owner:alice')

    def test_unknown_version_never_falls_back_and_missing_current_history_fails_closed(self):
        for action in (lambda: self.store.config_version(100), lambda: self.store.restore_config(
                version=100, expected_version=1, operation_id=operation(), now=NOW)):
            with self.assertRaisesRegex(CentralControlError, '^config_version_not_found$'):
                action()
        self.db.execute('DELETE FROM central_config_versions WHERE version=1')
        for action in (self.store.config_state, lambda: self.set_configuration({}),
                       lambda: self.store.apply_config(version=1, now=NOW)):
            with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
                action()
        self.assertEqual(self.db.one('SELECT desired_version FROM central_config')['desired_version'], 1)
        self.assertEqual(self.db.rows('SELECT * FROM central_operations'), [])

    def test_corrupt_snapshot_or_provenance_is_never_disclosed_or_restored(self):
        self.set_configuration({'gemini': {'style': 'original'}})
        original = self.db.one('SELECT * FROM central_config_versions WHERE version=2')
        for field, value in (('config_json', '{'), ('config_json', '{"api_key":"hidden"}'),
                ('config_json', encoded(validate_config({'gemini': {'style': 'altered'}}))),
                ('actor', 'owner:forged'), ('created_at', 'invalid'), ('restored_from', 1)):
            with self.subTest(field=field, value=value):
                self.db.execute(f'UPDATE central_config_versions SET {field}=? WHERE version=2', (value,))
                for action in (lambda: self.store.config_version(2), self.store.config_history,
                        lambda: self.store.restore_config(version=2, expected_version=2,
                            operation_id=operation(), now=NOW)):
                    with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
                        action()
                self.db.execute(f'UPDATE central_config_versions SET {field}=? WHERE version=2', (original[field],))
        self.db.execute("UPDATE central_config SET desired_json='{}' WHERE id=1")
        with self.assertRaisesRegex(CentralControlError, '^central_configuration_invalid$'):
            self.store.config_version(2)

    def test_history_insert_failure_rolls_back_cas_operation_audit_and_event(self):
        before = {table: self.db.rows('SELECT * FROM ' + table) for table in
            ('central_config', 'central_config_versions', 'central_operations', 'central_audit', 'central_events', 'central_control')}
        self.db.execute("CREATE TRIGGER history_failure BEFORE INSERT ON central_config_versions "
            "WHEN NEW.version>1 BEGIN SELECT RAISE(ABORT,'private diagnostic'); END")
        with self.assertRaisesRegex(CentralControlError, '^central_control_unavailable$'):
            self.set_configuration({})
        for table, rows in before.items():
            self.assertEqual(self.db.rows('SELECT * FROM ' + table), rows)

    def test_explicit_upgrade_bootstraps_only_surviving_versions_and_is_repeatable(self):
        self.db.execute('DROP TABLE central_config_versions')
        self.db.execute('UPDATE central_config SET desired_version=9,desired_json=?,updated_at=?,'
            'applied_version=4,applied_json=?,applied_at=? WHERE id=1',
            (encoded({'gemini': {'style': 'desired'}}), '2026-10-26T12:00:00.000Z',
             encoded({'gemini': {'style': 'applied'}}), '2026-10-25T12:00:00.000Z'))
        self.store.initialize_local()
        self.store.initialize_local()
        history = self.store.config_history()['items']
        self.assertEqual([row['version'] for row in history], [9, 4])
        self.assertTrue(all(row['actor']=='system:bootstrap' and row['operation_id'] is None for row in history))
        self.assertEqual(self.store.config_version(9)['value']['gemini']['style'], 'desired')
        self.assertEqual(self.store.config_version(4)['value']['gemini']['style'], 'applied')
        self.assertEqual(history[1]['created_at'], '2026-10-25T12:00:00.000Z')
        with self.assertRaisesRegex(CentralControlError, '^config_version_not_found$'):
            self.store.config_version(8)
        self.set_configuration({}, expected=9)
        self.assertEqual([item['version'] for item in self.store.config_history()['items']], [10, 9, 4])

    def test_restart_concurrent_restore_and_set_have_one_cas_winner_and_one_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            url = 'sqlite:///' + str(Path(directory) / 'central.sqlite')
            db = Database(url)
            Store(db).initialize_local()
            Store(db).set_config(value={'gemini': {'style': 'v2'}}, expected_version=1,
                operation_id=operation(), now=NOW)
            db.close()
            barrier = threading.Barrier(2)
            def update(index):
                connection = Database(url)
                try:
                    store = Store(connection)
                    barrier.wait(timeout=10)
                    try:
                        if index:
                            return store.restore_config(version=1, expected_version=2, operation_id=operation(), now=NOW)
                        return store.set_config(value={}, expected_version=2, operation_id=operation(), now=NOW)
                    except CentralControlError as error:
                        return error.code
                finally:
                    connection.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(update, (0, 1)))
            self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
            self.assertIn('revision_conflict', results)
            reopened = Database(url)
            try:
                history = Store(reopened).config_history()['items']
                self.assertEqual([item['version'] for item in history], [3, 2, 1])
                self.assertEqual(Store(reopened).config_state()['desired_version'], 3)
            finally:
                reopened.close()

    def test_raw_canonical_snapshot_hash_preserves_cross_language_number_spelling(self):
        self.set_configuration({'gemini': {'temperature': 1.0}})
        # Node stores the same canonical object with integer spelling for 1.0.
        row = self.db.one('SELECT * FROM central_config_versions WHERE version=2')
        raw = row['config_json'].replace('"temperature":1.0', '"temperature":1')
        envelope = {'kind': 'set_config', 'value': None, 'expected_version': 1, 'actor': 'owner:alice'}
        import hashlib
        digest = hashlib.sha256(encoded(envelope).replace('"value":null', '"value":'+raw).encode()).hexdigest()
        self.db.execute('UPDATE central_config_versions SET config_json=? WHERE version=2', (raw,))
        self.db.execute('UPDATE central_operations SET request_hash=? WHERE id=?', (digest, row['operation_id']))
        self.assertEqual(self.store.config_version(2)['value']['gemini']['temperature'], 1)
        self.assertEqual(json.loads(raw), self.store.config_version(2)['value'])

    def test_legacy_without_postbox_expands_defaults_without_rewriting_raw_owner_proof(self):
        self.set_configuration({'gemini': {'style': '旧版原始配置'}})
        self.store.apply_config(version=2, now=NOW)
        history = self.db.one('SELECT * FROM central_config_versions WHERE version=2')
        legacy = json.loads(history['config_json'])
        legacy.pop('postbox')
        raw = encoded(legacy)
        proof = request_hash({'kind': 'set_config', 'value': legacy, 'expected_version': 1, 'actor': 'owner:alice'})
        self.db.execute('UPDATE central_config_versions SET config_json=? WHERE version=2', (raw,))
        self.db.execute('UPDATE central_config SET desired_json=?,applied_json=? WHERE id=1', (raw, raw))
        self.db.execute('UPDATE central_operations SET request_hash=? WHERE id=?', (proof, history['operation_id']))
        before = {name: self.db.rows('SELECT * FROM ' + name) for name in
                  ('central_config', 'central_config_versions', 'central_operations', 'central_audit')}
        expanded = self.store.config_version(2)['value']
        self.assertEqual(expanded['gemini']['style'], '旧版原始配置')
        self.assertFalse(expanded['postbox']['enabled'])
        self.assertFalse(expanded['postbox']['auto_accept'])
        self.assertEqual(self.store.config_state()['applied'], expanded)
        self.assertNotEqual(proof, request_hash({'kind': 'set_config', 'value': expanded,
                            'expected_version': 1, 'actor': 'owner:alice'}))
        for name, rows in before.items():
            self.assertEqual(self.db.rows('SELECT * FROM ' + name), rows)

    @unittest.skipUnless(shutil.which('node') or os.environ.get('CENTRAL_TEST_NODE'),
                         'Actual console interoperability uses the existing Node CI runtime')
    def test_actual_console_writer_and_reader_accept_python_and_javascript_history(self):
        program = r'''
import {webcrypto} from 'node:crypto';
import {createWorkflowService} from './cloud-console/central-workflow-service.mjs';
globalThis.crypto ??= webcrypto;
let text='';for await(const chunk of process.stdin)text+=chunk;
const input=JSON.parse(text),saved={};
async function tx(parts,...v){
 const q=parts.join('?').replace(/\s+/g,' ').trim();
 if(q.startsWith('SELECT revision FROM central_control'))return [{revision:1}];
 if(q.startsWith('SELECT id,kind,request_hash,response_json'))return input.previous?[input.previous]:[];
 if(q.startsWith('SELECT desired_version FROM central_config'))return [{desired_version:input.current_version??1}];
 if(q.startsWith('SELECT h.version'))return input.rows?(input.rows.filter(r=>r.version===v[0])):[input.row];
 if(q.startsWith('UPDATE central_config SET desired_version')){saved.current={desired_json:v[0],updated_at:v[1]};return [];}
 if(q.startsWith('UPDATE central_control SET event_seq'))return [{event_seq:1}];
 if(q.startsWith('INSERT INTO central_events'))return [];
 if(q.startsWith('INSERT INTO central_operations')){
  const [id,kind,request_hash,response_json,created_at]=v;
  saved.operation={id,kind,request_hash,response_json,created_at};return [];
 }
 if(q.startsWith('INSERT INTO central_audit')){
  const [operation_id,actor,kind,target_id,created_at]=v;
  saved.audit={operation_id,actor,kind,target_id,created_at};return [];
 }
 if(q.startsWith('INSERT INTO central_config_versions')){
  const [version,config_json,created_at,actor,operation_id,restored_from]=v;
  saved.history={version,config_json,created_at,actor,operation_id,restored_from};return [];
 }
 throw Error('Unexpected actual console SQL');
}
const api=createWorkflowService({transaction:async(write,fn)=>fn(tx),clock:()=>Date.parse(input.now)});
const owner={producer:'console',sub:input.actor??'owner:alice',scopes:['central:read','central:write']};
if(input.mode==='write'){
 saved.receipt=await api.setConfig({operation_id:input.operation_id,expected_version:1,value:input.value},owner);
 process.stdout.write(JSON.stringify(saved));
}else if(input.mode==='restore'){
 try{saved.receipt=await api.restoreConfig({operation_id:input.operation_id,expected_version:input.expected_version,version:input.version},owner);process.stdout.write(JSON.stringify(saved));}
 catch(error){process.stdout.write(JSON.stringify({error:error.code}));}
}else process.stdout.write(JSON.stringify(await api.configVersion({version:input.row.version},owner)));
'''
        def run(values):
            completed = subprocess.run([shutil.which('node') or os.environ['CENTRAL_TEST_NODE'],
                '--input-type=module', '-e', program], cwd=ROOT, input=json.dumps({
                    'now': '2026-10-26T12:00:00.000Z', **values}),
                text=True, capture_output=True, check=True, timeout=15)
            return json.loads(completed.stdout)

        self.set_configuration({'gemini': {'temperature': 1.0, 'rates': {'tiny': 1e-7}, 'style': '中文😀'}})
        raw = self.db.one('SELECT h.*,o.kind AS operation_kind,o.request_hash AS operation_hash,'
            'o.response_json AS operation_response,o.created_at AS operation_created_at,'
            'a.actor AS audit_actor,a.kind AS audit_kind,a.created_at AS audit_created_at,'
            'c.desired_version AS current_desired_version,c.desired_json AS current_desired_json,'
            'c.applied_version AS current_applied_version,c.applied_json AS current_applied_json '
            'FROM central_config_versions h JOIN central_operations o ON o.id=h.operation_id '
            'JOIN central_audit a ON a.operation_id=h.operation_id CROSS JOIN central_config c WHERE h.version=2')
        raw['restored_source'] = None
        self.assertEqual(run({'mode': 'read', 'row': raw})['value'], self.store.config_version(2)['value'])
        bootstrap = {'version': 1, 'config_json': '{}', 'created_at': '1970-01-01T00:00:00.000Z',
            'actor': 'system:bootstrap', 'operation_id': None, 'restored_from': None,
            'current_desired_version': 1, 'current_desired_json': '{}',
            'current_applied_version': 0, 'current_applied_json': None}
        written = run({'mode': 'write', 'row': bootstrap, 'operation_id': operation(),
            'value': {'gemini': {'temperature': 1.0, 'rates': {'tiny': 1e-7}, 'style': 'JS 版本😀'}}})
        # Persist the actual parameterized writer values in a separate real DB;
        # the production parser then validates its provenance and exact raw hash.
        other = Database('sqlite:///:memory:')
        self.addCleanup(other.close)
        reader = Store(other)
        reader.initialize_local()
        with other.transaction():
            other.execute('UPDATE central_config SET desired_version=2,desired_json=?,updated_at=? WHERE id=1',
                (written['current']['desired_json'], written['current']['updated_at']))
            for table, key in (('central_operations', 'operation'), ('central_audit', 'audit'),
                               ('central_config_versions', 'history')):
                row = written[key]
                other.execute('INSERT INTO ' + table + '(' + ','.join(row) + ') VALUES('
                    + ','.join('?' for _ in row) + ')', tuple(row.values()))
        self.assertEqual(reader.config_version(2)['value']['gemini']['style'], 'JS 版本😀')
        self.assertEqual(reader.config_state()['desired_version'], written['receipt']['desired_version'])

        def node_rows():
            return self.db.rows('SELECT h.*,o.kind AS operation_kind,o.request_hash AS operation_hash,'
                'o.response_json AS operation_response,o.created_at AS operation_created_at,'
                'a.actor AS audit_actor,a.kind AS audit_kind,a.created_at AS audit_created_at,'
                'c.desired_version AS current_desired_version,c.desired_json AS current_desired_json,'
                'c.applied_version AS current_applied_version,c.applied_json AS current_applied_json,'
                'source.version AS restored_source FROM central_config_versions h '
                'LEFT JOIN central_operations o ON o.id=h.operation_id '
                'LEFT JOIN central_audit a ON a.operation_id=h.operation_id '
                'LEFT JOIN central_config_versions source ON source.version=h.restored_from '
                'CROSS JOIN central_config c ORDER BY h.version')

        # Python writes a restore containing 1.0; Node parses that as 1. The
        # same operation must replay only after immutable intent validation.
        python_op = operation()
        receipt = self.store.restore_config(version=2, expected_version=2, operation_id=python_op,
            actor='owner:alice', now=NOW)
        previous = self.db.one('SELECT * FROM central_operations WHERE id=?', (python_op,))
        request = {'mode': 'restore', 'version': 2, 'expected_version': 2,
            'operation_id': python_op, 'previous': previous, 'rows': node_rows(), 'current_version': 3}
        replay = run(request)
        self.assertEqual(replay, {'receipt': receipt})
        for changed in ({'actor': 'owner:other'}, {'version': 1}, {'expected_version': 1}):
            self.assertEqual(run({**request, **changed})['error'], 'operation_conflict')

        # Conversely Node writes a fresh restore of that Python source with
        # integer spelling. Python must return its existing receipt, not reject
        # the same intent or append another version.
        node_op = operation()
        fresh = run({'mode': 'restore', 'version': 2, 'expected_version': 3,
            'operation_id': node_op, 'rows': node_rows(), 'current_version': 3})
        self.assertIn('history', fresh, fresh)
        with self.db.transaction():
            self.db.execute('UPDATE central_config SET desired_version=4,desired_json=?,updated_at=? WHERE id=1',
                (fresh['current']['desired_json'], fresh['current']['updated_at']))
            for table, key in (('central_operations', 'operation'), ('central_audit', 'audit'),
                               ('central_config_versions', 'history')):
                row = fresh[key]
                self.db.execute('INSERT INTO ' + table + '(' + ','.join(row) + ') VALUES('
                    + ','.join('?' for _ in row) + ')', tuple(row.values()))
        self.assertEqual(self.store.restore_config(version=2, expected_version=3,
            operation_id=node_op, actor='owner:alice', now=NOW), fresh['receipt'])
        self.assertEqual(self.store.config_state()['desired_version'], 4)
        for changed in ({'actor': 'owner:other'}, {'version': 1}, {'expected_version': 2}):
            with self.assertRaisesRegex(CentralControlError, '^idempotency_conflict$'):
                self.store.restore_config(**{'version': 2, 'expected_version': 3,
                    'operation_id': node_op, 'actor': 'owner:alice', 'now': NOW, **changed})


if __name__ == '__main__':
    unittest.main()
