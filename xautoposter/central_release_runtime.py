"""Explicit, default-disabled root release wiring. Constructors perform no network.

The administrator installs this manager package separately from managed releases.
Policy paths and commands are fixed; a task supplies only an exact SHA/preflight.
Observers read real host/DB state and never accept a worker heartbeat as proof.
"""
from contextlib import closing
from datetime import UTC, datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid

from .central_release import (CONTROLLER_HASH, CONTROLLER_PATH, GitHubReadClient,
    OriginalControllerRunner, ReleaseError, ReleaseManager, ReleasePolicy, atomic_json,
    private_directory, sha, trusted_file, value_hash)
from .security import local_file_lock

POLICY_PATH=Path('/etc/xautoposter/central-release.json')
LAUNCHER_PATH=Path('/usr/local/lib/xautoposter-central/launch.py')
MANAGER_APP=Path('/usr/local/lib/x-central-manager/app')
RELEASE_ROOT=Path('/opt/xautoposter-deploy')
DEPLOY_STATE=Path('/var/lib/xautoposter-deploy')
STATE_ROOT=Path('/var/lib/x-central-manager/releases')
CONFIG_PATH=Path('/var/lib/xautoposter/config/settings.json')
CENTRAL_CONFIG=Path('/var/lib/xautoposter/config/central.json')
UNITS={'business':'x-central-worker.service','publisher':'x-central-publisher.service',
       'management':'x-central-control-agent.service'}
HELPERS=('controller.py','worker.py','verify.py')
PROPERTIES=('LoadState','ActiveState','SubState','MainPID','UnitFileState','ExecStart',
            'FragmentPath','DropInPaths','ExecStartPre','ExecStartPost')
UNIT_PROPERTIES=('LoadState','ActiveState','SubState','UnitFileState')


def validate_release_role(db):
    """Check the actual LOGIN before SET ROLE; an admin URL cannot be laundered."""
    if not db.pg:
        raise ReleaseError('observation_unavailable')
    role=db.one('SELECT session_user AS session_name,current_user AS current_name,'
        'rolcanlogin,rolinherit,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication '
        'FROM pg_roles WHERE rolname=session_user')
    memberships=db.rows('SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid '
                        'WHERE m.member=(SELECT oid FROM pg_roles WHERE rolname=session_user)')
    ownership=db.one("SELECT EXISTS(SELECT FROM pg_shdepend WHERE refclassid='pg_authid'::regclass "
        "AND refobjid IN (SELECT oid FROM pg_roles WHERE rolname IN (session_user,'xcontrol_release_observer')) "
        "AND deptype='o') AS owns")
    group=db.one("SELECT rolcanlogin,rolinherit,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication,"
        "EXISTS(SELECT FROM pg_auth_members WHERE member=r.oid) AS parents "
        "FROM pg_roles r WHERE rolname='xcontrol_release_observer'")
    if (not role or role['session_name']!=role['current_name'] or role['rolcanlogin'] is not True
            or any(role[key] for key in ('rolinherit','rolsuper','rolbypassrls','rolcreatedb','rolcreaterole','rolreplication'))
            or {row['rolname'] for row in memberships}!={'xcontrol_release_observer'}
            or not ownership or ownership['owns'] or not group or any(group.values())):
        raise ReleaseError('observation_unavailable')
    # Unexpected direct mutation grants also invalidate an otherwise narrow role.
    writes=db.one("SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema' AND c.relkind IN ('r','p','v','f') "
        "AND (has_table_privilege(session_user,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
        "OR has_any_column_privilege(session_user,c.oid,'INSERT,UPDATE,REFERENCES') "
        "OR has_table_privilege('xcontrol_release_observer',c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
        "OR has_any_column_privilege('xcontrol_release_observer',c.oid,'INSERT,UPDATE,REFERENCES'))) AS writes")
    if not writes or writes['writes']:
        raise ReleaseError('observation_unavailable')
    # Mirror the installer's exact read allowlist for both identities. A direct
    # LOGIN read grant cannot be laundered by the later SET ROLE. PostgreSQL's
    # two public statistics views are exempt only as genuine extension members.
    reads=db.one("""SELECT EXISTS(SELECT FROM pg_attribute a
        JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname!~'^pg_' AND n.nspname<>'information_schema'
         AND c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped
         AND (has_column_privilege(session_user,c.oid,a.attnum,'SELECT')
              OR has_column_privilege('xcontrol_release_observer',c.oid,a.attnum,'SELECT'))
         AND NOT (n.nspname='xcontrol' AND
          (c.relname='central_control' AND a.attname IN ('id','revision','desired_paused','event_seq')
           OR c.relname='central_switches' AND a.attname IN ('module','revision','desired_paused')
           OR c.relname='central_config' AND a.attname IN ('desired_version','applied_version','applied_json')
           OR c.relname='central_release_lineage' AND a.attname IN ('id','history_id','ownership_epoch','publication_owner'))
          OR n.nspname='xautoposter' AND
           (c.relname='posts' AND a.attname='status' OR c.relname='control' AND a.attname IN ('id','paused'))
          OR c.relkind='v' AND c.relname IN ('pg_stat_statements','pg_stat_statements_info')
           AND EXISTS(SELECT FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_extension e ON e.oid=d.refobjid
            WHERE d.classid='pg_catalog.pg_class'::regclass AND d.objid=c.oid AND d.objsubid=0
             AND d.refclassid='pg_catalog.pg_extension'::regclass AND d.refobjsubid=0 AND d.deptype='e'
             AND e.extname='pg_stat_statements' AND e.extnamespace=n.oid))) AS reads""")
    if not reads or reads['reads']:
        raise ReleaseError('observation_unavailable')
    db.execute('SET ROLE xcontrol_release_observer')
    db.execute('SET default_transaction_read_only=on')


