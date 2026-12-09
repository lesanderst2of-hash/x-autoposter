import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import vm from 'node:vm';
import {webcrypto} from 'node:crypto';
import {parseHTML} from 'linkedom';
const html=await readFile(new URL('../assets/studio.html',import.meta.url),'utf8'),script=await readFile(new URL('../assets/studio.js',import.meta.url),'utf8'),css=await readFile(new URL('../assets/studio.css',import.meta.url),'utf8'),fixture=JSON.parse(await readFile(new URL('./studio.fixture.json',import.meta.url),'utf8'));
const now='2026-10-23T04:00:00Z',csrf='a'.repeat(64),draftId='33333333-3333-4333-8333-333333333333',operationId='44444444-4444-4444-8444-444444444444',briefId=fixture.briefs[0].id;
class FixtureDate extends Date{constructor(...args){super(...(args.length?args:[now]));}static now(){return Date.parse(now);}}
const clone=v=>JSON.parse(JSON.stringify(v)),flush=async()=>{for(let i=0;i<12;i++)await new Promise(resolve=>setImmediate(resolve));};
const claims=()=>[{statement:'这个工具仍要求用户提供日志。',source_id:'fixture-source-one',quote:'运行仍需要用户提供自己的日志'}];
const draft=(overrides={})=>({id:draftId,brief_id:briefId,text:'日志看得头大，先让工具整理线索也挺实用。但结果还得自己核对。',claims:claims(),revision:1,status:'editing',producer:'console',created_at:now,updated_at:now,rejection_code:null,approval_post_id:null,audit_usage_id:null,...overrides});
async function page({payload=clone(fixture),fetcher,pending=null,hash='',clipboardDenied=false}={}){
  const {window}=parseHTML(html),document=window.document,calls=[],copied=[],storage=new Map();if(pending)storage.set('x-studio-pending-operation-v1',JSON.stringify(pending));
  window.location={hash};
  window.sessionStorage={getItem:k=>storage.get(k)||null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
  const operations=new Map(),details=()=>({draft:payload.drafts[0],brief:payload.briefs.find(b=>b.id===payload.drafts[0]?.brief_id),revisions:payload.drafts[0]?[clone(payload.drafts[0])]:[],...(payload.selection?{selection:payload.selection}:{})});
  const defaultFetch=async(url,options={})=>{
    if(url==='/api/session')return Response.json({authenticated:true,csrf_token:csrf});
    if(url==='/api/studio')return Response.json(payload);
    if(url.startsWith('/api/studio/draft?'))return Response.json(details());
    if(url.startsWith('/api/studio/operation?'))return Response.json({operation:operations.get(new URL(url,'https://console.example.com').searchParams.get('id'))||null});
    if(url==='/api/studio/save'){const input=JSON.parse(options.body),d=draft({text:input.text,claims:input.claims,revision:input.expected_revision+1});payload.drafts=[d];if(input.selection)payload.selection=clone(input.selection);const result={draft:d,operation_id:input.operation_id,...(input.selection?{selection:input.selection}:{})};operations.set(input.operation_id,{id:input.operation_id,kind:input.draft_id?'revise':'create',status:'complete',response:result});return Response.json(result);}
    if(url==='/api/studio/review'){const input=JSON.parse(options.body),d={...payload.drafts[0],status:'queued'};payload.drafts=[d];if(input.selection)payload.selection=clone(input.selection);const result={draft:d,operation_id:input.operation_id,...(input.selection?{selection:input.selection}:{})};operations.set(input.operation_id,{id:input.operation_id,kind:'submit',status:'complete',response:result});return Response.json(result);}
    throw Error('unexpected route '+url);
  };
  const request=async(url,options={})=>{calls.push({url,options});return fetcher?fetcher(url,options,payload,defaultFetch,operations):defaultFetch(url,options);};
  vm.runInNewContext(script,{window,document,fetch:request,Response,URL,URLSearchParams,AbortController,TextEncoder,setTimeout,clearTimeout,console,Date:FixtureDate,crypto:webcrypto,navigator:{clipboard:{writeText:async text=>{if(clipboardDenied)throw Error('NotAllowedError');copied.push(text);}}}});await flush();
  const p={window,document,calls,copied,storage,payload,operations,$:id=>document.getElementById(id)};
  p.select=async(index=0)=>{await p.$('brief-list').querySelectorAll('button')[index].onclick();await flush();};
  p.import=async(value={text:draft().text,claims:claims()})=>{p.$('import-json').value=JSON.stringify(value);p.$('import-draft').onclick();await flush();};
  p.step=async n=>{p.$('step-'+n).onclick();await flush();};
  return p;
}
test('workbench initially reads only, retains six destinations and closed controls',async()=>{const p=await page();assert.equal(p.$('studio-app').classList.contains('hidden'),false);assert.equal(p.document.querySelectorAll('.app-header nav a').length,6);assert.deepEqual(p.calls.map(c=>c.url),['/api/session','/api/studio']);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.$('draft-text').disabled,true);assert.match(p.$('mcp-connection').textContent,/连接尚未核验/);assert.match(html,/无法核实，不记为 \$0/);assert.equal(p.document.querySelector('input[type=password],iframe'),null);});
test('selected source exposes complete evidence and copies only the bound writing pack',async()=>{const p=await page();await p.select();await p.$('copy-pack').onclick();assert.equal(p.copied.length,1);assert.match(p.copied[0],/fixture-source-one/);assert.match(p.copied[0],/诊断结果需要人工核对/);assert.match(p.copied[0],/statement/);assert.equal(p.$('open-chatgpt').getAttribute('href'),'https://chatgpt.com/');assert.match(p.$('source-evidence').textContent,/至少|来源编号/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('JSON import fills fields without accepting source, approval or score overrides',async()=>{const p=await page();await p.select();await p.import();assert.equal(p.$('draft-text').value,draft().text);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);const before=p.$('draft-text').value;for(const extra of [{sources:[]},{status:'approved'},{quality_score:100},{brief_id:'other'}]){await p.import({text:'非法修改',claims:claims(),...extra});assert.equal(p.$('draft-text').value,before);assert.match(p.$('import-message').textContent,/不能导入/);}});
test('unknown sources, invented quotes and malformed output cannot overwrite current editor',async()=>{const p=await page();await p.select();for(const candidate of [[{...claims()[0],source_id:'unknown'}],[{...claims()[0],quote:'这个摘录是虚构出来的话'}],[{claim:'old shape',source_id:'fixture-source-one'}]]){await p.import({text:'应当拒绝',claims:candidate});assert.equal(p.$('draft-text').value,'');}p.$('import-json').value='```json\n{}\n```';p.$('import-draft').onclick();assert.match(p.$('import-message').textContent,/完整 JSON/);});
test('saving creates a private revision with latest CSRF and never queues or publishes',async()=>{const p=await page();await p.select();await p.step(2);await p.import();assert.equal(p.$('primary-action').disabled,false);await p.$('primary-action').onclick();await flush();const writes=p.calls.filter(c=>c.options.method==='POST');assert.equal(writes.length,1);assert.equal(writes[0].url,'/api/studio/save');const input=JSON.parse(writes[0].options.body);assert.deepEqual(Object.keys(input).sort(),['brief_id','claims','draft_id','expected_revision','operation_id','text']);assert.equal(input.draft_id,null);assert.equal(input.expected_revision,0);assert.equal(writes[0].options.headers['X-CSRF-Token'],csrf);assert.equal(p.calls[p.calls.indexOf(writes[0])-1].url,'/api/session');assert.equal(p.$('draft-status').textContent,'草稿');assert.match(p.$('save-state').textContent,/已保存版本 1/);assert.equal(p.storage.size,0);});
test('review copies a chat check task even when the stale API gate is true',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();await p.step(3);assert.equal(p.$('primary-action').disabled,false);await p.$('primary-action').onclick();assert.equal(p.copied.length,1);assert.match(p.copied[0],/单独核对/);assert.equal(p.$('review-confirm').classList.contains('hidden'),true);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);assert.equal(p.payload.drafts[0].status,'editing');});
test('empty claims remain an editing draft and chat check never grants approval',async()=>{const p=await page();await p.select();await p.step(2);await p.import({text:'尚未补齐证据的私有草稿。',claims:[]});await p.$('primary-action').onclick();await flush();await p.step(3);await p.$('primary-action').onclick();assert.match(p.copied[0],/不返回通过审核/);assert.equal(p.payload.drafts[0].status,'editing');assert.equal(p.calls.filter(c=>c.url==='/api/studio/review').length,0);});
test('old review capability cannot turn the chat-only workbench into a paid caller',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()],capabilities:{review_enabled:false,mcp_connected:false}}});await p.select();await p.step(3);assert.equal(p.$('primary-action').disabled,false);await p.$('primary-action').onclick();assert.match(p.$('review-cost').textContent,/不调用模型 API/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('expired evidence prevents new saves, copying and review while preserving history',async()=>{const p=await page();await p.select(1);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.$('draft-text').disabled,true);assert.equal(p.$('copy-pack').disabled,true);assert.match(p.$('brief-meta').textContent,/已过期/);assert.match(p.$('source-evidence').textContent,/历史示例/);});
test('editing a saved draft invalidates submission until a new revision is saved',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();p.$('draft-text').value+=' 再补一句。';p.$('draft-text').oninput();await p.step(3);assert.equal(p.$('primary-action').disabled,true);assert.match(p.$('action-hint').textContent,/先在/);await p.step(2);await p.$('primary-action').onclick();await flush();assert.equal(p.payload.drafts[0].revision,2);assert.equal(p.payload.drafts[0].status,'editing');});
test('unknown save result freezes all writes and reads a receipt without rePOST',async()=>{let lose=true;const p=await page({fetcher:async(url,options,payload,next)=>{const response=await next(url,options);if(url==='/api/studio/save'&&lose){lose=false;throw Error('connection lost after commit');}return response;}});await p.select();await p.step(2);await p.import();await p.$('primary-action').onclick();await flush();assert.equal(p.$('pending-operation').classList.contains('hidden'),false);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.$('draft-text').disabled,true);assert.equal(p.storage.size,1);const stored=[...p.storage.values()][0];assert.doesNotMatch(stored,/日志|claims|text/);await p.$('check-operation').onclick();await flush();assert.equal(p.$('pending-operation').classList.contains('hidden'),true);assert.equal(p.$('draft-status').textContent,'草稿');assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);});
test('missing operation receipt remains unknown and cannot unlock retry',async()=>{const p=await page({pending:{id:operationId,kind:'create'}});await p.$('check-operation').onclick();assert.equal(p.$('primary-action').disabled,true);assert.equal(p.storage.size,1);assert.match(p.$('pending-message').textContent,/尚未查到/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('operation must be complete and match ID/kind before success is shown',async()=>{for(const status of ['pending','reserved','unknown']){const p=await page({pending:{id:operationId,kind:'create'},fetcher:async(url,options,payload,next)=>url.includes('/operation?')?Response.json({operation:{id:operationId,kind:'create',status,response:{draft:draft(),operation_id:operationId}}}):next(url,options)});await p.$('check-operation').onclick();assert.equal(p.storage.size,1);assert.equal(p.$('pending-operation').classList.contains('hidden'),false);assert.equal(p.calls.filter(c=>c.url.includes('/draft?')).length,0);}});
test('malformed or mismatched successful response is treated as unknown',async()=>{const p=await page({fetcher:async(url,options,payload,next)=>url==='/api/studio/save'?Response.json({draft:draft(),operation_id:'wrong'}):next(url,options)});await p.select();await p.step(2);await p.import();await p.$('primary-action').onclick();assert.equal(p.storage.size,1);assert.equal(p.$('primary-action').disabled,true);assert.match(p.$('notice').textContent,/尚未确认/);});
test('conflict rejection preserves unsaved editor and does not retry',async()=>{const p=await page({fetcher:async(url,options,payload,next)=>url==='/api/studio/save'?Response.json({error:'revision_conflict'},{status:409}):next(url,options)});await p.select();await p.step(2);await p.import();await p.$('primary-action').onclick();assert.equal(p.storage.size,0);assert.equal(p.$('draft-text').value,draft().text);assert.match(p.$('notice').textContent,/内容版本已变化/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);});
test('source markup and draft markup are plain text without executable content',async()=>{const value=clone(fixture);value.briefs[0].title='<img src=x onerror=alert(1)>';value.briefs[0].sources[0].text='<script>alert(1)</script>'+value.briefs[0].sources[0].text;const p=await page({payload:value});await p.select();assert.equal(p.$('brief-list').querySelectorAll('img,script').length,0);assert.equal(p.$('source-evidence').querySelectorAll('img,script').length,0);assert.match(p.$('source-evidence').textContent,/<script>/);});
test('auth expiry clears private content, imports and claims from the DOM',async()=>{let expired=false;const p=await page({payload:{...clone(fixture),drafts:[draft()]},fetcher:async(url,options,payload,next)=>expired?Response.json({},{status:401}):next(url,options)});await p.select();expired=true;await p.$('refresh').onclick();await flush();assert.equal(p.$('studio-app').classList.contains('hidden'),true);assert.equal(p.$('draft-text').value,'');assert.equal(p.$('source-evidence').textContent,'');assert.equal(p.$('brief-list').textContent,'');assert.equal(p.$('primary-action').disabled,true);});
test('unsaved drafts prevent accidental source replacement, refresh and unload',async()=>{const p=await page();await p.select();await p.import();assert.ok([...p.$('brief-list').querySelectorAll('button')].every(b=>b.disabled));const before=p.calls.length;await p.$('refresh').onclick();assert.equal(p.calls.length,before);assert.match(p.$('notice').textContent,/未保存/);const event=new p.window.Event('beforeunload',{cancelable:true});p.window.dispatchEvent(event);assert.equal(event.defaultPrevented,true);});
test('rejected, queued, auditing, approved and unknown statuses do not imply publication',async()=>{for(const status of ['rejected','queued','auditing','approved','unknown']){const p=await page({payload:{...clone(fixture),drafts:[draft({status,rejection_code:status==='rejected'?'unsupported_facts':null,approval_post_id:status==='approved'?draftId:null})]}});await p.select();await p.step(3);assert.equal(p.$('draft-text').disabled,status!=='rejected');assert.equal(p.$('primary-action').disabled,true);if(status==='rejected')assert.match(p.$('review-reason').textContent,/事实依据不足/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);assert.equal(p.document.querySelector('[data-action=publish]'),null);}});
test('disabled service shows no invented source, write capability or generation',async()=>{const p=await page({payload:{state:'disabled',briefs:[],drafts:[],capabilities:{mcp_connected:false,review_enabled:false},observed_at:now}});assert.match(p.$('brief-list').textContent,/尚未启用/);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.calls.length,2);});
test('mobile and desktop share accessible IDs, three pane layout and one primary action',()=>{const {document}=parseHTML(html);const ids=[...document.querySelectorAll('[id]')].map(n=>n.id);assert.equal(ids.length,new Set(ids).size);assert.equal(document.querySelectorAll('.button.primary').length,1);assert.match(css,/grid-template-columns:minmax\(190px/);assert.match(css,/@media\(max-width:760px\)/);assert.match(css,/safe-area-inset-bottom/);assert.match(css,/data-step="2"/);assert.match(css,/min-height:44px/);assert.equal(document.querySelector('meta[name=viewport]').getAttribute('content').includes('user-scalable=no'),false);for(const a of document.querySelectorAll('[target=_blank]'))assert.match(a.getAttribute('rel'),/noopener noreferrer/);for(const n of document.querySelectorAll('*'))for(const a of n.attributes)assert.doesNotMatch(a.name,/^on/i);});
test('MCP draft deep link opens only the requested saved draft without a write',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft({producer:'chatgpt'})]},hash:'#draft='+draftId});assert.equal(p.$('draft-text').value,draft().text);assert.equal(p.$('studio-columns').dataset.step,'2');assert.equal(p.calls.filter(c=>c.url==='/api/studio/draft?id='+draftId).length,1);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);const bad=await page({hash:'#draft=https://evil.example/'});assert.equal(bad.calls.length,2);});
test('ChatGPT saved evidence is not presented as current connection verification',async()=>{const p=await page({payload:{...clone(fixture),capabilities:{review_enabled:true,mcp_connected:null,mcp_status:'draft_received',last_chatgpt_save_at:now}}});assert.match(p.$('mcp-connection').textContent,/已收到 ChatGPT 草稿/);assert.match(p.$('mcp-connection').textContent,/有效性未核验/);assert.doesNotMatch(p.$('mcp-connection').textContent,/已接通/);});
test('explicit discard restores saved content and allows a fresh conflict read',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();p.$('draft-text').value='未保存改动';p.$('draft-text').oninput();assert.equal(p.$('discard-changes').classList.contains('hidden'),false);p.$('confirm-discard').onclick();assert.equal(p.$('draft-text').value,draft().text);assert.equal(p.$('discard-changes').classList.contains('hidden'),true);const before=p.calls.length;await p.$('refresh').onclick();assert.equal(p.calls.length,before+1);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('unsafe source URLs never become clickable or copied credentials',async()=>{for(const url of ['https://user:password@example.com/path','https://example.com/path?access_token=fixture-secret','https://127.0.0.1/private','javascript:alert(1)']){const payload=clone(fixture);payload.briefs[0].sources[0].url=url;const p=await page({payload});await p.select();await p.$('copy-pack').onclick();assert.equal(p.$('source-evidence').querySelector('a'),null);assert.ok(!p.copied[0].includes(url));assert.match(p.copied[0],/原始链接待核对/);}});
test('write HTTP 503 does not unlock actions or clear operation ID',async()=>{const p=await page({fetcher:async(url,options,payload,next)=>url==='/api/studio/save'?Response.json({error:'studio_unavailable'},{status:503}):next(url,options)});await p.select();await p.step(2);await p.import();await p.$('primary-action').onclick();assert.equal(p.storage.size,1);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);});
test('shared candidates explain nonexclusive supply and source reuse rejection in plain Chinese',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft({status:'rejected',rejection_code:'source_or_topic_no_longer_eligible'})]}});assert.match(p.$('source-note').textContent,/素材不独占保留.*发布仍需对应审核记录与去重/);await p.select();await p.step(3);assert.match(p.$('review-reason').textContent,/来源已被其他帖子采用或不再合格，请换候选/);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});

