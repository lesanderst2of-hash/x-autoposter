"""Durable central jobs, bounded provider calls and independent inventory publication."""
import argparse
from contextlib import contextmanager, nullcontext
import json
import os
import signal
import threading
import time

from .central_control import CentralControlError, Store
from .central_runtime import control_enabled
from .database import Database
from .util import now_utc


JOB_MODULES = {'collect_tikhub': None, 'build_topics': 'topics', 'generate_text': 'gemini_text',
    'audit_text': 'gemini_text', 'generate_image': 'gemini_image', 'host_media': 'media',
    'review_image': 'media', 'approve_draft': 'drafts', 'edit_draft': 'drafts', 'freeze_draft': 'drafts',
    'publish_inventory': 'buffer', 'publish_now': 'buffer', 'publish_studio': 'buffer', 'reconcile': 'buffer', 'edit_remote': 'buffer', 'cancel_remote': 'buffer',
    'apply_config': 'configuration', 'service_action': 'server', 'backup': 'backups', 'verify_backup': 'backups',
    'credential_change': 'configuration', 'release_preflight': 'deployment', 'deploy_release': 'deployment', 'rollback_release': 'deployment'}


def tick(store, *, clock=now_utc, max_tasks=1, workflow=None, keepalive=False, kinds=None, lane='business', observe_runtime=True):
    if type(max_tasks) is not int or not 1 <= max_tasks <= 20:
        raise CentralControlError('invalid_task_limit')
    store.recover_expired(clock())
    module = 'publisher' if lane == 'publisher' else 'server' if lane == 'management' else 'central_worker'
    from .central_observability import observe
    if observe_runtime:
        details = observe(store, lane=lane, pipeline=getattr(workflow, 'pipeline', None),
                          config_path=getattr(workflow, 'config_path', None), environ=getattr(workflow, 'environ', None),
                          maintenance=getattr(workflow, 'maintenance', None))
        store.heartbeat(module=module, status='ok', now=clock(), details=details)
    completed = []
    for _ in range(max_tasks):
        task = store.claim(now=clock(), lease_seconds=300, kinds=kinds)
        if task is None:
            break
        if task['kind'] == 'diagnostic_snapshot':
            completed.append(store.finish(task_id=task['id'], lease_token=task['lease_token'], now=clock()))
            continue
        try:
            if workflow is None:
                result, error = None, 'capability_unavailable'
            else:
                started = time.monotonic()
                with lease_keepalive(store, task, clock=clock, module=module) if keepalive else nullcontext():
                    result, error = workflow.execute(task), None
                result['execution_seconds'] = round(time.monotonic() - started, 3)
        except Exception as exc:
            # Supplier messages may echo credentials or source text. Persist
            # fixed codes only, and never automatically retry paid operations.
            candidate = getattr(exc, 'code', '')
            uncertain = getattr(exc, 'uncertain', False) or getattr(exc, 'unknown', False) or getattr(exc, 'receipt', {}).get('cost_status') == 'unknown'
            error = 'external_result_unknown' if uncertain else candidate
            from .central_control import TASK_ERRORS
            if error not in TASK_ERRORS:
                error = 'content_rejected' if candidate in {'unsupported_claim', 'overlength', 'invalid_draft'} else 'task_failed'
            result = None
        try:
            finished = store.finish_result(task_id=task['id'], lease_token=task['lease_token'],
                now=clock(), result=result, error_code=error)
            completed.append(finished)
            observed_module = 'tikhub_' + task['payload'].get('platform', '') if task['kind'] == 'collect_tikhub' else JOB_MODULES.get(task['kind'])
            if observed_module:
                outcome_error = error or ('provider_rejected' if result and result.get('error_code') else None)
                store.heartbeat(module=observed_module, status='error' if outcome_error else 'ok',
                    now=clock(), error_code=outcome_error, details={'observation': 'last_task',
                    'task_id': task['id'], 'kind': task['kind'], 'task_status': finished['status']})
        except CentralControlError as exc:
            # A late executor cannot overwrite a recovered/cancelled task.
            if exc.code != 'lease_lost':
                raise
            completed.append({'id': task['id'], 'status': 'lease_lost'})
    return {'state': 'ready', 'completed': completed, 'external_calls': 0 if workflow is None else None}


@contextmanager
def lease_keepalive(store, task, *, clock=now_utc, module='central_worker'):
    """Independent connection: never share a driver connection across threads."""
    stop = threading.Event()
    def pulse():
        db = None
        try:
            db = Database(store.db.url)
            if db.pg:
                from .central_runtime import validate_worker_role
                validate_worker_role(db)
            keeper = Store(db)
            keeper.prefix = store.prefix
            while not stop.wait(15):
                keeper.renew(task_id=task['id'], lease_token=task['lease_token'], now=clock(), lease_seconds=300)
                keeper.heartbeat(module=module, status='ok', now=clock())
        except Exception:
            # Do not extend a lost lease. The handler's next guard/result CAS
            # will fail closed; raw driver text never reaches application logs.
            stop.set()
        finally:
            if db is not None:
                db.close()
    thread = threading.Thread(target=pulse, daemon=True, name='central-lease')
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=2)


