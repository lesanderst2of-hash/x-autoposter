"""Installed runtime boundaries, using offline host/DB fixtures only."""
from contextlib import contextmanager
from datetime import UTC, datetime
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from xautoposter import central_release_runtime as runtime
from xautoposter.central_release import (CONTROLLER_HASH, ReleaseError, handoff_safe,
    observation, value_hash, REPOSITORY)
from xautoposter.central_maintenance import MaintenanceClient

ROOT=Path(__file__).resolve().parents[1]
NOW=datetime(2026,10,27,6,tzinfo=UTC)
CURRENT,PREVIOUS='a'*40,'b'*40


def fixture_policy():
    return {'version':1,'enabled':True,'github_read_approved':True,'execution_enabled':True,
        'ttl_seconds':180,'history_id':str(uuid.uuid4()),'schema_hash':'c'*64,
        'launcher_hash':'d'*64,'manager_source_hash':'e'*64,
        'unit_hashes':{name:'f'*64 for name in runtime.UNITS.values()},
        'helper_hashes':{name:CONTROLLER_HASH if name=='controller.py' else '1'*64 for name in runtime.HELPERS}}


class ObserverDB:
    pg=True

    def __init__(self,history):
        self.history=history
        self.executed=[]
        self.publication={'id':1,'revision':3,'desired_paused':1,'event_seq':18}
        self.global_state={'module':'global','revision':4,'desired_paused':1}
        self.cfg={'desired_version':2,'applied_version':2,'applied_json':{'source':'fixture'}}
        self.lineage={'history_id':history,'ownership_epoch':2,'publication_owner':'central'}
        self.pending={'n':0}
        self.legacy={'paused':1}

    def one(self,sql):
        if 'FROM xcontrol.central_control' in sql:
            return self.publication.copy()
        if 'FROM xcontrol.central_switches' in sql:
            return self.global_state.copy()
        if 'FROM xcontrol.central_config' in sql:
            if 'WHERE' in sql:
                raise AssertionError('Observer has no config.id privilege')
            return self.cfg.copy()
        if 'FROM xcontrol.central_release_lineage' in sql:
            return self.lineage.copy()
        if 'FROM xautoposter.posts' in sql:
            return self.pending.copy()
        if 'FROM xautoposter.control' in sql:
            return self.legacy.copy()
        raise AssertionError(sql)

    def execute(self,sql):
        self.executed.append(sql)

    @contextmanager
    def transaction(self):
        yield

    def close(self):
        pass


