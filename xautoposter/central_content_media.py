"""Owner-bound central assets; paid generation, hosting and review are separate jobs."""
import os
from datetime import timedelta

from .content_media import LocalMediaStore, bind_media, prepare_media, MediaError
from .central_media_delivery import HostedMediaClient
from .central_content import ContentError, fingerprint
from .util import parse_date


def local_store(environ=None):
    env = os.environ if environ is None else environ
    return LocalMediaStore(env.get('CENTRAL_MEDIA_DIRECTORY', '/var/lib/xautoposter/media'))


def hosting(environ=None):
    env = os.environ if environ is None else environ
    return HostedMediaClient(env.get('CENTRAL_MEDIA_ORIGIN', ''), env.get('CENTRAL_MEDIA_HMAC_SECRET', ''),
                             enabled=env.get('CENTRAL_MEDIA_ENABLED') == 'true')


def check(content, row, evidence, scheduled_for, now, *, environ=None, store=None, client=None):
    if not row['media']:
        if row['image_policy'] == 'required':
            raise ContentError('required_image_not_ready')
        return []
    store, client = store or local_store(environ), client or hosting(environ)
    output = []
    for reference in row['media']:
        asset = content.asset(reference['asset_id'])
        prepared = prepare_media(store, row['image_policy'], row['body'], asset=asset,
            binding=reference.get('binding'), draft_id=row['id'], draft_version=row['revision'],
            evidence_hash=evidence['hash'], now=now, require_public_url=False)
        if not prepared['ready']:
            raise ContentError(prepared['reason'])
        verified = client.verify(store, asset, scheduled_for=scheduled_for, now=now)
        output.append({'asset_id': asset['id'], 'fingerprint': verified['fingerprint'],
                       'sha256': asset['sha256'], 'pixel_sha256': asset['pixel_sha256']})
    return output


def delivery_assets(db, post, due, now, *, environ=None, store=None, client=None):
    from .central_content import Store
    import json
    evidence = json.loads(post['evidence_json'])
    approval = evidence['central_review']
    content = Store(db)
    row = content.current(approval['draft_id'])
    package = content.evidence(approval['evidence_id'], now)
    if fingerprint({**row, 'status': 'editing'}) != approval.get('draft_fingerprint'):
        raise ContentError('approval_media_changed')
    store = store or local_store(environ)
    client = client or hosting(environ)
    actual = check(content, row, package, due, now, store=store, client=client)
    if actual != approval.get('media'):
        raise ContentError('approval_media_changed')
    return [{'type': 'image', 'url': content.asset(a['asset_id'])['public_url'],
             'alt_text': 'AI 生成的示意图，非事件现场照片'} for a in actual]


def execute(workflow, task, cfg, row, evidence):
    payload, content, now = task['payload'], workflow.content, workflow.clock()
    kind = task['kind']
    if kind == 'generate_image':
        prompt = (row.get('generation') or {}).get('image_prompt')
        if not prompt:
            raise ContentError('image_prompt_missing')
        response = workflow._client(task, cfg, image=True).generate_image(
            prompt, evidence['hash'], row['revision'], task['id'])
        workflow._lease(task)
        store = local_store(workflow.environ)
        asset = store.put(response['image_bytes'], mime_type=response['mime_type'], source='gemini_generated',
            rights_basis='generated_for_this_draft', now=now,
            expires_at=parse_date(evidence['expires_at']) + timedelta(days=2))
        content.put_asset(asset, now)
        saved = content.save_draft(evidence_id=evidence['id'], body=row['body'], hashtags=row['hashtags'],
            claims=row['claims'], config_hash=row['config_hash'], now=now, draft_id=row['id'],
            expected_revision=row['revision'], maximum=row['maximum'], maximum_tags=row['maximum_tags'],
            generation=row.get('generation'), image_policy='required', media=[{'asset_id': asset['id'], 'binding': None}])
        return {'draft_id': row['id'], 'revision': saved['revision'], 'asset_id': asset['id'],
                'hosting': 'not_started', 'visual_review': 'required', 'cost_status': response['cost_status']}
    reference = next((m for m in row['media'] if m['asset_id'] == payload.get('media_id')), None)
    if reference is None:
        raise ContentError('asset_not_in_draft')
    asset = content.asset(reference['asset_id'])
    if kind == 'host_media':
        workflow._guard(task, cfg, 'media', 'generate')
        # Uploading is separate from paid generation; retrying this stage never
        # invokes a model. Hash-addressed storage cannot overwrite other bytes.
        uploaded = hosting(workflow.environ).upload(local_store(workflow.environ), asset,
            expires_at=parse_date(evidence['expires_at']) + timedelta(days=2), now=now)
        workflow._lease(task)
        content.put_asset(uploaded, now)
        return {'asset_id': asset['id'], 'hosting': 'verified', 'sha256': asset['sha256']}
    if kind == 'review_image':
        if payload.get('content_hash') != asset['sha256'] or payload.get('force') is not True:
            raise ContentError('image_review_required')
        store = local_store(workflow.environ)
        store.verify(asset, now=now)
        # The owner must inspect actual pixels through the private preview;
        # the task records their attestation rather than claiming model vision.
        binding = bind_media(asset, draft_id=row['id'], draft_version=row['revision'] + 1,
            evidence_hash=evidence['hash'], reviewed_by=task['actor'], semantic_approved=True, now=now)
        saved = content.save_draft(evidence_id=evidence['id'], body=row['body'], hashtags=row['hashtags'],
            claims=row['claims'], config_hash=row['config_hash'], now=now, draft_id=row['id'],
            expected_revision=row['revision'], maximum=row['maximum'], maximum_tags=row['maximum_tags'],
            generation=row.get('generation'), image_policy=row['image_policy'],
            media=[{'asset_id': asset['id'], 'binding': binding}])
        return {'draft_id': row['id'], 'revision': saved['revision'], 'visual_review': 'owner_confirmed',
                'independent_text_review': 'required'}
    raise MediaError('capability_unavailable')
