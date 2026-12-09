"""Bounded central jobs. Slow providers never hold the publisher lock/SQL transaction."""
import copy
import json
import math
import os
import uuid

from .central_config import validate_config, write_applied_snapshot, credential_state
from .central_content import Store as ContentStore, fingerprint, source_text, central_policy_hash, zhihu_resource
from .gemini import GeminiClient, validate_draft as gemini_draft
from .tikhub import TikHubClient, CollectionLimits
from .transport import HTTP
from .util import now_utc


class WorkflowError(ValueError):
    def __init__(self, code, *, uncertain=False):
        self.code, self.uncertain = code, uncertain
        super().__init__(code)


def operation_uuid(value):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'central:' + value))


class CallBudget:
    """Global day/month reservations; unconfirmed requests retain their cost."""
    def __init__(self, control, cfg, task, *, provider, guard, clock=now_utc):
        self.control, self.cfg, self.task = control, cfg, task
        self.provider, self.guard, self.clock = provider, guard, clock
        self.reservations = {}

    def reserve(self, operation_id, category, amount_usd):
        amount = math.ceil(amount_usd * 1_000_000)
        limits = self.cfg['budget']
        if amount <= 0 or amount > limits['per_call_micros']:
            raise WorkflowError('budget_exceeded')
        self.guard()
        rid = operation_uuid(operation_id + ':cost')
        # A task lease guarantees a single current caller; repeating any paid
        # operation with a durable previous reservation is prohibited.
        pair = self.control.reserve_call_budget(reservation_id=rid, provider=self.provider,
            amount_micros=amount, daily_limit_micros=limits['daily_micros'],
            monthly_limit_micros=limits['monthly_micros'], now=self.clock(), task_id=self.task['id'])
        if not pair['reserved_new']:
            raise WorkflowError('external_result_unknown', uncertain=True)
        ids = [pair['daily_id'], pair['monthly_id']]
        self.reservations[operation_id] = ids
        # Check the authoritative lease and emergency stop once more after the
        # budget transaction and immediately before transport receives control.
        try:
            self.guard()
        except Exception:
            for rid in ids:
                self.control.settle_budget(reservation_id=rid, actual_micros=0, now=self.clock())
            raise
        return True

    def settle(self, operation_id, amount_usd, usage):
        amount = math.ceil(amount_usd * 1_000_000)
        for rid in self.reservations[operation_id]:
            self.control.settle_budget(reservation_id=rid, actual_micros=amount, now=self.clock())

    def unknown(self, operation_id, reason):
        for rid in self.reservations[operation_id]:
            self.control.settle_budget(reservation_id=rid, actual_micros=None, now=self.clock(), uncertain=True)


def gemini_evidence(evidence):
    sources = []
    for source in evidence['sources']:
        author = source.get('author', '')
        if isinstance(author, dict):
            author = author.get('handle') or author.get('name') or author.get('id') or ''
        sources.append({k: source[k] for k in ('id', 'url', 'platform', 'published_at', 'title') if k in source})
        sources[-1].update(text=source.get('title', '') + '\n' + source_text(source), author=author)
    return {'id': evidence['id'], 'version': evidence['topic_revision'], 'sources': sources}


def legacy_claims(draft):
    return [{'statement': c['statement'], 'source_id': q['source_id'], 'quote': q['text']}
            for c in draft['claims'] for q in c['quotes']]


def provider_draft(row, evidence, policy):
    claims = [{'statement': c['statement'], 'source_ids': [c['source_id']],
               'quotes': [{'source_id': c['source_id'], 'text': c['quote']}]}
              for c in row['claims']]
    return gemini_draft({'body': row['body'], 'hashtags': row['hashtags'], 'claims': claims,
        'uncertainties': (row.get('generation') or {}).get('uncertainties', []),
        'image_prompt': (row.get('generation') or {}).get('image_prompt', ''),
        'content_type': 'hotspot_explainer'}, gemini_evidence(evidence), policy)