class SystemFixture:
    def __init__(self,directory):
        self.values={}
        for lane,name in runtime.UNITS.items():
            fragment=directory/name
            fragment.write_text('fixture installed '+lane)
            self.values[name]={'LoadState':'loaded','ActiveState':'inactive','SubState':'dead',
                'MainPID':'0','UnitFileState':'disabled','FragmentPath':str(fragment),
                'DropInPaths':'','ExecStartPre':'','ExecStartPost':'','active':False,'enabled':False,
                'ExecStart':'{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 '+str(runtime.LAUNCHER_PATH)+
                    ' --lane '+lane+' ; ignore_errors=no ; start_time=[n/a] ; }'}
        for name in ('x-autoposter.service','x-autoposter.timer',
                     'x-autoposter-update.service','x-autoposter-update.timer'):
            self.values[name]={'active':False,'enabled':False}

    def unit(self,name):
        return self.values[name].copy()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory=Path(self.temporary.name).resolve()

    @unittest.skipUnless(os.name=='posix','Release manager creates real POSIX private state directories')
    def test_default_disabled_and_missing_installation_never_contacts_github(self):
        def forbidden(*_):
            self.fail('Disabled runtime attempted to load policy')
        manager=runtime.build_release_manager({},lambda _:None,state_dir=self.directory/'disabled',policy_reader=forbidden)
        self.assertFalse(manager.capabilities()['deploy'])
        with patch.object(runtime,'package_hash',return_value='e'*64):
            enabled=runtime.build_release_manager({'CENTRAL_RELEASE_ENABLED':'true'},lambda _:None,
                state_dir=self.directory/'missing',policy_reader=lambda _:fixture_policy())
        self.assertFalse(enabled.capabilities()['deploy'])
        self.assertIsNone(enabled.fetch)

    def test_policy_requires_exact_fixed_schema_flags_hashes_and_uuid(self):
        path=self.directory/'policy.json'
        policy=fixture_policy()
        with patch.object(runtime,'trusted_file'):
            path.write_text(json.dumps(policy))
            self.assertEqual(runtime.read_policy(path),policy)
            for change in ({'version':True},{'history_id':'-'*36},{'enabled':'true'},
                           {'helper_hashes':policy['helper_hashes']|{'controller.py':'0'*64}},
                           {'unit_hashes':{}},{'ttl_seconds':301},{'command':'arbitrary'}):
                path.write_text(json.dumps(policy|change))
                with self.subTest(change=change),self.assertRaises(ReleaseError):
                    runtime.read_policy(path)

    @unittest.skipUnless(os.name=='posix','Installed root runtime requires POSIX credential modes and private state')
    def test_complete_fixed_installation_builds_actual_callbacks_without_network(self):
        policy=fixture_policy()
        (self.directory/'github-read-token').write_text('offline-fixture-value')
        (self.directory/'github-read-token').chmod(0o600)
        env={'CENTRAL_RELEASE_ENABLED':'true','CREDENTIALS_DIRECTORY':str(self.directory),
             'CENTRAL_RELEASE_OBSERVER_DATABASE_URL':'postgresql://fixture@localhost/test'}
        installed=(None,{'repository':REPOSITORY,'branch':'main','github_read_access_approved':True},CONTROLLER_HASH)
        with patch.object(runtime,'trusted_file'),patch.object(runtime,'package_hash',return_value=policy['manager_source_hash']),\
                patch.object(runtime,'installed_launcher'),patch.object(runtime.OriginalControllerRunner,'_installed',return_value=installed):
            manager=runtime.build_release_manager(env,lambda _:None,state_dir=self.directory/'ready',
                policy_reader=lambda _:json.loads(json.dumps(policy)))
            self.assertTrue(manager.capabilities()['deploy'])
            self.assertTrue(callable(manager.fetch))
            self.assertIsInstance(manager.observe,runtime.ReleaseObserver)
            self.assertIsInstance(manager.runner,runtime.OriginalControllerRunner)
            policy['enabled']=False
            self.assertFalse(manager.capabilities()['deploy'])
            with self.assertRaisesRegex(ReleaseError,'release_disabled'):
                manager.fetch('/will-not-reach-network')
            policy['enabled']=True
            with patch.object(runtime,'package_hash',return_value='0'*64):
                self.assertFalse(manager.capabilities()['deploy'])
            # The same fixed adapter becomes unavailable when its token file
            # leaks to other users; nothing silently uses public/no-token mode.
            (self.directory/'github-read-token').chmod(0o644)
            disabled=runtime.build_release_manager(env,lambda _:None,state_dir=self.directory/'badmode',policy_reader=lambda _:policy)
            self.assertFalse(disabled.capabilities()['deploy'])

    def test_installation_inspector_returns_disabled_real_fingerprints_without_network(self):
        policy=fixture_policy()
        db=ObserverDB(policy['history_id'])
        system=SystemFixture(self.directory)
        with patch.object(runtime,'trusted_file'),patch.object(runtime,'validate_release_role'),\
                patch.object(runtime.OriginalControllerRunner,'_installed'),\
                patch.object(runtime,'package_hash',return_value=policy['manager_source_hash']),\
                patch.object(runtime,'schema_hash',return_value=policy['schema_hash']),\
                patch.object(runtime,'CONTROLLER_PATH',ROOT/'deploy/autodeploy/controller.py'),\
                patch.object(runtime,'LAUNCHER_PATH',ROOT/'deploy/central-launch.py'),\
                patch.object(runtime,'GitHubReadClient') as github:
            result=runtime.inspect_installation({'CENTRAL_RELEASE_OBSERVER_DATABASE_URL':'postgresql://fixture@localhost/test'},
                database_factory=lambda _:db,system=system)
            github.assert_not_called()
        self.assertFalse(result['enabled'])
        self.assertFalse(result['execution_enabled'])
        self.assertFalse(result['github_read_approved'])
        self.assertEqual(result['history_id'],policy['history_id'])
        self.assertEqual(result['helper_hashes']['controller.py'],CONTROLLER_HASH)
        self.assertEqual(set(result),set(policy))
        self.assertTrue(all(len(digest)==64 for digest in result['unit_hashes'].values()))
        self.assertIn('SET TRANSACTION READ ONLY',db.executed)

    def test_manager_hash_tracks_actual_installed_package_files(self):
        package=self.directory/'app/xautoposter'
        package.mkdir(parents=True)
        for name in ('central_release_runtime.py','central_release.py','central_maintenance.py'):
            (package/name).write_text('fixture '+name)
        with patch.object(runtime,'trusted_file'):
            first=runtime.package_hash(package.parent)
            (package/'central_release.py').write_text('changed reviewed source')
            self.assertNotEqual(runtime.package_hash(package.parent),first)

    def test_release_socket_wait_keeps_same_id_and_has_bounded_long_timeout(self):
        request_id=str(uuid.uuid4())
        response=json.dumps({'id':request_id,'status':'succeeded','result':{'deployed':False}})
        family=object()
        # This test never opens a socket; Windows may omit AF_UNIX entirely.
        with patch.object(socket,'AF_UNIX',family,create=True),\
                patch('xautoposter.central_maintenance.socket.socket') as constructor,\
                patch('xautoposter.central_maintenance.receive_line',return_value=response):
            connection=constructor.return_value.__enter__.return_value
            result=MaintenanceClient('/fixture/socket',timeout=25).execute('deploy_release',{},NOW,request_id)
            self.assertFalse(result['deployed'])
            constructor.assert_called_once_with(family,socket.SOCK_STREAM)
            connection.settimeout.assert_called_once_with(900)
            self.assertEqual(json.loads(connection.sendall.call_args.args[0])['id'],request_id)

    def test_system_probe_reads_real_property_contract_and_fails_closed(self):
        values={key:'' for key in runtime.PROPERTIES}
        values.update(LoadState='loaded',ActiveState='inactive',SubState='dead',MainPID='0',UnitFileState='disabled')
        calls=[]
        def runner(command,**kwargs):
            calls.append((command,kwargs))
            return SimpleNamespace(returncode=0,stdout='\n'.join(key+'='+value for key,value in values.items()))
        probe=runtime.SystemProbe(runner)
        self.assertFalse(probe.unit('x-central-worker.service')['active'])
        self.assertEqual(calls[0][0][:3],['/usr/bin/systemctl','show','x-central-worker.service'])
        self.assertEqual(calls[0][1]['timeout'],10)
        values['MainPID']='42'
        self.assertTrue(probe.unit('x-central-worker.service')['active'])
        for key,value in (('LoadState','masked'),('MainPID','NaN'),('ActiveState','unknown')):
            original=values[key]
            values[key]=value
            with self.subTest(key=key),self.assertRaises(ReleaseError):
                probe.unit('x-central-worker.service')
            values[key]=original
        with self.assertRaises(ReleaseError):
            probe.unit('unapproved.service')

    def test_real_timer_and_missing_legacy_service_have_no_service_exec_properties(self):
        values={'LoadState':'loaded','ActiveState':'inactive','SubState':'dead','UnitFileState':'disabled'}
        commands=[]
        def runner(command,**_kwargs):
            commands.append(command)
            return SimpleNamespace(returncode=0,stdout='\n'.join(key+'='+value for key,value in values.items()))
        probe=runtime.SystemProbe(runner)
        result=probe.unit('x-autoposter-update.timer')
        self.assertFalse(result['active'])
        self.assertFalse(result['enabled'])
        self.assertNotIn('MainPID',commands[0][3])
        self.assertNotIn('ExecStart',commands[0][3])
        self.assertIn('--all',commands[0])
        values.update(LoadState='not-found',UnitFileState='')
        self.assertFalse(probe.unit('x-autoposter-update.service')['active'])
        values['LoadState']='loaded'
        with self.assertRaises(ReleaseError):
            probe.unit('x-autoposter-update.service')

    def observer_fixture(self):
        policy=fixture_policy()
        db=ObserverDB(policy['history_id'])
        releases=self.directory/'deploy'
        old=releases/'releases'/PREVIOUS
        (old/'source').mkdir(parents=True)
        (old/'verified.json').write_text(json.dumps({'sha':PREVIOUS,'source_manifest':{'source.py':'fixture'}}))
        current=releases/'releases'/CURRENT
        current.mkdir()
        state=self.directory/'deploy-state'
        state.mkdir()
        (state/'state.json').write_text(json.dumps({'online_sha':CURRENT,'previous_sha':PREVIOUS}))
        config=self.directory/'settings.json'
        config.write_text('{}')
        central=self.directory/'central.json'
        central.write_text(json.dumps({'version':2,'configuration':db.cfg['applied_json']}))
        system=SystemFixture(self.directory)
        calls=[]
        def resolve(**kwargs):
            self.assertEqual(kwargs,{'allow_recovery':True})
            calls.append(kwargs)
            return current
        launcher=SimpleNamespace(resolve_release=resolve,source_manifest=lambda _: {'source.py':'fixture'})
        for name,value in [('RELEASE_ROOT',releases),('DEPLOY_STATE',state),
                           ('CONFIG_PATH',config),('CENTRAL_CONFIG',central)]:
            context=patch.object(runtime,name,value)
            context.start()
            self.addCleanup(context.stop)
        for name in ('trusted_file','validate_release_role'):
            context=patch.object(runtime,name)
            context.start()
            self.addCleanup(context.stop)
        context=patch.object(runtime.OriginalControllerRunner,'_installed',return_value=(None,{},CONTROLLER_HASH))
        context.start()
        self.addCleanup(context.stop)
        context=patch.object(runtime,'schema_hash',return_value=policy['schema_hash'])
        context.start()
        self.addCleanup(context.stop)
        observer=runtime.ReleaseObserver(policy,'postgresql://fixture@localhost/test',
            database_factory=lambda _:db,system=system,launcher_loader=lambda _:launcher,
            state_dir=self.directory/'observations',clock=lambda:NOW)
        return observer,db,system,releases,central,calls

    @unittest.skipUnless(os.name=='posix','Observer persists real POSIX private state and file locks')
    def test_observer_uses_real_pause_config_units_receipts_and_lineage(self):
        observer,db,system,_,_,calls=self.observer_fixture()
        baseline=observation(observer(),NOW)
        self.assertTrue(handoff_safe(baseline))
        self.assertEqual(baseline['receipt_watermark'],18)
        self.assertEqual(baseline['central_config_hash'],value_hash(db.cfg['applied_json']))
        self.assertEqual(len(calls),2)
        self.assertIn('SET TRANSACTION READ ONLY',db.executed)
        system.values['x-central-worker.service']['active']=True
        self.assertFalse(handoff_safe(observation(observer(),NOW)))
        system.values['x-central-worker.service']['active']=False
        db.pending={'n':1}
        self.assertFalse(handoff_safe(observation(observer(),NOW)))
        db.pending={'n':0}
        db.global_state['desired_paused']=0
        self.assertFalse(handoff_safe(observation(observer(),NOW)))

    @unittest.skipUnless(os.name=='posix','Observer persists real POSIX private state and file locks')
    def test_observer_detects_legacy_updater_and_unit_override(self):
        observer,_,system,_,_,_=self.observer_fixture()
        system.values['x-autoposter-update.timer']['enabled']=True
        self.assertFalse(handoff_safe(observation(observer(),NOW)))
        system.values['x-autoposter-update.timer']['enabled']=False
        system.values['x-central-control-agent.service']['DropInPaths']='/tmp/override.conf'
        with self.assertRaisesRegex(ReleaseError,'observation_unavailable'):
            observer()

    @unittest.skipUnless(os.name=='posix','Observer persists real POSIX private state and file locks')
    def test_observer_reports_transition_hold_and_invalid_rollback_without_ignoring_them(self):
        observer,_,_,releases,_,_=self.observer_fixture()
        (releases/'transition.json').write_text('{}')
        result=observation(observer(),NOW)
        self.assertTrue(result['transition_pending'])
        self.assertFalse(handoff_safe(result))
        (releases/'transition.json').unlink()
        (releases/'HOLD').touch()
        result=observation(observer(),NOW)
        self.assertTrue(result['deployment_held'])
        self.assertFalse(handoff_safe(result))
        (releases/'releases'/PREVIOUS/'verified.json').write_text('{}')
        self.assertFalse(observer()['rollback_verified'])

    @unittest.skipUnless(os.name=='posix','Observer persists real POSIX private state and file locks')
    def test_observer_rejects_config_drift_history_epoch_or_watermark_rollback(self):
        observer,db,_,_,central,_=self.observer_fixture()
        observer()
        for change in ({'event_seq':17},):
            db.publication.update(change)
            with self.assertRaisesRegex(ReleaseError,'history_changed'):
                observer()
        db.publication['event_seq']=18
        db.lineage['ownership_epoch']=1
        with self.assertRaisesRegex(ReleaseError,'history_changed'):
            observer()
        db.lineage['ownership_epoch']=2
        db.lineage['history_id']=str(uuid.uuid4())
        with self.assertRaisesRegex(ReleaseError,'history_changed'):
            observer()
        db.lineage['history_id']=db.history
        central.write_text(json.dumps({'version':2,'configuration':{'source':'changed'}}))
        with self.assertRaisesRegex(ReleaseError,'handoff_required'):
            observer()

    def test_applied_json_is_bounded_and_cannot_follow_links(self):
        path=self.directory/'data.json'
        path.write_text('{}')
        self.assertEqual(runtime.bounded_json(path),{})
        with self.assertRaises(ReleaseError):
            runtime.bounded_json(path,1)
        if os.name=='posix':
            link=self.directory/'link'
            link.symlink_to(path)
            with self.assertRaises(ReleaseError):
                runtime.bounded_json(link)

    def test_installed_units_pin_shared_launcher_and_independent_manager(self):
        for lane,name in runtime.UNITS.items():
            unit=(ROOT/'deploy'/name).read_text()
            self.assertIn('ExecStart=/usr/bin/python3 '+runtime.LAUNCHER_PATH.as_posix()+' --lane '+lane,unit)
            self.assertNotIn('/opt/xautoposter/.venv',unit)
        manager=(ROOT/'deploy/x-central-manager.service').read_text()
        self.assertIn('PYTHONPATH=/usr/local/lib/x-central-manager/app',manager)
        self.assertIn('ExecStart=/usr/local/lib/x-central-manager/venv/bin/python',manager)
        self.assertNotIn('/current/',manager)
        self.assertNotIn('LoadCredential=',manager)
        self.assertIn('-/var/lib/xautoposter/release.lock',manager)
        dropin=(ROOT/'deploy/x-central-manager-release.conf').read_text()
        self.assertIn('LoadCredential=github-read-token:',dropin)