const context=(overrides={})=>({brief_id:briefId,source_digest:fixture.briefs[0].source_digest,draft_id:null,expected_revision:0,...overrides});
const returned=(overrides={})=>({context:context(),text:'看报错之前，先把线索整理好。工具能帮忙梳理，结果还是得自己核对。',claims:claims(),...overrides});
async function checkReturned(p,value){p.$('return-text').value=typeof value==='string'?value:JSON.stringify(value);p.$('return-text').oninput();p.$('check-return').onclick();await flush();}
test('manual mode is usable without a discovered MCP tool or AI request',async()=>{const p=await page({payload:{...clone(fixture),capabilities:{review_enabled:false,mcp_connected:false}}});assert.match(p.$('manual-heading').textContent,/手动改稿备用/);assert.match(p.document.querySelector('.studio-manual-guide').textContent,/不接插件/);await p.select();assert.equal(p.$('studio-columns').dataset.step,'2');await checkReturned(p,returned());assert.equal(p.$('apply-return').disabled,false);p.$('apply-return').onclick();await p.$('primary-action').onclick();await flush();assert.equal(p.$('draft-status').textContent,'草稿');assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);assert.equal(p.calls.find(c=>c.options.method==='POST').url,'/api/studio/save');await p.step(3);assert.equal(p.$('primary-action').disabled,false);assert.match(p.$('manual-progress').textContent,/云端版本 1 已读回/);});
test('copying a task includes exact source/version identity and current rewrite preferences',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();p.$('writing-direction').value='把这段压短，保留具体细节。';p.$('writing-direction').oninput();await p.$('copy-pack').onclick();const task=p.copied[0];assert.match(task,/把这段压短/);assert.ok(task.includes(draft().text));assert.ok(task.includes('"draft_id":"'+draftId+'"'));assert.match(task,/"expected_revision":1/);assert.ok(task.includes(fixture.briefs[0].source_digest));assert.match(task,/不返回评分、审核或发布状态/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('style choices change only the outbound task, not the saved draft or production policy',async()=>{const p=await page();await p.select();const reads=p.calls.length;for(const pick of p.document.querySelectorAll('[data-writing-style]')){pick.onclick();assert.ok(p.$('writing-direction').value.length>10);assert.ok(p.$('pack-preview').textContent.includes(p.$('writing-direction').value));}assert.equal(p.calls.length,reads);assert.equal(p.$('draft-text').value,'');assert.equal(p.storage.size,0);});
test('returned JSON code fence is previewed before replacing anything or saving',async()=>{const p=await page();await p.select();await checkReturned(p,'```json\n'+JSON.stringify(returned())+'\n```');assert.equal(p.$('draft-text').value,'');assert.equal(p.$('return-preview').textContent,returned().text);assert.match(p.$('return-evidence').textContent,/已核对当前素材/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);p.$('apply-return').onclick();assert.equal(p.$('draft-text').value,returned().text);assert.match(p.$('return-message').textContent,/未保存、未送审、未发布/);assert.match(p.$('post-preview').textContent,/先把线索整理好/);});
test('results for another brief, source digest, draft or revision cannot replace the editor',async()=>{const p=await page();await p.select();for(const patch of [{brief_id:draftId},{source_digest:'c'.repeat(64)},{draft_id:draftId},{expected_revision:1},{extra:'forged'}]){await checkReturned(p,returned({context:context(patch)}));assert.equal(p.$('apply-return').disabled,true);assert.equal(p.$('draft-text').value,'');assert.match(p.$('return-message').textContent,/另一份素材或旧草稿/);}assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('unbound JSON explicitly requires owner matching and does not invent provenance',async()=>{const p=await page();await p.select();await checkReturned(p,{text:returned().text,claims:claims()});assert.match(p.$('return-evidence').textContent,/未附任务标识/);assert.match(p.$('return-evidence').textContent,/不等于独立事实审核/);p.$('apply-return').onclick();assert.match(p.$('manual-progress').textContent,/尚未保存到云端/);});
test('plain pasted text clears old claims instead of attributing new text to stale evidence',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();assert.equal(p.$('claims-list').querySelectorAll('.studio-claim').length,1);await checkReturned(p,'换个角度聊：这件事对普通人到底有什么用？');assert.match(p.$('return-evidence').textContent,/不会沿用旧事实列表/);p.$('apply-return').onclick();assert.equal(p.$('claims-list').querySelectorAll('.studio-claim').length,0);await p.$('primary-action').onclick();await flush();const input=JSON.parse(p.calls.find(c=>c.url==='/api/studio/save').options.body);assert.deepEqual(input.claims,[]);assert.equal(input.expected_revision,1);assert.equal(p.payload.drafts[0].revision,2);await p.step(3);assert.equal(p.$('primary-action').disabled,false);});
test('editing invalidates a prior return preview before it can overwrite unsaved work',async()=>{const p=await page();await p.select();await checkReturned(p,returned());p.$('draft-text').value='我后来又写了一句。';p.$('draft-text').oninput();assert.equal(p.$('apply-return').disabled,true);p.$('apply-return').onclick();assert.equal(p.$('draft-text').value,'我后来又写了一句。');assert.equal(p.$('return-preview-panel').classList.contains('hidden'),true);});
test('return preview cannot import external sources, invented evidence, audit or publication flags',async()=>{const p=await page();await p.select();for(const value of [returned({sources:[]}),returned({approved:true}),returned({quality_score:100}),returned({claims:[{...claims()[0],source_id:'new-source'}]}),returned({claims:[{...claims()[0],quote:'根本不在任何原文里的内容'}]})]){await checkReturned(p,value);assert.equal(p.$('apply-return').disabled,true);assert.equal(p.$('draft-text').value,'');}assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('malformed structured responses remain errors rather than silently becoming prose',async()=>{const p=await page();await p.select();for(const value of ['{"text":"incomplete"','[]','```json\n{}','```json\n{}\n```\nextra','a'.repeat(20001)]){await checkReturned(p,value);assert.equal(p.$('apply-return').disabled,true);}assert.equal(p.$('draft-text').value,'');});
test('return previews and post previews render pasted markup as literal text',async()=>{const p=await page();await p.select();const text='<img src=x onerror=alert(1)>\n<script>steal()</script>';await checkReturned(p,returned({text}));assert.equal(p.$('return-preview').textContent,text);assert.equal(p.$('return-preview-panel').querySelector('img,script'),null);p.$('apply-return').onclick();assert.equal(p.$('post-preview').textContent,text);assert.equal(p.$('post-preview').querySelector('img,script'),null);});
test('source filtering is local and does not request new candidates or AI',async()=>{const p=await page(),before=p.calls.length;p.$('source-search').value='工具实践';p.$('source-search').oninput();assert.equal(p.$('brief-list').querySelectorAll('button').length,1);assert.equal(p.$('brief-count').textContent,'1 / 2 条');p.$('source-search').value='不存在的词';p.$('source-search').oninput();assert.match(p.$('brief-list').textContent,/没有匹配/);assert.equal(p.calls.length,before);});
test('auth expiry removes both return buffers and writing preferences',async()=>{let lost=false;const p=await page({fetcher:async(url,options,payload,next)=>lost?Response.json({},{status:401}):next(url,options)});await p.select();p.$('writing-direction').value='私有偏好';await checkReturned(p,returned());lost=true;await p.$('retry').onclick();await flush();assert.equal(p.$('writing-direction').value,'');assert.equal(p.$('return-text').value,'');assert.equal(p.$('return-preview').textContent,'');assert.equal(p.$('apply-return').disabled,true);});
test('expired and unknown-save states also lock manual import and task export',async()=>{const expired=await page();await expired.select(1);await checkReturned(expired,returned());assert.equal(expired.$('check-return').disabled,true);assert.equal(expired.$('apply-return').disabled,true);const p=await page({fetcher:async(url,options,payload,next)=>url==='/api/studio/save'?Response.json({error:'studio_unavailable'},{status:503}):next(url,options)});await p.select();await checkReturned(p,returned());p.$('apply-return').onclick();await p.$('primary-action').onclick();assert.equal(p.$('return-text').disabled,true);assert.equal(p.$('copy-pack').disabled,true);assert.equal(p.$('writing-direction').disabled,true);});
test('unapplied return buffer blocks source replacement, refresh, old-version review and navigation',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();await checkReturned(p,returned({context:context({draft_id:draftId,expected_revision:1})}));assert.ok([...p.$('brief-list').querySelectorAll('button')].every(b=>b.disabled));const before=p.calls.length;await p.$('refresh').onclick();assert.equal(p.calls.length,before);assert.match(p.$('notice').textContent,/尚未采用/);await p.step(3);assert.equal(p.$('primary-action').disabled,true);assert.match(p.$('action-hint').textContent,/尚未采用/);const e=new p.window.Event('beforeunload',{cancelable:true});p.window.dispatchEvent(e);assert.equal(e.defaultPrevented,true);});
test('save success requires a separate cloud detail read after the mutation receipt',async()=>{const p=await page();await p.select();await checkReturned(p,returned());p.$('apply-return').onclick();await p.$('primary-action').onclick();await flush();const post=p.calls.findIndex(c=>c.url==='/api/studio/save');assert.ok(post>0);assert.equal(p.calls[post+1].url,'/api/studio/draft?id='+draftId);assert.equal(p.storage.size,0);assert.match(p.$('manual-progress').textContent,/云端版本 1 已读回/);});
test('a committed save followed by failed or conflicting readback stays locked and does not retry',async()=>{for(const status of [403,409,503]){const p=await page({fetcher:async(url,options,payload,next)=>url.startsWith('/api/studio/draft?')?Response.json({error:'revision_conflict'},{status}):next(url,options)});await p.select();await checkReturned(p,returned());p.$('apply-return').onclick();await p.$('primary-action').onclick();await flush();assert.equal(p.storage.size,1);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.calls.filter(c=>c.url==='/api/studio/save').length,1);assert.equal(p.payload.drafts[0].revision,1);}});
test('outbound task preview follows unsaved edits so the copied content is reviewable',async()=>{const p=await page({payload:{...clone(fixture),drafts:[draft()]}});await p.select();p.$('draft-text').value='这是我刚改过、想带去 ChatGPT 的内容。';p.$('draft-text').oninput();assert.ok(p.$('pack-preview').textContent.includes(p.$('draft-text').value));await p.$('copy-pack').onclick();assert.equal(p.copied[0],p.$('pack-preview').textContent);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});

const manualSelection=()=>({title:'诊断工具的适用边界',content_type:'tool_review',news_ids:['fixture-source-one'],reason:'解释工具仍需要自己的日志和人工核对。'});
const manualPayload=()=>{const p=clone(fixture);p.briefs[0].selection_mode='manual_chat';p.briefs[0].api_rank='not_requested';p.briefs[0].content_type='manual_selection';return p;};
const selectedReturn=overrides=>({context:context(),selection:manualSelection(),text:draft().text,claims:claims(),...overrides});
test('saved manual topic shows its selected title and category instead of the source-pack title',async()=>{
  const payload=manualPayload(),selection=manualSelection();payload.selection=selection;payload.drafts=[draft({title:selection.title,content_type:selection.content_type})];
  assert.notEqual(payload.briefs[0].title,selection.title);
  const p=await page({payload});await p.select();
  assert.equal(p.$('selected-title').textContent,selection.title);
  assert.equal(p.$('editor-eyebrow').textContent,'已保存版本 1 · 工具实践');
  assert.equal(p.$('draft-list').querySelector('strong').textContent,selection.title);
  assert.match(p.$('draft-list').querySelector('small').textContent,/工具实践 · 草稿 · 版本 1/);
  assert.equal(p.$('brief-list').querySelector('strong').textContent,payload.briefs[0].title);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});
test('saving and independently reading back a manual topic updates its card without refreshing the dashboard',async()=>{
  const p=await page({payload:manualPayload()});await p.select();
  await checkReturned(p,JSON.stringify(selectedReturn()));p.$('apply-return').onclick();
  assert.equal(p.$('draft-list').querySelector('button'),null);
  await p.$('primary-action').onclick();await flush();
  assert.equal(p.payload.drafts[0].title,undefined,'the save/detail fixture does not supply dashboard display fields');
  assert.equal(p.$('draft-list').querySelector('strong').textContent,manualSelection().title);
  assert.equal(p.$('draft-list').querySelector('small').textContent,'工具实践 · 草稿 · 版本 1');
  assert.equal(p.$('selected-title').textContent,manualSelection().title);
  const saveIndex=p.calls.findIndex(c=>c.url==='/api/studio/save');
  assert.equal(p.calls[saveIndex+1].url,'/api/studio/draft?id='+draftId);
  assert.equal(p.calls.filter(c=>c.url==='/api/studio').length,1);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);assert.equal(p.storage.size,0);
});
test('an invalid returned selection cannot replace visible draft cards after a save',async()=>{
  const p=await page({fetcher:async(url,options,payload,next)=>{
    const response=await next(url,options);
    if(url.startsWith('/api/studio/draft?'))return Response.json({...await response.json(),selection:{...manualSelection(),news_ids:['outside-this-source']}});
    return response;
  }});
  await p.select();await p.step(2);await p.import();await p.$('primary-action').onclick();await flush();
  assert.equal(p.$('draft-list').querySelector('button'),null);
  assert.equal(p.$('selected-title').textContent,fixture.briefs[0].title);
  assert.equal(p.$('draft-text').value,draft().text);assert.equal(p.$('draft-text').disabled,true);
  assert.equal(p.storage.size,1);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);
});
test('mobile draft deep link reads the selected topic while retaining unknown-state editing and chat-review locks',async()=>{
  const payload=manualPayload(),selection={...manualSelection(),title:'手机继续看的项目选题',content_type:'project_intro'};
  payload.selection=selection;payload.drafts=[draft({status:'unknown',producer:'chatgpt',revision:3,title:selection.title,content_type:selection.content_type})];
  const p=await page({payload,hash:'#draft='+draftId});
  assert.equal(p.$('selected-title').textContent,selection.title);assert.equal(p.$('editor-eyebrow').textContent,'已保存版本 3 · 项目介绍');
  assert.equal(p.$('studio-columns').dataset.step,'2');assert.equal(p.$('draft-text').disabled,true);
  await p.step(3);assert.equal(p.$('primary-action').disabled,true);assert.equal(p.copied.length,0);
  assert.equal(p.calls.filter(c=>c.url==='/api/studio/draft?id='+draftId).length,1);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});
test('filtering source packs cannot rename draft cards, including older DTOs without selected titles',async()=>{
  for(const hasTitle of [true,false]){
    const payload=manualPayload(),selection=manualSelection();payload.selection=selection;
    payload.drafts=[draft(hasTitle?{title:selection.title,content_type:selection.content_type}:{})];
    const p=await page({payload}),expected=hasTitle?selection.title:payload.briefs[0].title,before=p.calls.length;
    assert.equal(p.$('draft-list').querySelector('strong').textContent,expected);
    p.$('source-search').value='没有这个素材';p.$('source-search').oninput();
    assert.equal(p.$('brief-list').querySelectorAll('button').length,0);assert.equal(p.$('draft-list').querySelector('strong').textContent,expected);
    p.$('source-search').value='';p.$('source-search').oninput();
    assert.equal(p.$('draft-list').querySelector('strong').textContent,expected);assert.equal(p.calls.length,before);
  }
  const p=await page({payload:{...clone(fixture),briefs:[],drafts:[draft({title:{unsafe:'not a string'}})]}});
  assert.equal(p.$('draft-list').querySelector('strong').textContent,draft().text.slice(0,70));
});
test('selected topic markup remains literal text in the mobile heading and draft list',async()=>{
  const payload=manualPayload(),title='<img src=x onerror=alert(1)><script>alert(1)</script>';
  payload.selection={...manualSelection(),title};payload.drafts=[draft({title,content_type:'tool_review'})];
  const p=await page({payload,hash:'#draft='+draftId});
  assert.equal(p.$('selected-title').textContent,title);assert.equal(p.$('draft-list').querySelector('strong').textContent,title);
  assert.equal(p.$('selected-title').querySelectorAll('img,script').length,0);assert.equal(p.$('draft-list').querySelectorAll('img,script,[onerror]').length,0);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});
test('manual source pack copies selection instructions with zero numeric authority',async()=>{const p=await page({payload:manualPayload()});await p.select();await p.$('copy-pack').onclick();assert.match(p.copied[0],/先判断资料是否值得写/);assert.match(p.copied[0],/news_ids/);assert.match(p.$('selection-status').textContent,/未做 API 评分/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('manual source cannot be saved by pasting only body or the legacy importer',async()=>{const p=await page({payload:manualPayload()});await p.select();await checkReturned(p,'只有正文没有选题');assert.equal(p.$('apply-return').disabled,true);await p.import();assert.equal(p.$('draft-text').value,'');assert.match(p.$('notice').textContent,/保留任务标识和选题理由/);});
test('context-bound selection and draft survive immutable cloud readback without any review request',async()=>{const p=await page({payload:manualPayload()});await p.select();const selection={reason:manualSelection().reason,news_ids:manualSelection().news_ids,content_type:'tool_review',title:manualSelection().title};await checkReturned(p,JSON.stringify(selectedReturn({selection})));p.$('apply-return').onclick();assert.match(p.$('selection-detail').textContent,/诊断工具/);await p.$('primary-action').onclick();await flush();assert.equal(p.storage.size,0);assert.match(p.$('notice').textContent,/已保存并读回/);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);assert.deepEqual(JSON.parse(p.calls.find(c=>c.options.method==='POST').options.body).selection,manualSelection());await p.step(3);await p.$('primary-action').onclick();assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);});
test('selection-only can be adopted first, then plain body supplied without stale claims',async()=>{const p=await page({payload:manualPayload()});await p.select();await checkReturned(p,JSON.stringify({context:context(),selection:manualSelection()}));p.$('apply-return').onclick();assert.equal(p.$('draft-text').value,'');assert.equal(p.$('primary-action').disabled,true);await checkReturned(p,'一个待核对的观察。');p.$('apply-return').onclick();assert.equal(p.$('draft-text').value,'一个待核对的观察。');assert.equal(p.$('claims-list').children.length,0);assert.equal(p.$('primary-action').disabled,false);});
for(const bad of [{...manualSelection(),score:99},{...manualSelection(),news_ids:['other']},{...manualSelection(),content_type:'native_quote'}])test('manual import refuses authority or foreign topic '+JSON.stringify(bad),async()=>{const p=await page({payload:manualPayload()});await p.select();await checkReturned(p,JSON.stringify(selectedReturn({selection:bad})));assert.equal(p.$('apply-return').disabled,true);assert.equal(p.$('draft-text').value,'');});
test('skip recommendation does not mutate or save the editor',async()=>{const p=await page({payload:manualPayload()});await p.select();await checkReturned(p,JSON.stringify({context:context(),skip_reason:'没有足够新信息，不值得写。'}));assert.match(p.$('return-message').textContent,/建议跳过/);assert.equal(p.$('draft-text').value,'');assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);});
test('missing cloud selection receipt preserves pending lock after save and recovery',async()=>{const p=await page({payload:manualPayload(),fetcher:async(url,options,payload,next)=>{const r=await next(url,options);if(url.startsWith('/api/studio/draft?')){const v=await r.json();delete v.selection;return Response.json(v);}return r;}});await p.select();await checkReturned(p,JSON.stringify(selectedReturn()));p.$('apply-return').onclick();await p.$('primary-action').onclick();assert.equal(p.storage.size,1);await p.$('check-operation').onclick();assert.equal(p.storage.size,1);assert.equal(p.$('draft-text').disabled,true);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);});
for(const [status,expected] of [['requested',/等待服务器检查/],['ready',/等待原排期/],['queued',/尚未核实 X/],['uncertain',/禁止重发/],['published',/实际 X 发布回执/]])test('manual review mobile status stays distinct from model audit: '+status,async()=>{
  const payload=manualPayload();payload.selection=manualSelection();payload.drafts=[draft({status:'approved',approval_post_id:operationId,review_mode:'owner_manual',publication:{status,...(status==='published'?{delivery_verified:true,x_url:'https://x.com/fixture/status/1234567890'}:{})}})];
  const p=await page({payload});await p.select();assert.match(p.$('review-summary').textContent,expected);
  assert.match(p.$('review-cost').textContent,/逐条人工审核/);assert.doesNotMatch(p.$('review-summary').textContent,/通过独立审核/);
  assert.equal(p.$('draft-text').disabled,true);assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});

