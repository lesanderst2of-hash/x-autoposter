// Optional loopback-only visual fixture. No provider, database, or production calls.
// Run with Node: node cloud-console/tests/studio-demo.mjs
import {createServer} from 'node:http';
import {readFile} from 'node:fs/promises';
const root=new URL('../assets/',import.meta.url),fixture=JSON.parse(await readFile(new URL('./studio.fixture.json',import.meta.url),'utf8'));
const start=Date.now(),csrf='a'.repeat(64);
fixture.observed_at=new Date(start).toISOString();fixture.briefs[0].created_at=fixture.observed_at;fixture.briefs[0].expires_at=new Date(start+6*3600000).toISOString();fixture.briefs[0].sources[0].published_at=new Date(start-3600000).toISOString();
fixture.briefs[0].selection_mode='manual_chat';fixture.briefs[0].api_rank='not_requested';fixture.briefs[0].content_type='manual_selection';
const selection={title:'诊断工具究竟能帮到哪一步',content_type:'tool_review',news_ids:['fixture-source-one'],reason:'具体说明需要用户日志与人工核对，避免把整理线索说成保证修好。'};
const draftId='33333333-3333-4333-8333-333333333333';
fixture.drafts=[{id:draftId,brief_id:fixture.briefs[0].id,text:'日志看得头大，先让工具整理线索也挺实用。\n\n但“帮你梳理”离“保证修好”还差一步。官方也写了，诊断结果需要人工核对。',claims:[{statement:'诊断结果仍需要人工核对。',source_id:'fixture-source-one',quote:'官方说明明确表示诊断结果需要人工核对'}],revision:1,status:'editing',producer:'console',created_at:fixture.observed_at,updated_at:fixture.observed_at,rejection_code:null,approval_post_id:null,audit_usage_id:null}];
const revisions=[structuredClone(fixture.drafts[0])];
const paths=new Map([['/studio','studio.html'],['/studio.js','studio.js'],['/studio.css','studio.css'],['/style.css','style.css']]);
const json=(res,value,status=200)=>{res.writeHead(status,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});res.end(JSON.stringify(value));};
const server=createServer(async(req,res)=>{
  try{const url=new URL(req.url,'http://127.0.0.1');
    if(req.method==='GET'&&paths.has(url.pathname)){const file=paths.get(url.pathname);let raw=await readFile(new URL(file,root),'utf8');if(file==='studio.html')raw=raw.replace('选题与改稿走聊天 · 不调用模型 API','离线演示 · 模拟数据').replace('<title>内容工作台','<title>离线演示 · 内容工作台').replace('<div id="studio-app"', '<p class="notice">离线演示：全部为模拟资料，不连接云端；本演示不写入数据库。</p><div id="studio-app"');res.writeHead(200,{'Content-Type':file.endsWith('.js')?'application/javascript; charset=utf-8':file.endsWith('.css')?'text/css; charset=utf-8':'text/html; charset=utf-8','Cache-Control':'no-store'});res.end(raw);return;}
    if(req.method==='GET'&&url.pathname==='/api/session'){json(res,{authenticated:true,csrf_token:csrf});return;}
    if(req.method==='GET'&&url.pathname==='/api/studio'){json(res,fixture);return;}
    if(req.method==='GET'&&url.pathname==='/api/studio/draft'){const d=fixture.drafts.find(d=>d.id===url.searchParams.get('id'));json(res,d?{draft:d,brief:fixture.briefs.find(b=>b.id===d.brief_id),revisions,selection}: {error:'demo_draft_not_found'},d?200:404);return;}
    if(req.method==='GET'&&url.pathname==='/api/studio/operation'){json(res,{operation:null});return;}
    if(req.method!=='GET'){json(res,{error:'offline_demo_read_only'},405);return;}
    json(res,{error:'offline_demo_route_only'},404);
  }catch{json(res,{error:'offline_demo_invalid_request'},400);}
});
server.listen(0,'127.0.0.1',()=>{console.log('Offline fixture only: http://127.0.0.1:'+server.address().port+'/studio#draft='+draftId);});
