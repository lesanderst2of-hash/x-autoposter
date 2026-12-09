/* Explicit disposable loopback PostgreSQL. All text/provider replies are fixtures. */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import postgres from 'postgres';
import {createStudioService} from '../studio-service.mjs';
import {createPublicationService} from '../studio-publication.mjs';
import {saveAndRead} from '../studio-workflow.mjs';
const url=process.env.TEST_MANUAL_PUBLICATION_DATABASE_URL;
const root=fileURLToPath(new URL('../..',import.meta.url));
function helper(mode){
  const r=spawnSync(process.env.TEST_PYTHON||'python3',['tests/manual_publication_pg_fixture.py',mode],
    {cwd:root,encoding:'utf8',timeout:30000,env:{...process.env,TEST_MANUAL_PUBLICATION_DATABASE_URL:url}});
  assert.equal(r.status,0,r.stderr);return JSON.parse(r.stdout);
}
test('actual local PostgreSQL: private save -> exact owner request -> original worker -> mobile readback and RLS', {skip:!url},async()=>{
  const u=new URL(url);assert.equal(u.origin,'null');assert.equal(u.hostname,'127.0.0.1');assert.equal(u.port,'55449');
  assert.equal(u.pathname,'/xautoposter_test_manual_chat');assert.equal(u.username,'postgres');assert.equal(u.password+u.search+u.hash,'');
  const sql=postgres(url,{max:1,prepare:false,onnotice:()=>{}});
  const denied=async(fn)=>assert.rejects(sql.begin(fn),e=>e.code==='42501');
  try{
    assert.equal((await sql`SELECT count(*)::integer n FROM pg_namespace WHERE nspname IN ('xautoposter','xstudio')`)[0].n,0,'fresh disposable database only; never reset existing data');
    await sql`CREATE SCHEMA xautoposter`;await sql`SET search_path TO xautoposter,pg_catalog`;
    await sql.unsafe((await fs.readFile(new URL('../../xautoposter/schema.sql',import.meta.url),'utf8')).replace('CREATE VIEW IF NOT EXISTS','CREATE OR REPLACE VIEW'));
    // Recreate the old production score columns before applying the optional
    // upgrade. This tests a real NOT NULL -> explicitly labelled manual path.
    await sql`ALTER TABLE xautoposter.posts DROP CONSTRAINT posts_review_authority`;
    await sql`ALTER TABLE xautoposter.posts DROP COLUMN review_mode`;
    await sql`ALTER TABLE xautoposter.posts ALTER COLUMN quality_score SET NOT NULL`;
    await sql`ALTER TABLE xautoposter.posts ALTER COLUMN value_score SET NOT NULL`;
    await sql.unsafe(await fs.readFile(new URL('../../sql/content-workbench-install.sql',import.meta.url),'utf8'));
    for(const file of ['central-control-install.sql','central-content-install.sql','central-manager-install.sql','central-postbox-install.sql','central-studio-publication.sql'])await sql.unsafe(await fs.readFile(new URL('../../sql/'+file,import.meta.url),'utf8'));
    await sql.unsafe(`DO $fixture$ BEGIN
      IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='studio_manual_anon') THEN CREATE ROLE studio_manual_anon NOLOGIN; END IF;
      IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='studio_manual_authenticated') THEN CREATE ROLE studio_manual_authenticated NOLOGIN; END IF;
    END $fixture$;`);
    assert.equal((await sql`SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid='xstudio.studio_publications'::regclass`)[0].relforcerowsecurity,true);
    const seeded=helper('seed');assert.equal(seeded.fixture,true);assert.equal(seeded.supply.ai_calls,0);
    const env={CONTENT_WORKBENCH_ENABLED:'true',CONTENT_MANUAL_PUBLICATION_ENABLED:'true',HYPERDRIVE_CACHE_DISABLED:'true',
      HYPERDRIVE:{connectionString:url},CONTENT_MANUAL_X_ACCOUNT_ID:seeded.account_id,CONTENT_MANUAL_BUFFER_CHANNEL:seeded.channel_id};
    const studio=createStudioService(env,{clock:()=>seeded.clock_ms}),owner={sub:'offline-owner',scopes:['studio:read','studio:write','studio:publish'],producer:'chatgpt'};
    const connect=async()=>postgres(url,{max:1,fetch_types:false,onnotice:()=>{}});
    const publication=createPublicationService(env,{studio,connect,clock:()=>seeded.clock_ms});
    const saved=await saveAndRead(studio,{operation_id:crypto.randomUUID(),brief_id:seeded.brief_id,draft_id:null,expected_revision:0,text:seeded.text,claims:seeded.claims,selection:seeded.selection},owner);
    assert.equal(saved.verification.status,'verified');
    const reader={...owner,scopes:['studio:read']};
    const overview=await studio.workbenchOverview({},reader);
    assert.equal(overview.drafts.observed_count,1);assert.equal(overview.production.posting_paused,null);
    assert.equal(overview.drafts.items[0].can_edit,false);
    const found=await studio.findDrafts({query:seeded.selection.title},reader);
    assert.equal(found.drafts[0].id,saved.draft.id);assert.equal(found.drafts[0].title,seeded.selection.title);
    assert.equal(found.drafts[0].content_type,seeded.selection.content_type);
    assert.equal(found.drafts[0].revision,1);assert.equal(found.drafts[0].publication,null);
    const privateOnly=createStudioService({...env,CONTENT_MANUAL_PUBLICATION_ENABLED:'false'},{clock:()=>seeded.clock_ms});
    assert.equal((await privateOnly.findDrafts({},reader)).drafts[0].publication_lookup,'disabled');
    const preview=await publication.prepare({draft_id:saved.draft.id},owner),operation_id=crypto.randomUUID();
    const input={operation_id,draft_id:saved.draft.id,expected_revision:1,preview_hash:preview.preview_hash,confirm_until:preview.preview.confirm_until,text:preview.preview.text,account_id:seeded.account_id,delivery_mode:preview.preview.delivery_mode};
    const accepted=await publication.confirm(input,owner);assert.equal(accepted.publication.status,'requested');assert.equal(accepted.publication.published,false);
    await publication.confirm(input,owner);
    assert.equal((await sql`SELECT count(*)::integer n FROM xstudio.studio_publications`)[0].n,1);
    const pending=await studio.findDrafts({},reader);
    assert.equal(pending.drafts[0].publication.status,'requested');assert.equal(pending.drafts[0].publication.delivery_verified,false);
    await denied(async tx=>{await tx`SET LOCAL ROLE xstudio_editor`;await tx`UPDATE xstudio.studio_publications SET status='ready'`;});
    await denied(async tx=>{await tx`SET LOCAL ROLE xstudio_editor`;await tx`INSERT INTO xstudio.studio_publications SELECT * FROM xstudio.studio_publications`;});
    await denied(async tx=>{await tx`SET LOCAL ROLE xstudio_publication_requester`;await tx`UPDATE xstudio.studio_drafts SET status='approved'`;});
    await denied(async tx=>{await tx`SET LOCAL ROLE xstudio_publication_requester`;await tx`DELETE FROM xstudio.studio_publications`;});
    await denied(async tx=>{await tx`SET LOCAL ROLE studio_manual_anon`;await tx`SELECT * FROM xstudio.studio_publications`;});
    await denied(async tx=>{await tx`SET LOCAL ROLE studio_manual_authenticated`;await tx`SELECT * FROM xstudio.studio_publications`;});
    // Worker UPDATE is constrained by RLS to requested/ready receipts only.
    await denied(async tx=>{await tx`SET LOCAL ROLE xstudio_reviewer`;await tx`UPDATE xstudio.studio_publications SET result_json='{}' WHERE id=${operation_id}`;});
    const consumed=helper('consume');assert.equal(consumed.report.status,'ready');assert.equal(consumed.real_model_calls,0);
    await sql.begin(async tx=>{await tx`SET LOCAL ROLE xstudio_reviewer`;await tx`UPDATE xstudio.studio_publications SET result_json=result_json WHERE id=${operation_id}`;});
    const detail=await studio.getDraftStatus({draft_id:saved.draft.id},owner);
    assert.equal(detail.draft.review_mode,'owner_manual');assert.equal(detail.draft.audit_usage_id,null);assert.equal(detail.draft.publication.status,'ready');
    const post=(await sql`SELECT quality_score,value_score,review_mode FROM xautoposter.posts`)[0];assert.deepEqual(post,{quality_score:null,value_score:null,review_mode:'owner_manual'});
    await assert.rejects(sql`UPDATE xautoposter.posts SET quality_score=100 WHERE review_mode='owner_manual'`,e=>e.code==='23514');
    await assert.rejects(sql`UPDATE xautoposter.posts SET review_mode='model' WHERE review_mode='owner_manual'`,e=>e.code==='23514');
    const queued=helper('queue');assert.equal(queued.fixture_buffer_writes,1);assert.equal(queued.final_http_inputs_rejected,4);assert.equal(queued.real_publications+queued.real_model_calls,0);
    assert.equal((await publication.status({operation_id},owner)).publication.result.status,'queued');
    const sent=helper('verify-delivery');assert.equal(sent.synthetic_delivery_receipt,true);assert.equal(sent.real_publications,0);
    const confirmed=await publication.status({operation_id},owner);assert.equal(confirmed.publication.published,true);assert.match(confirmed.publication.result.x_url,/^https:\/\/x\.com\//);
    const mobile=await studio.getDraftStatus({draft_id:saved.draft.id},owner);
    assert.equal(mobile.draft.publication.status,'published');assert.equal(mobile.draft.publication.delivery_verified,true);
    const summary=await studio.workbenchOverview({},reader);
    assert.equal(summary.drafts.items[0].publication.delivery_verified,true);
    assert.equal(summary.drafts.items[0].publication.x_url,mobile.draft.publication.x_url);
    // A second independently saved/confirmed draft uses shareNow through the
    // same restricted central role and rejects mode/text/account/remote drift.
    const next=helper('seed-more');
    const savedNow=await saveAndRead(studio,{operation_id:crypto.randomUUID(),brief_id:next.brief_id,draft_id:null,expected_revision:0,text:next.text,claims:next.claims,selection:next.selection},owner);
    const immediate=await publication.prepare({draft_id:savedNow.draft.id,delivery_mode:'publish_now'},owner),nowOperation=crypto.randomUUID();
    await publication.confirm({operation_id:nowOperation,draft_id:savedNow.draft.id,expected_revision:1,preview_hash:immediate.preview_hash,confirm_until:immediate.preview.confirm_until,text:immediate.preview.text,account_id:seeded.account_id,delivery_mode:'publish_now'},owner);
    assert.equal(helper('consume').report.status,'ready');
    const sentNow=helper('queue');assert.equal(sentNow.report.delivery_mode,'publish_now');assert.equal(sentNow.report.status,'queued');assert.equal(sentNow.fixture_buffer_writes,1);assert.equal(sentNow.final_http_inputs_rejected,4);assert.equal(sentNow.real_publications,0);
    assert.equal((await publication.status({operation_id:nowOperation},owner)).publication.result.delivery_mode,'publish_now');
    assert.equal((await publication.status({operation_id},owner)).publication.published,true);
    // The reviewed incremental upgrade preserves current requests and all three
    // approval modes on reapplication; the legacy installer is not used here.
    await sql.unsafe(await fs.readFile(new URL('../../sql/central-studio-publication.sql',import.meta.url),'utf8'));
    const current=(await sql`SELECT count(*)::integer n FROM xstudio.studio_publications`)[0].n;assert.equal(current,2);
  }finally{await sql.end({timeout:2});}
});
