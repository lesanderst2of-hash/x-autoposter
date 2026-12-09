/* Local-only, synthetic, read-only visual review. Never deploy this script. */
import http from 'node:http';
import {readFile} from 'node:fs/promises';
import {BASELINE_MIX,dashboard} from '../cloud-console/analytics-report.mjs';
const base=new URL('../cloud-console/',import.meta.url),fixture=JSON.parse(await readFile(new URL('tests/analytics.fixture.json',base),'utf8'));
const now=Date.parse('2026-10-18T00:00:00Z'),assets={'/analytics':'analytics.html','/analytics.js':'analytics.js','/analytics.css':'analytics.css','/style.css':'style.css'};
const server=http.createServer(async(req,res)=>{
  const url=new URL(req.url,'http://127.0.0.1');res.setHeader('Cache-Control','no-store');
  if(req.method!=='GET'){res.writeHead(405);res.end('Read-only offline preview');return;}
  if(url.pathname==='/api/session'){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({authenticated:true,csrf_token:'a'.repeat(64)}));return;}
  if(url.pathname==='/api/analytics'){
    const report=dashboard(fixture.posts,fixture.snapshots,fixture.account_days,now,{provider:url.searchParams.get('provider')||'buffer',hours:Number(url.searchParams.get('hours')||24),days:Number(url.searchParams.get('days')||28)});
    res.setHeader('Content-Type','application/json');res.end(JSON.stringify({state:'ready',synthetic:true,observed_at:new Date(now).toISOString(),report,operations:[],checkpoints:[{status:'complete',count:12}],reports:[{id:'demo',week_start:'2026-10-12',report_json:JSON.stringify(report),ai_status:'not_requested'}],strategies:[{id:'1'.repeat(64),status:'proposed',proposal_json:JSON.stringify({hypothesis:'示例：项目介绍和其他类别均只有少量样本，尚不能按表现调整。可在原内容基础上试验更具体的开头。',content_mix:BASELINE_MIX,posting_hours:[9,20],exploration_percent:30})}],capabilities:{buffer:'离线演示，不连接 Buffer；真实 insightsRead 尚待核验',x_official:'未接通，需官方授权与费用批准',csv:'支持本人导出的规范 CSV，演示环境拒绝所有写入',profile_visits:'未知不补零',follows:'单帖归因关注未知；账号净增关注另列，不分摊给帖子'}}));return;
  }
  const name=assets[url.pathname];if(!name){res.writeHead(404);res.end();return;}
  let body=await readFile(new URL('assets/'+name,base));
  if(name.endsWith('.html')){body=Buffer.from(body.toString().replace('积累样本，按转化逐步调整','离线演示 · 以下全部为合成测试数据'));res.setHeader('Content-Type','text/html; charset=utf-8');}
  else res.setHeader('Content-Type',name.endsWith('.js')?'text/javascript; charset=utf-8':'text/css; charset=utf-8');res.end(body);
});
server.listen(8793,'127.0.0.1',()=>console.log('Synthetic read-only preview: http://127.0.0.1:8793/analytics'));
for(const sig of ['SIGTERM','SIGINT'])process.on(sig,()=>server.close(()=>process.exit(0)));