def read_policy(path=POLICY_PATH):
    trusted_file(path)
    value=json.loads(path.read_text())
    expected={'version','enabled','github_read_approved','execution_enabled','ttl_seconds',
              'history_id','schema_hash','launcher_hash','manager_source_hash','unit_hashes','helper_hashes'}
    try:
        valid_history=isinstance(value,dict) and str(uuid.UUID(value.get('history_id')))==value.get('history_id')
    except (ValueError,TypeError,AttributeError):
        valid_history=False
    if (not isinstance(value,dict) or set(value)!=expected or type(value['version']) is not int or value['version']!=1
            or not valid_history
            or not isinstance(value['unit_hashes'],dict) or set(value['unit_hashes'])!=set(UNITS.values())
            or not isinstance(value['helper_hashes'],dict) or set(value['helper_hashes'])!=set(HELPERS)):
        raise ReleaseError('release_disabled')
    for digest in [value[key] for key in ('schema_hash','launcher_hash','manager_source_hash')]+list(value['unit_hashes'].values())+list(value['helper_hashes'].values()):
        if not isinstance(digest,str) or not re.fullmatch('[0-9a-f]{64}',digest):
            raise ReleaseError('release_disabled')
    if value['helper_hashes']['controller.py']!=CONTROLLER_HASH:
        raise ReleaseError('controller_unavailable')
    ReleasePolicy(**{key:value[key] for key in ('enabled','github_read_approved','execution_enabled','ttl_seconds')}).validate()
    return value


def package_hash(root=MANAGER_APP):
    """Hash the separately installed manager Python package, never candidate code."""
    values={}
    for path in sorted((root/'xautoposter').glob('*.py')):
        trusted_file(path)
        values[path.name]=hashlib.sha256(path.read_bytes()).hexdigest()
    if not all(name in values for name in ('central_release_runtime.py','central_release.py','central_maintenance.py')):
        raise ReleaseError('release_disabled')
    return value_hash(values)