def make_workflow(store, args):
    from .central_workflow import Workflow
    from .config import load
    from .pipeline import Pipeline
    from .transport import HTTP
    from .buffer import Buffer
    cfg = load(args.config)
    http = HTTP()
    required = ['BUFFER_API_KEY', 'BUFFER_ORGANIZATION_ID', 'BUFFER_CHANNEL_ID']
    publisher = Buffer(*(os.environ[k] for k in required), http, store.db, cfg, clock=now_utc) if not args.local_db and all(os.environ.get(k) for k in required) else None
    pipeline = Pipeline(cfg, store.db, None, None, publisher, http, clock=now_utc)
    from .central_maintenance import MaintenanceClient
    manager = MaintenanceClient(os.environ.get('CENTRAL_MANAGER_SOCKET', '/run/x-central-manager/control.sock'))
    return Workflow(store, pipeline=pipeline, config_path=args.applied_config, maintenance=manager,
                    legacy_config_path=args.config, environ={} if args.local_db else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'tick', 'serve'))
    parser.add_argument('--local-db', help='Isolated SQLite fixture; ignores DATABASE_URL')
    parser.add_argument('--initialize-local', action='store_true')
    parser.add_argument('--execute-jobs', action='store_true', help='Allow installed job handlers, still subject to central policy/budgets')
    parser.add_argument('--lane', choices=('all','business','publisher','management'), default='business')
    parser.add_argument('--config', default='/var/lib/xautoposter/config/settings.json')
    parser.add_argument('--applied-config', default='/var/lib/xautoposter/config/central.json')
    parser.add_argument('--max-tasks', type=int, default=1)
    parser.add_argument('--poll-seconds', type=float, default=2)
    args = parser.parse_args(argv)
    db = None
    stop = threading.Event()
    try:
        if args.initialize_local and not args.local_db:
            raise CentralControlError('explicit_local_database_required')
        if not args.local_db and not control_enabled():
            print(json.dumps({'state': 'disabled', 'external_calls': 0}))
            return 0
        if args.execute_jobs and not args.local_db and os.environ.get('CENTRAL_JOBS_ENABLED') != 'true':
            raise CentralControlError('central_configuration_invalid')
        if not 1 <= args.poll_seconds <= 30:
            raise CentralControlError('invalid_limit')
        url = 'sqlite:///' + args.local_db if args.local_db else os.environ.get(
            'CENTRAL_WORKER_DATABASE_URL' if args.execute_jobs else 'DATABASE_URL')
        if not url:
            raise CentralControlError('central_database_not_configured')
        if not args.local_db and not url.startswith(('postgresql://', 'postgres://')):
            raise CentralControlError('central_configuration_invalid')
        if args.execute_jobs and not args.local_db and os.environ.get('DATABASE_URL') not in (None, '', url):
            # A restricted connection is insufficient when the same process
            # still receives a legacy administrator credential in its env.
            raise CentralControlError('central_configuration_invalid')
        db = Database(url)
        if args.execute_jobs and not args.local_db:
            from .central_runtime import validate_worker_role
            validate_worker_role(db)
        store = Store(db)
        if args.initialize_local:
            store.initialize_local()
            if args.execute_jobs:
                from .central_content import Store as ContentStore
                db.initialize()
                ContentStore(db).initialize_local()
        workflow = make_workflow(store, args) if args.execute_jobs else None
        from .central_control import TASK_KINDS
        lanes = {'publisher': {'publish_inventory','publish_now','publish_studio','edit_remote','cancel_remote'},
                 'management': {'service_action','backup','verify_backup','apply_config','connection_test','set_runtime_pause','credential_change','release_preflight','deploy_release','rollback_release'}}
        lanes['business'] = set(TASK_KINDS) - lanes['publisher'] - lanes['management']
        kinds = sorted(TASK_KINDS if args.lane == 'all' else lanes[args.lane])
        if args.action == 'status':
            print(json.dumps(store.state(now_utc()), ensure_ascii=False, allow_nan=False))
            return 0
        if args.action == 'tick':
            print(json.dumps(tick(store, max_tasks=args.max_tasks, workflow=workflow, keepalive=args.execute_jobs, kinds=kinds, lane=args.lane), ensure_ascii=False, allow_nan=False))
            return 0
        if args.local_db:
            # Never accidentally turn a fixture into an unbounded real runner.
            raise CentralControlError('central_configuration_invalid')
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        last_report, last_plan, last_observation = 0, 0, 0
        while not stop.is_set():
            if workflow is not None and args.lane in ('all','business') and time.monotonic() - last_plan >= 15:
                from .central_planner import plan
                plan(store)
                last_plan = time.monotonic()
            observe_now = time.monotonic() - last_observation >= 15
            result = tick(store, max_tasks=1, workflow=workflow, keepalive=args.execute_jobs, kinds=kinds, lane=args.lane, observe_runtime=observe_now)
            if observe_now:
                last_observation = time.monotonic()
            if result['completed'] or time.monotonic() - last_report >= 30:
                print(json.dumps({'state': result['state'], 'completed': [
                    {'id': t['id'], 'status': t['status']} for t in result['completed']]}), flush=True)
                last_report = time.monotonic()
            stop.wait(args.poll_seconds)
        return 0
    except Exception as error:
        code = error.code if isinstance(error, CentralControlError) else 'central_control_unavailable'
        print(json.dumps({'state': 'unavailable', 'error': code, 'external_calls': 0}))
        return 2
    finally:
        if db is not None:
            db.close()


if __name__ == '__main__':
    raise SystemExit(main())