test('mobile never promotes a bare published flag to actual X delivery',async()=>{
  const payload=manualPayload();payload.selection=manualSelection();payload.drafts=[draft({status:'approved',review_mode:'owner_manual',publication:{status:'published'}})];
  const p=await page({payload});await p.select();assert.match(p.$('review-summary').textContent,/不能确认已发布/);assert.doesNotMatch(p.$('review-summary').textContent,/已取得实际/);
});


test('GPT guide is folded, offers natural-language controls and performs no mutation',async()=>{
  const p=await page();assert.equal(p.$('gpt-guide').hasAttribute('open'),false);
  assert.match(p.$('gpt-guide').textContent,/查看我的草稿/);assert.match(p.$('gpt-guide').textContent,/帮我选题写稿/);
  assert.match(p.$('gpt-guide').textContent,/保存这版/);assert.match(p.$('gpt-guide').textContent,/准备发布/);assert.match(p.$('gpt-guide').textContent,/核对发送状态/);
  assert.equal(p.document.querySelectorAll('.studio-gpt-actions button').length,1);assert.equal(p.$('copy-gpt-guide').disabled,false);
  const before=p.calls.length;await p.$('copy-gpt-guide').onclick();assert.equal(p.calls.length,before);
  assert.equal(p.copied.length,1);assert.equal(p.copied[0],p.$('gpt-guide-prompt').textContent);
  assert.match(p.copied[0],/逐条明确确认/);assert.match(p.copied[0],/不重复发送/);assert.match(p.copied[0],/无需让我复制 JSON/);
  assert.match(p.copied[0],/不能绕过暂停或排期/);assert.ok(!p.copied[0].includes('fixture-source-one'));assert.ok(!p.copied[0].includes(csrf));
  assert.match(p.$('gpt-guide-copy-state').textContent,/没有保存、发送或更改权限/);assert.equal(p.storage.size,0);
});