def installed_launcher(expected_hash):
    trusted_file(LAUNCHER_PATH,expected_hash)
    spec=importlib.util.spec_from_file_location('_xcentral_fixed_lane_launcher',LAUNCHER_PATH)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bounded_bytes(path,limit=1_000_000):
    # Applied configuration is owned by the unprivileged writer. Its bytes are
    # compared with the immutable DB-applied value; it is never imported/code.
    if (path.is_symlink() or not path.is_file() or path.stat().st_size>limit
            or any(parent.is_symlink() for parent in path.parents)):
        raise ReleaseError('observation_unavailable')
    descriptor=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(descriptor,'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ReleaseError('observation_unavailable')
        raw=handle.read(limit+1)
    if len(raw)>limit:
        raise ReleaseError('observation_unavailable')
    return raw


def bounded_json(path,limit=1_000_000):
    return json.loads(bounded_bytes(path,limit))


def observer_database(url, factory=None):
    if not isinstance(url,str) or not url.startswith(('postgresql://','postgres://')):
        raise ReleaseError('observation_unavailable')
    if factory is None:
        from .database import Database
        return Database(url)
    return factory(url)


def schema_hash(db):
    rows=db.rows("SELECT n.nspname,c.relname,a.attname,format_type(a.atttypid,a.atttypmod) AS kind,a.attnotnull "
        "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE a.attnum>0 AND NOT a.attisdropped AND (n.nspname='xcontrol' OR "
        "n.nspname='xautoposter' AND c.relname IN ('posts','control')) ORDER BY n.nspname,c.relname,a.attnum")
    if not rows:
        raise ReleaseError('observation_unavailable')
    return value_hash([dict(row) for row in rows])


class SystemProbe:
    def __init__(self,runner=subprocess.run):
        self.runner=runner

    def unit(self,name):
        if name not in {*UNITS.values(),'x-autoposter.service','x-autoposter.timer',
                         'x-autoposter-update.service','x-autoposter-update.timer'}:
            raise ReleaseError('observation_unavailable')
        # Timers expose Unit properties, not Service ExecStart/MainPID. Asking
        # for unsupported properties silently omits them on real systemd.
        properties=PROPERTIES if name in UNITS.values() else UNIT_PROPERTIES+(
            ('MainPID',) if name.endswith('.service') else ())
        result=self.runner(['/usr/bin/systemctl','show',name,'--property='+','.join(properties),'--all','--no-pager'],
            capture_output=True,text=True,timeout=10,check=False,
            env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C','LC_ALL':'C'})
        if result.returncode or not isinstance(result.stdout,str) or len(result.stdout)>32768:
            raise ReleaseError('observation_unavailable')
        values={}
        for line in result.stdout.splitlines():
            key,sep,value=line.partition('=')
            if not sep or key not in properties or key in values:
                raise ReleaseError('observation_unavailable')
            values[key]=value
        if values.get('LoadState')=='not-found' and name not in UNITS.values() and name.endswith('.service'):
            values.setdefault('MainPID','0')
        if (set(values)!=set(properties) or values['LoadState'] not in ('loaded','not-found')
                or values['ActiveState'] not in ('active','activating','reloading','deactivating','inactive','failed')
                or not re.fullmatch(r'0|[1-9][0-9]{0,9}',values.get('MainPID','0'))):
            raise ReleaseError('observation_unavailable')
        values['active']=values['ActiveState'] not in ('inactive','failed') or int(values.get('MainPID','0'))>0
        values['enabled']=values['UnitFileState'] not in ('disabled','masked','static','')
        return values


class ReleaseObserver:
    def __init__(self,policy,url,*,database_factory=None,system=None,launcher_loader=installed_launcher,
                 state_dir=STATE_ROOT,clock=None,installation_check=None):
        self.policy,self.url,self.database_factory=policy,url,database_factory
        self.system,self.launcher_loader=system or SystemProbe(),launcher_loader
        self.state=private_directory(state_dir)
        self.clock=clock or (lambda:datetime.now(UTC))
        self.installation_check=installation_check

    def _db(self):
        return observer_database(self.url,self.database_factory)

    def _lane(self,lane):
        value=self.system.unit(UNITS[lane])
        fragment=Path(value['FragmentPath'])
        trusted_file(fragment,self.policy['unit_hashes'][UNITS[lane]])
        expected='/usr/bin/python3 '+str(LAUNCHER_PATH)+' --lane '+lane
        match=re.fullmatch(r'\{ path=/usr/bin/python3 ; argv\[\]=(.*?) ; .*\}',value['ExecStart'])
        if (value['LoadState']!='loaded' or value['DropInPaths'] or value['ExecStartPre']
                or value['ExecStartPost'] or match is None or match.group(1)!=expected):
            raise ReleaseError('observation_unavailable')
        return value

    def __call__(self):
        try:
            if self.installation_check:
                self.installation_check()
            from .central_release import OriginalControllerRunner
            OriginalControllerRunner._installed()
            for name,digest in self.policy['helper_hashes'].items():
                trusted_file(CONTROLLER_PATH.parent/name,digest)
            launcher=self.launcher_loader(self.policy['launcher_hash'])
            current=launcher.resolve_release(allow_recovery=True)
            saved_path=DEPLOY_STATE/'state.json'
            trusted_file(saved_path)
            state=json.loads(saved_path.read_text())
            previous=state.get('previous_sha')
            if not sha(previous) or state.get('online_sha')!=current.name:
                raise ReleaseError('observation_unavailable')
            old=RELEASE_ROOT/'releases'/previous
            trusted_file(old/'verified.json')
            marker=json.loads((old/'verified.json').read_text())
            rollback=marker.get('sha')==previous and marker.get('source_manifest')==launcher.source_manifest(old/'source')
            lanes={lane:self._lane(lane) for lane in UNITS}
            legacy=[self.system.unit(name) for name in ('x-autoposter.service','x-autoposter-update.service')]
            timers=[self.system.unit(name) for name in ('x-autoposter.timer','x-autoposter-update.timer')]
            config=hashlib.sha256(bounded_bytes(CONFIG_PATH)).hexdigest()
            disk=bounded_json(CENTRAL_CONFIG)
            with closing(self._db()) as db:
                validate_release_role(db)
                with db.transaction():
                    db.execute('SET TRANSACTION READ ONLY')
                    publication=db.one('SELECT id,revision,desired_paused,event_seq FROM xcontrol.central_control WHERE id=1')
                    global_state=db.one("SELECT module,revision,desired_paused FROM xcontrol.central_switches WHERE module='global'")
                    cfg=db.one('SELECT desired_version,applied_version,applied_json FROM xcontrol.central_config')
                    lineage=db.one('SELECT history_id,ownership_epoch,publication_owner FROM xcontrol.central_release_lineage WHERE id=1')
                    pending=db.one("SELECT COUNT(*) AS n FROM xautoposter.posts WHERE status IN ('sending','uncertain')")
                    legacy_pause=db.one('SELECT paused FROM xautoposter.control WHERE id=1')
                    actual_schema=schema_hash(db)
            if not all((publication,global_state,cfg,lineage,pending,legacy_pause)):
                raise ReleaseError('observation_unavailable')
            applied=json.loads(cfg['applied_json']) if isinstance(cfg['applied_json'],str) else cfg['applied_json']
            if disk!={'version':cfg['applied_version'],'configuration':applied} or not legacy_pause['paused']:
                raise ReleaseError('handoff_required')
            if lineage['history_id']!=self.policy['history_id']:
                raise ReleaseError('history_changed')
            watermark=publication['event_seq']
            last_path=self.state/'observed-lineage.json'
            with local_file_lock(self.state/'observed-lineage.lock') as acquired:
                if not acquired:
                    raise ReleaseError('observation_unavailable')
                if last_path.exists():
                    trusted_file(last_path)
                    last=json.loads(last_path.read_text())
                    if (last['history_id']!=lineage['history_id'] or watermark<last['watermark']
                            or lineage['ownership_epoch']<last['ownership_epoch']):
                        raise ReleaseError('history_changed')
                atomic_json(last_path,{'history_id':lineage['history_id'],'watermark':watermark,
                                      'ownership_epoch':lineage['ownership_epoch']})
            if current!=launcher.resolve_release(allow_recovery=True):
                raise ReleaseError('baseline_changed')
            return {'observed_at':self.clock().isoformat(),'online_sha':current.name,'runtime_sha':current.name,
                'config_hash':config,'central_config_hash':value_hash(applied),
                'config_version':cfg['desired_version'],'applied_config_version':cfg['applied_version'],
                'global_revision':global_state['revision'],'publication_revision':publication['revision'],
                'global_paused':bool(global_state['desired_paused']),'publication_paused':bool(publication['desired_paused']),
                'ownership_epoch':lineage['ownership_epoch'],'publication_owner':lineage['publication_owner'],
                'legacy_timer_active':any(value['active'] for value in timers),
                'legacy_timer_enabled':any(value['enabled'] for value in timers),
                'legacy_worker_active':any(value['active'] for value in legacy),
                'publisher_active':lanes['publisher']['active'],'business_active':lanes['business']['active'],
                'active_publishers':sum(int(value['active']) for value in [lanes['publisher'],*legacy]),
                'unresolved_submissions':pending['n'],'launcher_verified':True,
                'transition_pending':bool(state.get('transaction')) or (RELEASE_ROOT/'transition.json').exists(),
                'deployment_held':(RELEASE_ROOT/'HOLD').exists(),'rollback_sha':previous,
                'rollback_verified':rollback,'schema_compatible':actual_schema==self.policy['schema_hash'],
                'history_id':lineage['history_id'],'receipt_watermark':watermark}
        except ReleaseError:
            raise
        except Exception:
            raise ReleaseError('observation_unavailable') from None


def build_release_manager(environ,authority_loader,*,policy_path=POLICY_PATH,state_dir=STATE_ROOT,
                          policy_reader=read_policy,database_factory=None,system=None,clock=None):
    """Only the fixed root service calls this. No task controls flags or paths."""
    def disabled():
        return ReleaseManager(state_dir=state_dir,authority_loader=authority_loader,clock=clock)
    if environ.get('CENTRAL_RELEASE_ENABLED')!='true':
        return disabled()
    try:
        policy=policy_reader(policy_path)
        if (not all(policy[key] for key in ('enabled','github_read_approved','execution_enabled'))
                or not isinstance(environ.get('CENTRAL_RELEASE_OBSERVER_DATABASE_URL'),str)
                or not environ['CENTRAL_RELEASE_OBSERVER_DATABASE_URL'].startswith(('postgresql://','postgres://'))):
            raise ReleaseError('release_disabled')
        if package_hash()!=policy['manager_source_hash']:
            raise ReleaseError('release_disabled')
        def installed_policy():
            # A manual root disable or manager source drift takes effect before
            # every read/switch, without waiting for a service restart.
            if policy_reader(policy_path)!=policy or package_hash()!=policy['manager_source_hash']:
                raise ReleaseError('release_disabled')
        # systemd LoadCredential is separate from every worker EnvironmentFile.
        credential=Path(environ.get('CREDENTIALS_DIRECTORY','/nonexistent'))/'github-read-token'
        def token():
            trusted_file(credential)
            if credential.stat().st_mode&0o077 or credential.stat().st_size>4096:
                raise ReleaseError('github_unavailable')
            value=credential.read_text().strip()
            if not value or re.search(r'\s',value):
                raise ReleaseError('github_unavailable')
            return value
        # Missing local installation prerequisites are unavailable before any
        # network request. Contents stay exclusively inside this root process.
        token()
        OriginalControllerRunner._installed()
        installed_launcher(policy['launcher_hash'])
        for name,digest in policy['helper_hashes'].items():
            trusted_file(CONTROLLER_PATH.parent/name,digest)
        client=GitHubReadClient(token_loader=token,approved=policy['github_read_approved'])
        def fetch(path):
            installed_policy()
            return client(path)
        def archive(commit):
            installed_policy()
            if not sha(commit):
                raise ReleaseError('invalid_release_payload')
            module,_,_=OriginalControllerRunner._installed()
            return module.GitHub(token()).archive(commit)
        class FixedRuntimeRunner(OriginalControllerRunner):
            def capabilities(self):
                try:
                    installed_policy()
                except Exception:
                    return {'deploy':False,'rollback':False,'protocol':1,'helper_digest':None,
                            'uses_original_controller':True}
                return super().capabilities()

            def __call__(self,spec,*,checkpoint):
                installed_policy()
                return super().__call__(spec,checkpoint=checkpoint)
        runner=FixedRuntimeRunner(github_fetch=fetch,archive_loader=archive)
        observer=ReleaseObserver(policy,environ.get('CENTRAL_RELEASE_OBSERVER_DATABASE_URL'),
            database_factory=database_factory,system=system,state_dir=state_dir,clock=clock,
            installation_check=installed_policy)
        return ReleaseManager(state_dir=state_dir,github_fetch=fetch,authority_loader=authority_loader,
            observe=observer,runner=runner,policy=ReleasePolicy(**{key:policy[key] for key in
                ('enabled','github_read_approved','execution_enabled','ttl_seconds')}),clock=clock)
    except Exception:
        return disabled()


def inspect_installation(environ, *, database_factory=None, system=None):
    """Read-only local baseline proposal; never grants ownership or enables it."""
    OriginalControllerRunner._installed()
    def installed_hash(path):
        trusted_file(path)
        return hashlib.sha256(path.read_bytes()).hexdigest()
    helpers={name:installed_hash(CONTROLLER_PATH.parent/name) for name in HELPERS}
    if helpers['controller.py']!=CONTROLLER_HASH:
        raise ReleaseError('controller_unavailable')
    probe=system or SystemProbe()
    units={name:installed_hash(Path(probe.unit(name)['FragmentPath']))
           for name in UNITS.values()}
    with closing(observer_database(environ.get('CENTRAL_RELEASE_OBSERVER_DATABASE_URL'),database_factory)) as db:
        validate_release_role(db)
        with db.transaction():
            db.execute('SET TRANSACTION READ ONLY')
            lineage=db.one('SELECT history_id,ownership_epoch,publication_owner FROM xcontrol.central_release_lineage WHERE id=1')
            fingerprint=schema_hash(db)
    if not lineage:
        raise ReleaseError('observation_unavailable')
    return {'version':1,'enabled':False,'github_read_approved':False,'execution_enabled':False,
            'ttl_seconds':180,'history_id':lineage['history_id'],'schema_hash':fingerprint,
            'launcher_hash':installed_hash(LAUNCHER_PATH),
            'manager_source_hash':package_hash(),'unit_hashes':units,'helper_hashes':helpers}


def main(argv=None):
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('inspect-installation',))
    parser.parse_args(argv)
    if os.name!='posix' or not hasattr(os,'geteuid') or os.geteuid()!=0:
        parser.error('A separately installed root maintenance service is required')
    try:
        result=inspect_installation(os.environ)
        print(json.dumps(result,sort_keys=True))
        return 0
    except Exception:
        print(json.dumps({'state':'unavailable','error_code':'observation_unavailable'}))
        return 1


if __name__=='__main__':
    raise SystemExit(main())
