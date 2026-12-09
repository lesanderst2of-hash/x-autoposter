import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {sanitizeAgentTrends,displayConfig} from '../trends-agent.mjs';
import {deploymentConfig} from '../scripts/configure-deploy.mjs';
const fixture=JSON.parse(await readFile(new URL('./x-agent-display.fixture.json',import.meta.url),'utf8'));
const copy=v=>JSON.parse(JSON.stringify(v));
const check=(r=fixture.report,c=fixture.expected,n=Date.parse(fixture.now))=>sanitizeAgentTrends(r,n,c);
test('Python-validated V2 report displays true growth with unknown views and a later completion time',()=>{
 const result=check();assert.equal(result.status,'sampled');assert.equal(result.records.length,1);
 assert.equal(result.records[0].metrics.views,null);assert.equal(result.records[0].velocity_per_hour,53);
 assert.equal(result.records[0].growth.deltas.views,null);assert.equal(result.records[0].score,undefined);
 assert(!JSON.stringify(result).includes('credential_present'));
});
test('different scope, unsupported config, manual report, unknown read and expired records fail closed',()=>{
 for(const mutate of [r=>r.manual_preview=true,r=>r.config_fingerprint='f'.repeat(64),r=>r.scope='other',r=>r.requests_completed=0,
 r=>r.connection.online_verified=false,r=>r.ai_calls=1,r=>r.observed_at='2027-01-01T00:00:00Z',r=>r.sample_count=99,
 r=>r.records.push(r.records[0]),r=>r.records[0].metrics.views=false,r=>r.records[0].url='https://evil.example/post',
 r=>r.records[0].text='cfat_'+'x'.repeat(30),r=>r.records[0].growth.interactions_delta=99,
 r=>r.checked_at='2026-02-31T00:00:00Z',r=>r.baseline.records={},r=>r.baseline.records=[null],r=>r.baseline.records[0].observations[0].metrics.likes=1,r=>r.records[0].velocity_per_hour=99]){
 const r=copy(fixture.report);mutate(r);assert.equal(check(r).status,'invalid_snapshot');assert.deepEqual(check(r).records,[]);
 }
 assert.equal(check(fixture.report,fixture.expected,Date.parse(fixture.now)+3*3600000).status,'expired');
 assert.throws(()=>displayConfig({...fixture.expected,max_requests:7}));
 assert.throws(()=>displayConfig({...fixture.expected,secret:'unexpected'}));
});
test('missing data and failure states never resurrect previous samples',()=>{
 assert.equal(check(null).status,'not_sampled');assert.equal(check(null,{enabled:false}).status,'disabled');
 for(const status of ['failed','cooldown_active','connection_unavailable','discovery_only','duplicate_sample_skipped']){
  const r={...copy(fixture.report),status};const result=check(r);assert.equal(result.status,status);assert.deepEqual(result.records,[]);
 }
});
test('deployment accepts only an explicit validated display binding, never all settings',async()=>{
 const env={hyperdrive_id:'a'.repeat(32),cache_disabled:'true',team_domain:'https://fixture.cloudflareaccess.com',policy_aud:'fixtureapplicationaudience0123456',console_origin:'https://x-autoposter-console.fixture.workers.dev',TRACKING_DISPLAY_JSON:JSON.stringify(fixture.expected)};
 const settings={schedule:{mode:'random_daily',timezone:'Asia/Shanghai',daily_target:10,minimum_gap_minutes:45,random_seed:'a'.repeat(64)},private:'not-for-console'};
 const c=await deploymentConfig(env,settings);assert.deepEqual(JSON.parse(c.vars.TRACKING_DISPLAY_JSON),fixture.expected);
 assert(!JSON.stringify(c).includes('not-for-console'));
 await assert.rejects(deploymentConfig({...env,TRACKING_DISPLAY_JSON:'{"enabled":true}'},settings));
});