test('GPT guide clipboard denial opens selectable instructions without a fallback network request',async()=>{
  const p=await page({clipboardDenied:true}),before=p.calls.length;
  await p.$('copy-gpt-guide').onclick();assert.equal(p.copied.length,0);assert.equal(p.$('gpt-guide-text').hasAttribute('open'),true);
  assert.match(p.$('gpt-guide-copy-state').textContent,/复制未获浏览器允许/);assert.match(p.$('gpt-guide-copy-state').textContent,/手动复制/);
  assert.equal(p.calls.length,before);assert.equal(p.storage.size,0);
});

test('configured connection flags never become a current verified GPT connection',async()=>{
  for(const capabilities of [{mcp_connected:true,mcp_enabled:true},{mcp_status:'draft_received',last_chatgpt_save_at:'bad-date'}]){
    const p=await page({payload:{...clone(fixture),capabilities}});assert.equal(p.$('gpt-connection-state').textContent,'连接待核验');
    assert.match(p.$('gpt-connection-note').textContent,/尚未验证/);assert.doesNotMatch(p.$('gpt-connection-note').textContent,/已经接通|已连接成功/);
    assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
  }
});

test('historical GPT save evidence is dated and does not certify tools or publishing permission',async()=>{
  const p=await page({payload:{...clone(fixture),capabilities:{mcp_status:'draft_received',last_chatgpt_save_at:now,mcp_connected:true}}});
  assert.equal(p.$('gpt-connection-state').textContent,'有历史保存回执');assert.match(p.$('gpt-connection-note').textContent,/只证明历史保存/);
  assert.match(p.$('gpt-connection-note').textContent,/可用工具和发送权限仍需/);assert.match(p.$('gpt-connection-note').textContent,/2026/);
  assert.match(p.$('mcp-connection').textContent,/当前连接有效性未核验/);
});