class Workflow:
    def __init__(self, control, *, clock=now_utc, environ=None, pipeline=None,
                 http_factory=HTTP, gemini_factory=GeminiClient, tikhub_factory=TikHubClient,
                 config_path='/var/lib/xautoposter/config/central.json', maintenance=None, legacy_config_path=None):
        self.control, self.content, self.clock = control, ContentStore(control.db), clock
        self.environ = os.environ if environ is None else environ
        self.pipeline, self.http_factory = pipeline, http_factory
        self.gemini_factory, self.tikhub_factory = gemini_factory, tikhub_factory
        self.config_path, self.maintenance = config_path, maintenance
        self.legacy_config_path = legacy_config_path

    def _lease(self, task):
        # Read-only check: the lease is validated again before saving completion.
        row = self.control.db.one(f'SELECT status,lease_token,lease_expires_at,cancel_requested FROM '
            f'{self.control.table("tasks")} WHERE id=?', (task['id'],))
        from .util import parse_date
        if (not row or row['status'] != 'running' or row['lease_token'] != task['lease_token']
                or parse_date(row['lease_expires_at']) <= self.clock() or row['cancel_requested']):
            raise WorkflowError('lease_lost')

    def _guard(self, task, cfg, module, action):
        self._lease(task)
        if action == 'generate' and task['kind'] in {'audit_text', 'generate_image'}:
            row = self.content.current(task['payload'].get('draft_id'))
            if (row['revision'] != task['payload'].get('expected_revision') or row['status'] != 'editing' or row['frozen']):
                raise WorkflowError('content_rejected')
            self.content.evidence(row['evidence_id'], self.clock())
        if not self.control.side_effect_guard(module=module, action=action, now=self.clock(),
                config_version=task.get('config_version')):
            raise WorkflowError('module_paused')
        if action == 'collect' and not cfg['tikhub']['enabled'] or action == 'generate' and not cfg['gemini']['enabled']:
            raise WorkflowError('module_paused')

    def _client(self, task, cfg, *, audit=False, image=False):
        settings = cfg['gemini']
        model = settings['image_model' if image else 'audit_model' if audit else 'text_model']
        key = self.environ.get('GEMINI_API_KEY')
        if not key:
            raise WorkflowError('credentials_missing')
        if not model:
            raise WorkflowError('configuration_invalid')
        module = 'gemini_image' if image else 'gemini_text'
        budget = CallBudget(self.control, cfg, task, provider=module,
            guard=lambda: self._guard(task, cfg, module, 'generate'), clock=self.clock)
        rates = settings['rates'].get(model, settings['rates'] if settings['rates'].get('model') == model else None)
        return self.gemini_factory(key, model, transport=self.http_factory(timeout=settings['timeout_seconds'],
            max_bytes=16_000_000 if image else 2_000_000), timeout=settings['timeout_seconds'],
            max_output_tokens=settings['max_output_tokens'], temperature=settings['temperature'], rates=rates, budget=budget)

    def _config(self, task):
        state = self.control.config_state()
        if (not state['applied'] or state['desired_version'] != state['applied_version'] or
                task.get('config_version') != state['applied_version']):
            raise WorkflowError('configuration_not_applied')
        cfg = validate_config(state['applied'])
        if self.environ.get('CENTRAL_CONTROL_ENABLED') == 'true':
            from pathlib import Path
            path = Path(self.config_path)
            try:
                if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
                    raise ValueError
                disk = json.loads(path.read_text(encoding='utf-8'))
                if disk != {'version': state['applied_version'], 'configuration': cfg}:
                    raise ValueError
            except (OSError, ValueError, TypeError):
                raise WorkflowError('configuration_not_applied') from None
        return cfg

    def execute(self, task):
        kind, payload = task['kind'], task.get('payload', {})
        self._lease(task)
        if kind == 'apply_config':
            return self.apply_configuration(task)
        if kind in {'service_action', 'backup', 'verify_backup', 'credential_change', 'release_preflight', 'deploy_release', 'rollback_release'}:
            if self.maintenance is None:
                raise WorkflowError('capability_unavailable')
            return self.maintenance.execute(task['kind'], task['payload'], now=self.clock(), request_id=task['id'])
        if kind == 'set_runtime_pause':
            if type(payload.get('force')) is not bool:
                raise WorkflowError('configuration_invalid')
            self.control.db.set_paused(payload['force'], 'Central owner request ' + task['id'], self.clock())
            actual = self.control.db.paused()
            if bool(actual['paused']) != payload['force']:
                raise WorkflowError('task_failed')
            return {'legacy_paused': bool(actual['paused']), 'readback_verified': True,
                    'central_pause_changed': False}
        if kind == 'connection_test':
            if payload.get('action') == 'inspect_remote':
                if not self.pipeline or not self.pipeline.publisher:
                    raise WorkflowError('credentials_missing')
                from .central_remote import RemoteManager
                manager = RemoteManager(self.pipeline, task, clock=self.clock)
                local = self.control.db.one(f'SELECT buffer_id FROM {self.content.core_prefix}posts WHERE id=?',
                                            (payload.get('post_id'),))
                if not local or not local['buffer_id']:
                    raise WorkflowError('content_rejected')
                return manager.inspect(local['buffer_id'])
            return {'credentials': credential_state(self.environ), 'status': 'configured_unverified',
                    'external_calls': 0, 'notice': 'Credential presence does not prove authentication or balance'}
        if kind in {'edit_remote','cancel_remote'}:
            if not self.pipeline or not self.pipeline.publisher or self.environ.get('CENTRAL_REMOTE_MANAGEMENT_ENABLED') != 'true':
                raise WorkflowError('capability_unavailable')
            if kind == 'edit_remote':
                cfg = self._config(task)
                self._guard(task, cfg, 'buffer', 'publish')
            else:
                self._lease(task)
            from .central_remote import RemoteManager
            publisher = self.pipeline.publisher
            publisher.central_submission_context = {'task_id': task['id'], 'lease_token': task['lease_token']}
            try:
                return RemoteManager(self.pipeline, task, clock=self.clock).execute(kind, payload)
            finally:
                publisher.central_submission_context = None
        cfg = self._config(task)
        if self.pipeline is not None and self.legacy_config_path:
            from .config import load
            self.pipeline.cfg = load(self.legacy_config_path)
        if kind in {'sync_postbox', 'approve_postbox', 'reject_postbox'}:
            return self.postbox(task, cfg)
        if kind == 'collect_tikhub':
            return self.collect(task, cfg)
        if kind == 'build_topics':
            from .topics import build_topics
            sources = self.content.sources(limit=500)
            history_rows = self.control.db.rows(f'SELECT * FROM {self.content.table("topics")} ORDER BY id LIMIT 10000')
            history = []
            core = self.content.core_prefix
            covered = {p['topic_id'] for p in self.control.db.rows(f'SELECT topic_id FROM {core}posts')}
            for old in history_rows:
                history.append({**json.loads(old['payload_json']), 'version': old['revision'],
                                'covered': old['id'] in covered})
            # Two independently timed metric samples are required for growth.
            posts = []
            for source in sources:
                samples = source.get('metric_history') or [{'observed_at': source['observed_at'], 'metrics': source['metrics']}]
                posts.extend({**source, 'text': source['body'], **sample} for sample in samples)
            groups = self.control.db.rows(f'SELECT source_id,group_key,group_label FROM {self.content.table("topic_rules")}')
            source_group = {r['source_id']: r for r in groups}
            topics = build_topics(posts, now=self.clock().timestamp(), history=history,
                config={'blocked_topic_ids': [r['id'] for r in history_rows if r['status'] == 'blocked'],
                        'pinned_topic_ids': [r['id'] for r in history_rows if r['status'] == 'pinned'],
                        'manual_groups': {r['source_id']: r['group_key'] for r in groups}})
            saved = []
            indexed = {r['id']: r for r in history_rows}
            for topic in topics:
                owner_group = [source_group[s] for s in topic['source_ids'] if s in source_group]
                if owner_group and all(r['group_key'] == owner_group[0]['group_key'] for r in owner_group):
                    label = owner_group[0]['group_label']
                    if label:
                        topic.update(label=label, title=label, owner_label=label)
                old = indexed.get(topic['id'])
                previous = json.loads(old['payload_json']) if old else None
                if not topic.get('owner_label') and previous and previous.get('owner_label'):
                    topic.update(label=previous['owner_label'], title=previous['owner_label'], owner_label=previous['owner_label'])
                if old and previous.get('content_version') == topic['content_version'] and old['label'] == topic['label']:
                    # Ranking/metric refresh does not change approved factual input.
                    self.control.db.execute(f'UPDATE {self.content.table("topics")} SET payload_json=?,updated_at=? '
                        'WHERE id=? AND revision=?', (json.dumps(topic, ensure_ascii=False), self.clock().isoformat(),
                        topic['id'], old['revision']))
                    continue
                saved.append(self.content.put_topic(topic['id'], topic['label'], topic, self.clock(),
                    expected_revision=old['revision'] if old else None, status=old['status'] if old else 'active'))
            return {'input_sources': len(posts), 'topics': len(topics), 'updated': len(saved), 'external_calls': 0}
        if kind == 'generate_text':
            self._guard(task, cfg, 'gemini_text', 'generate')
            eid = payload.get('evidence_id')
            if eid:
                evidence = self.content.evidence(eid, self.clock())
            else:
                topic = self.control.db.one(f'SELECT * FROM {self.content.table("topics")} WHERE id=?', (payload.get('topic_id'),))
                if not topic or topic['status'] == 'blocked':
                    raise WorkflowError('content_rejected')
                data = json.loads(topic['payload_json'])
                if data.get('writable') is False:
                    raise WorkflowError('content_rejected')
                evidence = self.content.freeze_evidence(topic['id'], topic['revision'], data['source_ids'], self.clock())
            generated = self._client(task, cfg).generate(gemini_evidence(evidence), cfg['gemini'], task['id'])
            self._lease(task)
            draft = generated['draft']
            row = self.content.save_draft(evidence_id=evidence['id'], body=draft['body'],
                hashtags=draft['hashtags'], claims=legacy_claims(draft), config_hash=fingerprint(cfg),
                now=self.clock(), maximum=cfg['gemini']['max_weighted_length'],
                maximum_tags=cfg['gemini']['max_hashtags'], generation=draft,
                creation_id=operation_uuid(task['id'] + ':draft'))
            return {'draft_id': row['id'], 'revision': row['revision'], 'status': row['status'],
                    'cost_status': generated['cost_status'], 'cost_usd': generated['cost_usd']}
        if kind in {'audit_text', 'edit_draft', 'approve_draft', 'freeze_draft', 'generate_image', 'host_media', 'review_image'}:
            return self.draft_action(task, cfg)
        if kind in {'edit_topic','merge_topics','split_topic','block_source'}:
            return self.topic_action(task)
        if kind == 'cancel_local':
            if not self.pipeline or not self.pipeline.publisher:
                raise WorkflowError('capability_unavailable')
            # The same publisher lock prevents cancel/claim races. Remote
            # accepted/unknown posts require separate supplier reconciliation.
            with self.control.db.lock() as acquired:
                if not acquired:
                    raise WorkflowError('module_paused')
                core = self.content.core_prefix
                changed = self.control.db.execute(f'UPDATE {core}posts SET status=\'cancelled\',updated_at=?,error=? '
                    'WHERE id=? AND status=\'ready\' AND buffer_id IS NULL',
                    (self.clock().isoformat(), 'Cancelled by central owner', payload.get('post_id'))).rowcount
                if changed != 1:
                    raise WorkflowError('content_rejected')
            return {'post_id': payload['post_id'], 'status': 'cancelled', 'remote_operations': 0}
        if kind == 'publish_studio':
            if not self.pipeline or self.environ.get('AUTOPOST_ENABLED') != 'true':
                raise WorkflowError('module_paused')
            self._guard(task, cfg, 'publisher', 'publish')
            from .studio_publishing import execute
            return execute(self.pipeline, task, self.clock, environ=self.environ)
        if kind == 'publish_now':
            if cfg['automation']['publication_scope'] == 'studio_only':
                raise WorkflowError('module_paused')
            if not self.pipeline or self.environ.get('AUTOPOST_ENABLED') != 'true':
                raise WorkflowError('module_paused')
            self._guard(task, cfg, 'publisher', 'publish')
            publisher = self.pipeline.publisher
            if publisher is None:
                raise WorkflowError('credentials_missing')
            from .publish_now import publish_now
            publisher.central_submission_context = {'task_id': task['id'], 'lease_token': task['lease_token']}
            try:
                return publish_now(self.pipeline, task, self.clock)
            finally:
                publisher.central_submission_context = None
        if kind == 'publish_inventory':
            if cfg['automation']['publication_scope'] == 'studio_only':
                raise WorkflowError('module_paused')
            if not self.pipeline or self.environ.get('AUTOPOST_ENABLED') != 'true':
                raise WorkflowError('module_paused')
            self._guard(task, cfg, 'publisher', 'publish')
            publisher = self.pipeline.publisher
            if publisher is None:
                raise WorkflowError('credentials_missing')
            publisher.central_submission_context = {'task_id': task['id'], 'lease_token': task['lease_token']}
            try:
                result = self.pipeline.run(self.clock(), run_id=task['id'], inventory_only=True)
            finally:
                publisher.central_submission_context = None
            return {k: result[k] for k in ('status', 'submitted', 'queue_size', 'available_slots') if k in result}
        if kind == 'reconcile':
            if not self.pipeline:
                raise WorkflowError('capability_unavailable')
            from datetime import timedelta
            # Reconciliation is read-only at the supplier and remains allowed
            # during emergency stops. It never consumes ready inventory.
            with self.control.db.lock() as acquired:
                if not acquired:
                    raise WorkflowError('module_paused')
                snapshot = self.pipeline.publisher.snapshot(self.clock(), self.clock() - timedelta(days=7))
                self.pipeline.reconcile(snapshot, self.clock())
                from .manual_publication import allowed, refresh_receipts
                if allowed(self.environ):
                    refresh_receipts(self.pipeline, self.clock(), environ=self.environ)
            return {'status': 'reconciled', 'remote_count': len(snapshot['posts']), 'submissions': 0}
        raise WorkflowError('capability_unavailable')

    def apply_configuration(self, task):
        from pathlib import Path
        from .security import local_file_lock
        target = Path(self.config_path)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with local_file_lock(str(target) + '.lock') as acquired:
            if not acquired:
                raise WorkflowError('module_paused')
            self._lease(task)
            payload = task['payload']
            state = self.control.config_state()
            version = payload.get('version', state['desired_version'])
            if version != state['desired_version']:
                raise WorkflowError('configuration_invalid')
            cfg = validate_config(state['desired'])
            # Full legacy schedule validation precedes local/DB applied receipts.
            if 'schedule' in cfg:
                from .scheduling import validate_schedule_mode
                validate_schedule_mode(cfg['schedule'])
                if self.pipeline is None:
                    raise WorkflowError('configuration_invalid')
                from .config import validate
                legacy = copy.deepcopy(self.pipeline.cfg)
                legacy['schedule'] = cfg['schedule']
                validate(legacy)
                from pathlib import Path
                from .security import atomic_write
                from .config import load
                if not self.legacy_config_path:
                    raise WorkflowError('configuration_invalid')
                path = Path(self.legacy_config_path)
                if path.is_symlink() or any(p.is_symlink() for p in path.parents):
                    raise WorkflowError('configuration_invalid')
                self._lease(task)
                previous = path.read_text(encoding='utf-8')
                try:
                    atomic_write(path, json.dumps(legacy, ensure_ascii=False, indent=2) + '\n')
                    readback = load(path)
                    if readback != legacy:
                        raise WorkflowError('configuration_invalid')
                except Exception:
                    atomic_write(path, previous)
                    raise
                self.pipeline.cfg = readback
            write_applied_snapshot(self.config_path, cfg, version)
            self._lease(task)
            self.control.apply_config(version=version, now=self.clock())
            return {'configuration_version': version, 'readback_verified': True,
                    'credentials': credential_state(self.environ)}

    def postbox(self, task, cfg):
        from .github_postbox import GitHubClient, PostboxError, Store, sync
        def guard():
            self._lease(task)
            if not cfg['postbox']['enabled'] or not self.control.side_effect_guard(
                    module='postbox', action='collect', now=self.clock(), config_version=task['config_version']):
                raise WorkflowError('module_paused')
            return True
        guard()
        publisher = self.pipeline.publisher if self.pipeline else None
        # The administrator pins this non-secret identity after an official
        # channel read. Polling GitHub never spends a Buffer request. The normal
        # publisher still refreshes and compares the live identity before send.
        try:
            target = json.loads(self.environ['CENTRAL_POSTBOX_TARGET_JSON'])
            if (not isinstance(target, dict) or set(target) != {'account_id','channel_id'}
                    or publisher is not None and target['channel_id'] != publisher.channel):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise WorkflowError('configuration_invalid') from None
        store = Store(self.control.db, environ=self.environ, guard=guard, clock=self.clock)
        try:
            if task['kind'] == 'sync_postbox':
                token = self.environ.get('GITHUB_POSTBOX_READ_TOKEN')
                if not token:
                    raise WorkflowError('credentials_missing')
                reader = GitHubClient(token, before_request=guard)
                cleanup = None
                if self.maintenance:
                    from .central_postbox_runtime import PostboxCleanupProxy
                    cleanup = PostboxCleanupProxy(self.maintenance, reader, task, clock=self.clock)
                return sync(self.control, cfg=cfg, target=target, clock=self.clock,
                    environ=self.environ, client=reader, cleanup_client=cleanup, guard=guard)
            payload = task['payload']
            kwargs = {'owner': task['actor'], 'now': self.clock(),
                'command_task_id': task['id'], 'lease_token': task['lease_token']}
            if task['kind'] == 'approve_postbox':
                return store.accept(payload['post_id'], payload['expected_revision'], target=target,
                    config_version=task['config_version'], **kwargs)
            return store.reject(payload['post_id'], payload['expected_revision'], **kwargs)
        except PostboxError as error:
            if error.unknown:
                raise WorkflowError('external_result_unknown', uncertain=True) from None
            raise WorkflowError('content_rejected') from None

    def collect(self, task, cfg):
        platform = task['payload'].get('platform')
        settings = cfg['tikhub']['platforms'].get(platform)
        if not settings or not settings['enabled']:
            raise WorkflowError('module_paused')
        # A bounded explicit owner job may supplement a discovery result. It
        # inherits the saved cost/page limits and cannot replace them in payload.
        override = set(task['payload']) - {'platform'}
        if override:
            if override - {'mode', 'query', 'options', 'source_id'} or task['payload'].get('mode') != 'detail':
                raise WorkflowError('configuration_invalid')
            query = task['payload'].get('query')
            options = task['payload'].get('options', {})
            if (not isinstance(query, str) or not query or len(query) > 200
                    or not isinstance(options, dict)):
                raise WorkflowError('configuration_invalid')
            source_id = task['payload'].get('source_id')
            if source_id is not None:
                existing = self.control.db.one(f'SELECT s.platform,r.payload_json FROM {self.content.table("sources")} s '
                    f'JOIN {self.content.table("source_revisions")} r ON r.source_id=s.id AND r.revision=s.current_revision '
                    'WHERE s.id=?', (source_id,))
                if not existing or existing['platform'] != platform:
                    raise WorkflowError('content_rejected')
                if platform == 'zhihu':
                    expected_kind = 'question' if options.get('detail_type') == 'question_answers' else options.get('detail_type')
                    if zhihu_resource(json.loads(existing['payload_json'])) != (expected_kind, query.split(':')[-1]):
                        raise WorkflowError('content_rejected')
            settings = {**settings, 'mode': 'detail', 'query': query, 'options': options}
        key = self.environ.get('TIKHUB_API_KEY')
        if not key:
            raise WorkflowError('credentials_missing')
        module = 'tikhub_' + platform
        self._guard(task, cfg, module, 'collect')
        budget = CallBudget(self.control, cfg, task, provider='tikhub',
            guard=lambda: self._guard(task, cfg, module, 'collect'), clock=self.clock)
        count, active = 0, None
        def before_call(metadata):
            nonlocal count, active
            count += 1
            active = task['id'] + ':request:' + str(count)
            budget.reserve(active, 'tikhub', settings['cost_micros_per_call'] / 1_000_000)
        def receipt(value):
            # TikHub does not provide a confirmed per-request monetary receipt.
            # Keep the estimate reserved/unknown until supplier reconciliation.
            budget.unknown(active, value.get('error_code') or 'price_estimate_only')
        if settings['mode'] in ('popular','trends'):
            settings = {**settings, 'mode': 'hot'}
        client = self.tikhub_factory(self.http_factory(timeout=cfg['tikhub']['timeout_seconds']), key,
            before_call=before_call, record_call=receipt, clock=lambda: self.clock().timestamp())
        scope = platform + ':' + fingerprint(settings)
        batch = client.collect(platform, settings['query'], mode=settings['mode'],
            cursor=self.content.cursor(scope, self.clock()), options=settings['options'],
            limits=CollectionLimits(max_pages=settings['max_pages'], max_items=settings['max_items'],
                max_calls=settings['max_calls'], max_seconds=120, max_attempts=1), seen_ids=())
        self._lease(task)
        sources, hints = [], []
        from .security import public_url
        for post in batch.items:
            item = post.to_source()
            try:
                public_url(item.get('url'), resolve=False)
                if not item.get('body'):
                    raise ValueError()
                sources.append(item)
            except (ValueError, TypeError):
                hints.append(item)
        with self.control.db.transaction():
            for hint in hints:
                self.control.db.execute(f'INSERT INTO {self.content.table("discovery_hints")}'
                    '(id,platform,payload_json,observed_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                    'payload_json=excluded.payload_json,observed_at=excluded.observed_at',
                    (str(hint['id']), platform, json.dumps(hint, ensure_ascii=False), self.clock().isoformat()))
        counts = self.content.put_sources(sources, self.clock())
        self.content.save_cursor(scope, batch.cursor, self.clock())
        self.control.heartbeat(module=module, status='error' if batch.error_code else 'ok',
            now=self.clock(), error_code='provider_rejected' if batch.error_code else None)
        return {'platform': platform, 'input_items': len(sources), **counts, 'calls': batch.calls,
                'pages': batch.pages, 'discovery_hints': len(hints), 'duplicates': batch.duplicate_count, 'rejected': batch.rejected_count,
                'stop_reason': batch.stop_reason, 'error_code': batch.error_code, 'cost_status': 'estimate_unknown'}

    def topic_action(self, task):
        payload, kind, db, now = task['payload'], task['kind'], self.control.db, self.clock()
        with db.transaction():
            if kind == 'block_source':
                if type(payload.get('force')) is not bool:
                    raise WorkflowError('configuration_invalid')
                result = db.execute(f'UPDATE {self.content.table("sources")} SET status=? WHERE id=?',
                    ('blocked' if payload['force'] else 'active', payload.get('source_id')))
                if result.rowcount != 1:
                    raise WorkflowError('content_rejected')
                return {'source_id': payload['source_id'], 'blocked': payload['force']}
            references = payload.get('topic_ids') if kind == 'merge_topics' else [
                {'id': payload.get('topic_id'), 'revision': payload.get('expected_revision')}]
            if not isinstance(references, list) or not 1 <= len(references) <= 20:
                raise WorkflowError('configuration_invalid')
            rows = []
            for ref in sorted(references, key=lambda v: str(v.get('id'))):
                if not isinstance(ref, dict) or set(ref) != {'id','revision'}:
                    raise WorkflowError('configuration_invalid')
                row = db.one(f'SELECT * FROM {self.content.table("topics")} WHERE id=?'
                    + (' FOR UPDATE' if db.pg else ''), (ref['id'],))
                if not row or row['revision'] != ref['revision']:
                    raise WorkflowError('content_rejected')
                rows.append(row)
            if kind == 'edit_topic':
                row = rows[0]
                label, status = payload.get('label', row['label']), payload.get('status', row['status'])
                if not isinstance(label, str) or not 1 <= len(label.strip()) <= 500 or status not in {'active','pinned','blocked'}:
                    raise WorkflowError('configuration_invalid')
                value = json.loads(row['payload_json'])
                value.update(label=label, title=label, owner_label=label)
                db.execute(f'UPDATE {self.content.table("topics")} SET revision=revision+1,label=?,status=?,payload_json=?,updated_at=? WHERE id=?',
                    (label, status, json.dumps(value, ensure_ascii=False), now.isoformat(), row['id']))
                return {'topic_id': row['id'], 'revision': row['revision']+1, 'status': status}
            source_ids = sorted({sid for row in rows for sid in json.loads(row['payload_json'])['source_ids']})
            if kind == 'split_topic':
                selected = payload.get('source_ids')
                if not isinstance(selected, list) or not set(selected) < set(source_ids) or not selected:
                    raise WorkflowError('configuration_invalid')
                groups = [(selected, task['id'] + ':a'), (sorted(set(source_ids)-set(selected)), task['id'] + ':b')]
            else:
                if len(rows) < 2:
                    raise WorkflowError('configuration_invalid')
                groups = [(source_ids, task['id'])]
            for ids, group in groups:
                for source_id in ids:
                    db.execute(f'INSERT INTO {self.content.table("topic_rules")}'
                        '(source_id,group_key,group_label,operation_task_id,updated_at) VALUES(?,?,?,?,?) '
                        'ON CONFLICT(source_id) DO UPDATE SET group_key=excluded.group_key,group_label=excluded.group_label,'
                        'operation_task_id=excluded.operation_task_id,updated_at=excluded.updated_at',
                        (source_id, group, str(payload.get('label') or rows[0]['label'])[:500], task['id'], now.isoformat()))
            for row in rows:
                db.execute(f'UPDATE {self.content.table("topics")} SET revision=revision+1,status=\'blocked\',updated_at=? WHERE id=?',
                           (now.isoformat(), row['id']))
        return {'old_topics': [r['id'] for r in rows], 'new_groups': len(groups),
                'sources': len(source_ids), 'status': 'grouping_saved_rebuild_required'}

    def draft_action(self, task, cfg):
        payload, kind = task['payload'], task['kind']
        row = self.content.current(payload.get('draft_id'))
        if row['revision'] != payload.get('expected_revision'):
            raise WorkflowError('content_rejected')
        if kind in {'audit_text', 'generate_image', 'host_media', 'review_image'} and (row['status'] != 'editing' or row['frozen']):
            raise WorkflowError('content_rejected')
        evidence = self.content.evidence(row['evidence_id'], self.clock())
        if kind in {'generate_image', 'host_media', 'review_image'}:
            from .central_content_media import execute
            return execute(self, task, cfg, row, evidence)
        if kind == 'edit_draft':
            changed = {**row, **{k: payload[k] for k in ('body', 'hashtags', 'claims') if k in payload}}
            generated = provider_draft(changed, evidence, cfg['gemini'])
            saved = self.content.save_draft(evidence_id=evidence['id'], body=changed['body'],
                hashtags=changed['hashtags'], claims=changed['claims'], config_hash=fingerprint(cfg),
                now=self.clock(), draft_id=row['id'], expected_revision=row['revision'],
                image_policy=payload.get('image_policy', row['image_policy']), media=[] if payload.get('image_policy') == 'none' else row['media'],
                maximum=cfg['gemini']['max_weighted_length'], maximum_tags=cfg['gemini']['max_hashtags'], generation=generated)
            return {'draft_id': saved['id'], 'revision': saved['revision'], 'status': saved['status']}
        if kind == 'audit_text':
            draft = provider_draft(row, evidence, cfg['gemini'])
            result = self._client(task, cfg, audit=True).audit(draft, gemini_evidence(evidence), task['id'])
            self._lease(task)
            if not self.pipeline:
                raise WorkflowError('configuration_invalid')
            policy_hash = central_policy_hash(self.pipeline, cfg)
            self.content.audit(row['id'], row['revision'], result, policy_hash, self.clock(), audit_id=task['id'])
            return {'draft_id': row['id'], 'revision': row['revision'], 'passed': result['passed'],
                    'cost_status': result['cost_status'], 'cost_usd': result['cost_usd']}
        if kind == 'approve_draft':
            if not self.pipeline:
                raise WorkflowError('capability_unavailable')
            target = {'account_id': self.environ.get('BUFFER_X_ACCOUNT_ID'),
                      'channel_id': self.environ.get('BUFFER_CHANNEL_ID')}
            if payload.get('account_id') != target['account_id'] or payload.get('channel_id') != target['channel_id']:
                raise WorkflowError('content_rejected')
            provider_draft(row, evidence, cfg['gemini'])
            return self.content.approve(row['id'], row['revision'], owner=task['actor'],
                policy_hash=central_policy_hash(self.pipeline, cfg), target=target, now=self.clock(),
                command_task_id=task['id'], lease_token=task['lease_token'], clock=self.clock,
                media_check=lambda current, package, due, now: __import__(
                    'xautoposter.central_content_media', fromlist=['check']).check(
                        self.content, current, package, due, now, environ=self.environ))
        if kind == 'freeze_draft':
            if type(payload.get('force')) is not bool:
                raise WorkflowError('configuration_invalid')
            self.control.db.execute(f'UPDATE {self.content.table("draft_meta")} SET frozen=? '
                'WHERE draft_id=? AND revision=?', (int(payload['force']), row['id'], row['revision']))
            return {'draft_id': row['id'], 'frozen': payload['force'], 'revision': row['revision']}
        # Image generation/storage/delivery is connected as a separate stage;
        # no metadata-only image approval can enter the publication inventory.
        raise WorkflowError('capability_unavailable')