@unittest.skipUnless(os.name=='posix','POSIX deployment launcher')
class LauncherTests(unittest.TestCase):
    def setUp(self):
        spec=importlib.util.spec_from_file_location('_test_central_launcher',ROOT/'deploy/central-launch.py')
        self.launcher=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.launcher)
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory=Path(self.temporary.name).resolve()

    def installed_release(self):
        root=self.directory/'deploy'
        release=root/'releases'/CURRENT
        source=release/'source'
        source.mkdir(parents=True)
        (source/'source.py').write_text('fixture\n')
        binary=release/'venv/bin/python'
        binary.parent.mkdir(parents=True)
        binary.write_text('fixture executable')
        binary.chmod(0o755)
        # Root ownership is tested separately. This fixture checks the same
        # filesystem contract below its temporary trusted boundary as this UID.
        def protected(path,*,owner_uid=0,regular=False):
            for entry in (path,*path.parents):
                if entry==self.directory.parent:
                    break
                info=entry.lstat()
                if (stat.S_ISLNK(info.st_mode) or info.st_uid!=owner_uid or info.st_mode&0o022
                        or entry==path and regular and not stat.S_ISREG(info.st_mode)):
                    raise ValueError('untrusted fixture')
        context=patch.object(self.launcher,'protected',side_effect=protected)
        context.start()
        self.addCleanup(context.stop)
        marker={'sha':CURRENT,'source_manifest':self.launcher.source_manifest(source,owner_uid=os.getuid())}
        (release/'verified.json').write_text(json.dumps(marker))
        (root/'current').symlink_to(release)
        return root,release

    def test_all_lanes_resolve_same_verified_sha_and_tampering_is_rejected(self):
        root,release=self.installed_release()
        self.assertEqual(self.launcher.resolve_release(root,owner_uid=os.getuid()),release)
        for lane in ('business','publisher','management'):
            command=self.launcher.command(release,lane,tick=lane=='management')
            self.assertEqual(command[0],str(release/'venv/bin/python'))
            self.assertIn('tick' if lane=='management' else 'serve',command)
            env=self.launcher.environment(release,{'DATABASE_URL':'fixture','CENTRAL_MANAGER_CONTROL_DATABASE_URL':'private',
                'CENTRAL_RELEASE_OBSERVER_DATABASE_URL':'private','GITHUB_TOKEN':'private','CENTRAL_CREDENTIAL_KEY_ID':'private'})
            self.assertEqual(env['CENTRAL_RUNTIME_SHA'],CURRENT)
            self.assertEqual(env['PYTHONPATH'],str(release/'source'))
            self.assertEqual(env['DATABASE_URL'],'fixture')
            self.assertNotIn('GITHUB_TOKEN',env)
            self.assertNotIn('CENTRAL_MANAGER_CONTROL_DATABASE_URL',env)
            self.assertNotIn('CENTRAL_CREDENTIAL_KEY_ID',env)
        (release/'source/source.py').write_text('tampered\n')
        with self.assertRaisesRegex(ValueError,'release_source_changed'):
            self.launcher.resolve_release(root,owner_uid=os.getuid())

    def test_business_start_refuses_transition_but_observer_can_read_and_block(self):
        root,release=self.installed_release()
        for name in ('transition.json','HOLD'):
            path=root/name
            path.write_text('{}')
            with self.assertRaisesRegex(ValueError,'deployment_recovery_pending'):
                self.launcher.resolve_release(root,owner_uid=os.getuid())
            self.assertEqual(self.launcher.resolve_release(root,owner_uid=os.getuid(),allow_recovery=True),release)
            path.unlink()

    def test_management_uses_bounded_tick_and_reresolves_after_switch(self):
        root,release=self.installed_release()
        calls=[]
        def runner(command,**kwargs):
            calls.append((command,kwargs))
            return SimpleNamespace(returncode=0)
        self.assertEqual(self.launcher.launch_once('management',root=root,owner_uid=os.getuid(),runner=runner),0)
        self.assertIn('tick',calls[0][0])
        self.assertEqual(calls[0][1]['env']['CENTRAL_RUNTIME_SHA'],CURRENT)
        with patch.object(self.launcher,'resolve_release',return_value=release.parent/PREVIOUS) as resolve:
            self.launcher.launch_once('management',root=root,owner_uid=os.getuid(),runner=runner)
        resolve.assert_called_once()
        self.assertEqual(calls[-1][1]['env']['CENTRAL_RUNTIME_SHA'],PREVIOUS)
        with self.assertRaises(ValueError):
            self.launcher.launch_once('publisher',root=root,runner=runner)

    def test_postbox_loadcredential_reads_only_fixed_read_token_and_nonsecret_target(self):
        directory = self.directory / 'credentials'
        directory.mkdir(mode=0o700)
        target = {'account_id': '123456789', 'channel_id': 'fixture-channel'}
        (directory / 'postbox-github-read-token').write_text('fixture-read-only\n')
        (directory / 'postbox-target').write_text(json.dumps(target))
        (directory / 'github-read-token').write_text('root-release-secret-never-read')
        (directory / 'postbox-github-write-token').write_text('root-write-secret-never-read')
        private = {'GITHUB_TOKEN': 'root-release-secret', 'GH_TOKEN': 'root-secret',
            'GITHUB_POSTBOX_WRITE_TOKEN': 'root-cleanup-secret',
            'CENTRAL_MANAGER_CONTROL_DATABASE_URL': 'root-manager-db',
            'CENTRAL_RELEASE_OBSERVER_DATABASE_URL': 'root-observer-db',
            'CENTRAL_BACKUP_DATABASE_URL': 'root-backup-db', 'CENTRAL_VERIFY_DATABASE_URL': 'root-verify-db',
            'CENTRAL_CREDENTIAL_KEY_ID': 'root-key'}
        opened = []
        original_open = Path.open
        def checked_open(path, *args, **kwargs):
            if path.parent == directory:
                self.assertIn(path.name, {'postbox-github-read-token', 'postbox-target'})
                opened.append(path.name)
            return original_open(path, *args, **kwargs)
        with patch.object(Path, 'open', checked_open):
            result = self.launcher.environment(self.directory / CURRENT, {**private,
                'DATABASE_URL': 'worker-database', 'CREDENTIALS_DIRECTORY': str(directory),
                'GITHUB_POSTBOX_READ_TOKEN': 'untrusted-inherited-token',
                'CENTRAL_POSTBOX_TARGET_JSON': '{"account_id":"untrusted"}'})
        self.assertEqual(result['GITHUB_POSTBOX_READ_TOKEN'], 'fixture-read-only')
        self.assertEqual(json.loads(result['CENTRAL_POSTBOX_TARGET_JSON']), target)
        self.assertEqual(set(opened), {'postbox-github-read-token', 'postbox-target'})
        self.assertEqual(result['DATABASE_URL'], 'worker-database')
        for name in private:
            self.assertNotIn(name, result)
        self.assertNotIn('CREDENTIALS_DIRECTORY', result)

    def test_postbox_credentials_cannot_be_inherited_and_partial_loadcredential_fails_closed(self):
        inherited = {'GITHUB_POSTBOX_READ_TOKEN': 'inherited-token',
                     'GITHUB_POSTBOX_WRITE_TOKEN': 'inherited-write-secret',
                     'CENTRAL_POSTBOX_TARGET_JSON': '{"account_id":"inherited"}'}
        result = self.launcher.environment(self.directory / CURRENT, inherited)
        for name in inherited:
            self.assertNotIn(name, result)
        directory = self.directory / 'credentials'
        directory.mkdir(mode=0o700)
        token = directory / 'postbox-github-read-token'
        token.write_text('fixture-read-only')
        with self.assertRaises(ValueError):
            self.launcher.environment(self.directory / CURRENT, {'CREDENTIALS_DIRECTORY': str(directory)})
        token.unlink()
        (directory / 'postbox-target').write_text('{"account_id":"123456789","channel_id":"fixture-channel"}')
        with self.assertRaises(ValueError):
            self.launcher.environment(self.directory / CURRENT, {'CREDENTIALS_DIRECTORY': str(directory)})

    def test_fixed_trust_rejects_worker_owned_root_and_source_symlinks(self):
        # A writable/incorrect owner boundary must fail before candidate import.
        self.directory.chmod(0o777)
        with self.assertRaisesRegex(ValueError,'release_path_untrusted'):
            self.launcher.protected(self.directory)
        self.directory.chmod(0o700)
        root,release=self.installed_release()
        (release/'source/link.py').symlink_to('source.py')
        with self.assertRaisesRegex(ValueError,'release_source_untrusted'):
            self.launcher.resolve_release(root,owner_uid=os.getuid())

    def test_business_holds_original_shared_lock_until_exec_while_management_does_not(self):
        import fcntl
        root,release=self.installed_release()
        lock=self.directory/'release.lock'
        lock.touch(mode=0o600)
        calls=[]
        def execute(path,command,env):
            self.assertEqual(path,str(release/'venv/bin/python'))
            self.assertIn('business',command)
            self.assertEqual(env['CENTRAL_RUNTIME_SHA'],CURRENT)
            with lock.open('rb') as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender,fcntl.LOCK_EX|fcntl.LOCK_NB)
            calls.append(path)
            raise RuntimeError('offline exec boundary')
        with patch.object(self.launcher,'LOCK',lock),\
                patch.object(self.launcher,'resolve_release',return_value=release),\
                patch.object(self.launcher.os,'execve',side_effect=execute),\
                patch.object(self.launcher.os,'geteuid',return_value=1234):
            with self.assertRaisesRegex(RuntimeError,'offline exec boundary'):
                self.launcher.main(['--lane','business'])
        self.assertEqual(len(calls),1)
        with lock.open('rb') as contender:
            fcntl.flock(contender,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with patch.object(self.launcher.fcntl,'flock') as flock:
            self.launcher.launch_once('management',root=root,owner_uid=os.getuid(),
                runner=lambda *_args,**_kwargs:SimpleNamespace(returncode=0))
            flock.assert_not_called()


if __name__=='__main__':
    unittest.main()
