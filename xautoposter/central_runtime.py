"""Opt-in final gate for new Buffer submissions; reads never depend on it."""

import os

from .ai import BudgetExceeded
from .central_control import CentralControlError, Store, identity
from .util import parse_date


class CentralSubmissionBlocked(BudgetExceeded):
    safe_message = "Central publication control prevents new submissions; inspect the console"


def control_enabled(environ=None):
    values = os.environ if environ is None else environ
    value = values.get("CENTRAL_CONTROL_ENABLED", "false")
    if value not in ("false", "true"):
        raise CentralControlError("central_configuration_invalid")
    return value == "true"


def require_new_submission(db, now, *, environ=None, submission_context=None, mutation_kind='publish_inventory', mutation_input=None):
    """A disabled rollout preserves the existing gate; enabled failures close it.

    This check is immediately before each mutation, including media fallbacks.
    It does not cancel in-flight HTTP requests or remote scheduled posts. A
    separate local-only cost ledger is deliberately NOT accepted as authority
    when it has no installed central control schema.
    """
    try:
        if not control_enabled(environ):
            return
        store = Store(db)
        if not db.one(f'SELECT id FROM {store.table("control")} WHERE id=1'):
            raise CentralSubmissionBlocked('central_control_unavailable')
        if not isinstance(submission_context, dict) or set(submission_context) != {'task_id', 'lease_token'}:
            raise CentralSubmissionBlocked('central_publisher_ownership_required')
        identity(submission_context['task_id'])
        identity(submission_context['lease_token'])
        task = db.one(f'SELECT kind,status,lease_token,lease_expires_at,cancel_requested,config_version,created_at,payload_json '
                      f'FROM {store.table("tasks")} WHERE id=?', (submission_context['task_id'],))
        cfg = store.config_state()
        if (not task or task['kind'] != mutation_kind or mutation_kind not in {'publish_inventory','edit_remote','cancel_remote','publish_now','publish_studio'} or task['status'] != 'running'
                or task['lease_token'] != submission_context['lease_token'] or task['cancel_requested']
                or parse_date(task['lease_expires_at']) is None or parse_date(task['lease_expires_at']) <= now
                or mutation_kind != 'cancel_remote' and task['config_version'] != cfg['applied_version']):
            raise CentralSubmissionBlocked('central_publisher_lease_lost')
        if (cfg['applied']['automation']['publication_scope'] == 'studio_only'
                and mutation_kind in ('publish_inventory', 'publish_now')):
            raise CentralSubmissionBlocked('central_publication_scope_mismatch')
        if mutation_kind == 'publish_studio':
            import json
            from .manual_publication import allowed
            from .studio_publishing import require_http_intent
            if not allowed(environ):
                raise CentralSubmissionBlocked('central_publication_scope_mismatch')
            require_http_intent(db, {'id': submission_context['task_id'],
                'lease_token': submission_context['lease_token'], 'payload': json.loads(task['payload_json'])}, now, mutation_input)
        if mutation_kind == 'publish_now':
            _require_share_now(task, mutation_input)
        if mutation_input is not None and mutation_kind in {'edit_remote','cancel_remote'}:
            import json
            from .util import iso
            payload = json.loads(task['payload_json'])
            if mutation_kind == 'cancel_remote':
                expected = {'id': payload.get('remote_id')}
            else:
                patch = payload.get('patch', {})
                due = parse_date(patch.get('due_at'))
                if due is None or set(patch) != {'due_at'}:
                    raise CentralSubmissionBlocked('central_remote_intent_mismatch')
                expected = {'id': payload.get('remote_id'), 'dueAt': iso(due), 'mode': 'customScheduled'}
            if mutation_input != expected:
                raise CentralSubmissionBlocked('central_remote_intent_mismatch')
        if mutation_kind == 'cancel_remote':
            # Explicit owner recovery after a stop may retract accepted remote
            # schedules; it cannot reuse a task queued before that stop.
            publication = db.one(f'SELECT desired_paused,updated_at FROM {store.table("control")} WHERE id=1')
            global_state = db.one(f'SELECT desired_paused,updated_at FROM {store.table("switches")} WHERE module=\'global\'')
            if not publication or not global_state:
                raise CentralSubmissionBlocked('central_control_unavailable')
            for state in (publication, global_state):
                if state['desired_paused'] and parse_date(task['created_at']) < parse_date(state['updated_at']):
                    raise CentralSubmissionBlocked('central_cancel_confirmation_stale')
        elif not store.publication_guard(now):
            raise CentralSubmissionBlocked('central_publication_paused')
    except CentralSubmissionBlocked:
        raise
    except Exception:
        # Never leak SQL, connection strings, role names or raw driver errors.
        raise CentralSubmissionBlocked("central_control_unavailable") from None


def _require_share_now(task, mutation_input):
    """A publish_now lease may only send Buffer's shareNow mode, never a content edit."""
    import json
    try:
        payload = json.loads(task['payload_json'])
    except (TypeError, ValueError):
        raise CentralSubmissionBlocked('central_remote_intent_mismatch') from None
    if (not isinstance(mutation_input, dict) or set(payload) != {'post_id'}
            or mutation_input.get('mode') != 'shareNow'
            or mutation_input.get('schedulingType') != 'automatic'
            or 'dueAt' in mutation_input
            or mutation_input.get('saveToDraft') not in (None, False)
            or mutation_input.get('needsApproval') not in (None, False)):
        raise CentralSubmissionBlocked('central_remote_intent_mismatch')
    if 'id' in mutation_input:
        if set(mutation_input) - {'id', 'mode', 'schedulingType'}:
            raise CentralSubmissionBlocked('central_remote_intent_mismatch')
        return
    if (not isinstance(mutation_input.get('text'), str) or not mutation_input.get('text')
            or not mutation_input.get('channelId') or 'id' in mutation_input):
        raise CentralSubmissionBlocked('central_remote_intent_mismatch')


def validate_worker_role(db):
    """Reject privileged production logins rather than relying on SET ROLE alone."""
    if not db.pg:
        return
    role = db.one("SELECT session_user AS name,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname=session_user")
    membership = db.one("SELECT pg_has_role(session_user,'xcontrol_worker','MEMBER') AS worker,pg_has_role(session_user,'xcontrol_operator','MEMBER') AS operator,EXISTS(SELECT FROM pg_roles r WHERE r.rolname IN ('xcontrol_manager','xcontrol_credential_manager') AND pg_has_role(session_user,r.oid,'MEMBER')) AS manager")
    privileged = db.one("SELECT EXISTS(SELECT FROM pg_roles r WHERE pg_has_role(session_user,r.oid,'MEMBER') AND (r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole)) AS unsafe")
    if (not role or privileged['unsafe'] or any(role[k] for k in ('rolsuper','rolbypassrls','rolcreatedb','rolcreaterole'))
            or not membership['worker'] or membership['operator'] or membership['manager']):
        raise CentralControlError('central_configuration_invalid')
    db.execute('SET ROLE xcontrol_worker')