test('unavailable workbench and lost session lock chat-guide clipboard controls',async()=>{
  const disabled=await page({payload:{...clone(fixture),state:'disabled'}});assert.equal(disabled.$('copy-gpt-guide').disabled,true);
  await disabled.$('copy-gpt-guide').onclick();assert.equal(disabled.copied.length,0);
  let lost=false;const p=await page({fetcher:async(url,options,payload,next)=>lost?Response.json({},{status:401}):next(url,options)});
  lost=true;await p.$('retry').onclick();assert.equal(p.$('copy-gpt-guide').disabled,true);await p.$('copy-gpt-guide').onclick();assert.equal(p.copied.length,0);
});

function selectDelivery(p,mode){const select=p.$('delivery-mode');for(const option of select.querySelectorAll('option'))option.removeAttribute('selected');select.querySelector('[value="'+mode+'"]').setAttribute('selected','');}
function publicationFixture(){const payload=manualPayload();payload.drafts=[draft()];payload.selection=manualSelection();payload.capabilities={manual_publication_enabled:true};return payload;}
const publicPreview=mode=>({preview:{version:2,draft_id:draftId,revision:1,delivery_mode:mode,text:draft().text+'\nhttps://example.com/source',target:{account_id:'12345',channel_id:'a'.repeat(24)},confirm_until:'2026-10-23T04:10:00Z'},preview_hash:'b'.repeat(64),warning:'等待真实回执'});
function publicationFetcher({lose=false,status='requested',published=false,url=null}={}){
  let receipt;
  return async(path,options,payload,next)=>{
    if(path==='/api/studio/publication/prepare')return Response.json(publicPreview(JSON.parse(options.body).delivery_mode));
    if(path==='/api/studio/publication/confirm'){const input=JSON.parse(options.body);receipt={id:input.operation_id,status,delivery_mode:input.delivery_mode,published,result:{status,delivery_verified:published,x_url:url}};if(lose)throw Error('response lost after commit');return Response.json({publication:receipt});}
    if(path.startsWith('/api/studio/publication/status?'))return Response.json({publication:receipt});
    return next(path,options);
  };
}
test('publication requires fresh saved manual draft, full preview and an explicit checked confirmation',async()=>{
  const p=await page({payload:publicationFixture(),fetcher:publicationFetcher()});await p.select();
  selectDelivery(p,'random_queue');await p.$('prepare-publication').onclick();
  assert.equal(p.$('publication-text').textContent,publicPreview('random_queue').preview.text);assert.match(p.$('publication-target').textContent,/随机排队/);
  assert.equal(p.$('confirm-publication').disabled,true);await p.$('confirm-publication').onclick();assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,0);
  p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
  const call=p.calls.find(c=>c.url.endsWith('/confirm'));assert.equal(JSON.parse(call.options.body).delivery_mode,'random_queue');assert.equal(JSON.parse(call.options.body).text,publicPreview('random_queue').preview.text);
  assert.match(p.$('publication-result').textContent,/等待服务器/);assert.equal(p.$('publication-link').classList.contains('hidden'),true);assert.equal(p.$('confirm-publication').disabled,true);
});
test('changing delivery mode or editing invalidates the exact preview and checked approval',async()=>{
  const p=await page({payload:publicationFixture(),fetcher:publicationFetcher()});await p.select();selectDelivery(p,'random_queue');await p.$('prepare-publication').onclick();
  p.$('publication-approved').checked=true;p.$('publication-approved').onchange();selectDelivery(p,'publish_now');p.$('delivery-mode').onchange();
  assert.equal(p.$('publication-approved').checked,false);assert.equal(p.$('confirm-publication').disabled,true);
  await p.$('prepare-publication').onclick();assert.match(p.$('publication-target').textContent,/立即发布/);
  p.$('draft-text').value+=' 改字';p.$('draft-text').oninput();assert.equal(p.$('confirm-publication').disabled,true);assert.equal(p.$('publication-preview-panel').classList.contains('hidden'),true);
});
test('unknown publication is recovered by its same operation ID without a second POST',async()=>{
  const p=await page({payload:publicationFixture(),fetcher:publicationFetcher({lose:true})});await p.select();selectDelivery(p,'publish_now');await p.$('prepare-publication').onclick();
  p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();assert.equal(p.storage.size,1);
  const submitted=JSON.parse(p.calls.find(c=>c.url.endsWith('/confirm')).options.body);await p.$('check-operation').onclick();
  assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,1);assert.ok(p.calls.some(c=>c.url==='/api/studio/publication/status?id='+submitted.operation_id));assert.equal(p.storage.size,0);
});
test('a queue receipt or malformed X URL never displays publication success',async()=>{
  for(const params of [{status:'queued',published:false},{status:'published',published:true,url:'https://evil.example/post/123'}]){
    const p=await page({payload:publicationFixture(),fetcher:publicationFetcher(params)});await p.select();selectDelivery(p,'random_queue');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
    assert.doesNotMatch(p.$('publication-result').textContent,/已核实发布到 X/);assert.equal(p.$('publication-link').classList.contains('hidden'),true);
  }
});
test('verified X receipt exposes only the original post link',async()=>{
  const url='https://x.com/example/status/123456789';const p=await page({payload:publicationFixture(),fetcher:publicationFetcher({status:'published',published:true,url})});await p.select();selectDelivery(p,'publish_now');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
  assert.match(p.$('publication-result').textContent,/已核实发布到 X/);assert.equal(p.$('publication-link').getAttribute('href'),url);
});

test('a lost authenticated readback retains the original publication operation across login',async()=>{
  let readLost=true;const base=publicationFetcher();const p=await page({payload:publicationFixture(),fetcher:async(path,options,payload,next)=>path.startsWith('/api/studio/publication/status?')&&readLost?Response.json({},{status:401}):base(path,options,payload,next)});
  await p.select();selectDelivery(p,'publish_now');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
  assert.equal(p.storage.size,1);assert.equal(p.$('publication-text').textContent,'');readLost=false;await p.$('retry').onclick();await p.$('check-operation').onclick();
  assert.equal(p.storage.size,0);assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,1);
});
test('a concurrent confirmation resolves the existing same-revision operation without submitting again',async()=>{
  const base=publicationFetcher();let duplicate=false;const p=await page({payload:publicationFixture(),fetcher:async(path,options,payload,next)=>{
    if(path.endsWith('/confirm')){duplicate=true;return Response.json({error:'publication_already_requested'},{status:409});}
    if(duplicate&&path.startsWith('/api/studio/draft?'))return Response.json({draft:{...draft(),publication:{id:operationId,revision:1}}});
    if(path.startsWith('/api/studio/publication/status?'))return Response.json({publication:{id:operationId,status:'requested',published:false,result:{}}});
    return base(path,options,payload,next);
  }});
  await p.select();selectDelivery(p,'random_queue');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
  assert.equal(p.storage.size,0);assert.match(p.$('notice').textContent,/读取原回执/);assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,1);assert.ok(p.calls.some(c=>c.url.endsWith('/status?id='+operationId)));
});
test('a safe rejection explains a new revision while an unknown result never invites resubmission',async()=>{
  for(const status of ['rejected','unknown']){
    const base=publicationFetcher();const p=await page({payload:publicationFixture(),fetcher:async(path,options,payload,next)=>{
      if(path.startsWith('/api/studio/publication/status?'))return Response.json({publication:{id:new URL(path,'https://example.com').searchParams.get('id'),status,published:false,result:{status,requires_new_confirmation:true}}});
      return base(path,options,payload,next);
    }});
    await p.select();selectDelivery(p,'random_queue');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
    if(status==='rejected')assert.match(p.$('publication-result').textContent,/保存新版本/);else assert.doesNotMatch(p.$('publication-result').textContent,/保存新版本|重新提交/);
    assert.equal(p.$('prepare-publication').disabled,true);assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,1);
  }
});
test('a known pre-insert rejection releases only the unsent operation and invalidates its preview',async()=>{
  for(const code of ['confirmation_expired','workbench_busy','operation_conflict']){
    const base=publicationFetcher();const p=await page({payload:publicationFixture(),fetcher:async(path,options,payload,next)=>path.endsWith('/confirm')?Response.json({error:code},{status:409}):base(path,options,payload,next)});
    await p.select();selectDelivery(p,'publish_now');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
    const conflict=code==='operation_conflict';assert.equal(p.storage.size,conflict?1:0);assert.equal(p.$('prepare-publication').disabled,conflict);
    assert.equal(p.$('confirm-publication').disabled,true);assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,1);
  }
});
test('duplicate lookup failure never strands the new operation that was not inserted',async()=>{
  let duplicate=false;const base=publicationFetcher();const p=await page({payload:publicationFixture(),fetcher:async(path,options,payload,next)=>{
    if(path.endsWith('/confirm')){duplicate=true;return Response.json({error:'publication_already_requested'},{status:409});}
    if(duplicate&&path.startsWith('/api/studio/draft?'))return Response.json({error:'studio_unavailable'},{status:503});
    return base(path,options,payload,next);
  }});
  await p.select();selectDelivery(p,'random_queue');await p.$('prepare-publication').onclick();p.$('publication-approved').checked=true;p.$('publication-approved').onchange();await p.$('confirm-publication').onclick();
  assert.equal(p.storage.size,0);assert.equal(p.$('confirm-publication').disabled,true);assert.match(p.$('notice').textContent,/刷新草稿查看原请求/);assert.equal(p.calls.filter(c=>c.url.endsWith('/confirm')).length,1);
});
