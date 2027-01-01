import test from 'node:test';
import assert from 'node:assert/strict';
import { readCurrentRolePrompts, marketHoursBlocked, validateQuotaConfig, QuotaGuard, buildHistoricalSnapshot, decisionFromJudge, generateRole } from './backtesting_lab.mjs';

const models = {bull:'gemini-3.1-flash-lite',bear:'gemini-3.1-flash-lite',judge:'gemini-3.5-flash-lite'};
const outside = new Date('2026-12-28T16:30:00+05:30');
const config=(at=outside)=>({isolated_project_confirmed:true,free_tier_confirmed:true,measurement_source:'manual_provider_quota', measured_at:at.toISOString(),max_total_requests:3,max_requests_per_minute:12,remaining_by_model:{'gemini-3.1-flash-lite':8,'gemini-3.5-flash-lite':7},reserve_by_model:{'gemini-3.1-flash-lite':6,'gemini-3.5-flash-lite':6}});

test('source-only role config matches current PaperTrade models and prompts without importing live state',()=>{
  const r=readCurrentRolePrompts();
  assert.deepEqual(r.models,models);
  assert.match(r.prompts.bull,/BULLISH/);assert.match(r.prompts.bear,/BEARISH/);
  assert.match(r.prompts.judge,/₹2,000 max budget/);
  assert.match(r.prompts.judge,/recorded analysis always use research_direction and NO_TRADE/i);
  assert.match(r.fingerprint,/^[a-f0-9]{64}$/);
});
test('actual wall clock market-hours fail closed with conservative IST buffer',()=>{
  for(const t of ['2026-12-28T08:45:00+05:30','2026-12-28T09:15:00+05:30','2026-12-28T15:55:00+05:30'])assert.equal(marketHoursBlocked(new Date(t)),true);
  assert.equal(marketHoursBlocked(outside),false);
  assert.equal(marketHoursBlocked(new Date('2026-12-27T10:00:00+05:30')),false);
});
test('requires fresh measured quota, distinct isolated free tier and reserve; no defaults',()=>{
  assert.throws(()=>validateQuotaConfig({},models,outside),/isolated/);
  assert.throws(()=>validateQuotaConfig({...config(),measured_at:'2026-12-28T15:00:00+05:30'},models,outside),/older/);
  assert.throws(()=>validateQuotaConfig({...config(),max_requests_per_minute:13},models,outside),/max_requests_per_minute/);
  assert.throws(()=>validateQuotaConfig({...config(),reserve_by_model:{}},models,outside),/reserved quota/);
  assert.deepEqual(validateQuotaConfig(config(),models,outside),{'gemini-3.1-flash-lite':2,'gemini-3.5-flash-lite':1});
});
test('quota guard counts every attempt, blocks next debate and paces sequential calls',async()=>{
  let time=outside.getTime();const delays=[];
  const guard=new QuotaGuard(config(),models,{now:()=>new Date(time),sleep:async(ms)=>{delays.push(ms);time+=ms;}});
  assert.equal(guard.canStartDebate(),true);
  await guard.reserve(models.bull);await guard.reserve(models.bear);await guard.reserve(models.judge);
  assert.equal(guard.total,3);assert.deepEqual(delays,[5000,5000]);
  assert.equal(guard.canStartDebate(),false);
  await assert.rejects(guard.reserve(models.judge),/quota limit/);
});
test('no provider call when market open or quota invalid, and 429 stops without retry',async()=>{
  let calls=0; const fetchImpl=async()=>{calls++;return {ok:false,status:429};};
  const during=new Date('2026-12-28T11:00:00+05:30');
  const blocked=new QuotaGuard(config(during),models,{now:()=>during});
  await assert.rejects(generateRole('bull','test',{},models.bull,{guard:blocked,apiKey:'TEST-FIXTURE',fetchImpl}),/blocked/);
  assert.equal(calls,0);
  const guard=new QuotaGuard(config(),models,{now:()=>outside});
  let attempts=0;
  await assert.rejects(generateRole('bull','test',{},models.bull,{guard,apiKey:'TEST-FIXTURE',fetchImpl,recordAttempt:()=>attempts++}),/429.*no retry/);
  assert.equal(calls,1);assert.equal(attempts,1);assert.equal(guard.total,1);
});
test('actual provider request shape uses role model only, explicit header and JSON, with a mocked response',async()=>{
  let captured;
  const mock=async(url,opts)=>{captured={url,opts};return {ok:true,json:async()=>({candidates:[{content:{parts:[{text:JSON.stringify({confidence:7,strike:25000,thesis:'test only',arguments:['fixture']})}]}}]})};};
  const out=await generateRole('bull','system test',{symbol:'NIFTY'},models.bull,{guard:new QuotaGuard(config(),models,{now:()=>outside}),apiKey:'TEST-FIXTURE',fetchImpl:mock});
  assert.equal(out.confidence,7);assert.match(captured.url,/gemini-3\.1-flash-lite:generateContent$/);
  assert.equal(captured.opts.headers['x-goog-api-key'],'TEST-FIXTURE');
  assert.equal(JSON.parse(captured.opts.body).generationConfig.responseMimeType,'application/json');
  assert.equal(captured.opts.redirect,'error');
});
function mockDataset(){
  const t='2026-02-02T09:20:00+05:30',future='2026-02-02T09:25:00+05:30';
  const bar=(timestamp,price)=>({timestamp,open:price,high:price+1,low:price-1,close:price});
  return {t,future,dataset:{spot:[bar(t,25000),bar(future,99999)],contracts:[
    {symbol:'NIFTY03FEB2625250CE',expiry:'2026-02-03',strike:25250,option_type:'CE',lot_size:65,bars:[{...bar(t,20),bid:19.9,ask:20,bid_qty:65,ask_qty:65},{...bar(future,100),bid:99,ask:100,bid_qty:999,ask_qty:999}]},
    {symbol:'NIFTY03FEB2624750PE',expiry:'2026-02-03',strike:24750,option_type:'PE',lot_size:65,bars:[{...bar(t,20),bid:19.9,ask:20,ask_qty:65,open_interest:1000,volume:25}]}
  ]}};
}
test('historical snapshot test fixture reveals no future price or quote; missing indicators and displayed size fail closed',()=>{
  const {dataset,t}=mockDataset();const snapshot=buildHistoricalSnapshot(dataset,t);
  assert.equal(snapshot.spot_price,25000);assert.equal(snapshot.ema_20,null);assert.equal(snapshot.vwap,null);assert.equal(snapshot.pcr,null);
  assert.equal(snapshot.timeframes['1m'].direction,'UNKNOWN');assert.equal(snapshot.affordable_contracts.length,1);
  assert.equal(snapshot.affordable_contracts[0].ask,20);assert.equal(snapshot.affordable_contracts[0].ask_qty,65);
  const nonExecutable=snapshot.observed_option_candles.find(c=>c.option_type==='PE');
  assert.equal(nonExecutable.close_is_not_executable,true);assert.equal(nonExecutable.open_interest,1000);assert.equal(nonExecutable.volume,25);
  assert.equal(snapshot.observed_oi_subset.scope,'imported_nearby_contract_subset_not_market_pcr');assert.equal(snapshot.pcr,null);
  dataset.spot[1].close=50000;dataset.contracts[0].bars[1].ask=999;
  assert.deepEqual(buildHistoricalSnapshot(dataset,t),snapshot);
});
test('recorded Judge never creates a live verdict; valid research plan yields only delayed hypothetical decision',()=>{
  const {dataset,t}=mockDataset(),snapshot=buildHistoricalSnapshot(dataset,t);
  const judge={verdict:'NO_TRADE',research_direction:'BUY CE',contract_symbol:'NIFTY03FEB2625250CE',recommended_strike:25250,entry_price:20,stop_loss:15,target:25,confidence:7,reasoning:'TEST ONLY'};
  const d=decisionFromJudge(snapshot,judge,'baseline',30);
  assert.equal(d.historical_judge_verdict,'NO_TRADE');assert.equal(d.verdict,'BUY CE');
  assert.equal(d.available_at,'2026-02-02T09:20:30+05:30');assert.equal(d.contract,judge.contract_symbol);
  const bad=decisionFromJudge(snapshot,{...judge,entry_price:21},'baseline',30);
  assert.equal(bad.verdict,'NO_TRADE');assert.equal(bad.contract,null);assert.match(bad.reasoning,/Unexecutable/);
});

test('isolated runner pauses at clean quota boundary, requires fresh measurement, does not enter holdout when required exchange sessions are missing; mocked provider only',async()=>{
  const fs=await import('node:fs');const os=await import('node:os');const path=await import('node:path');
  const {runGeminiResearch}=await import('./backtesting_lab.mjs');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'lab-runner-test-'));
  const keyFile=path.join(dir,'fake-key'),checkpointFile=path.join(dir,'checkpoint.json'),outputFile=path.join(dir,'result.json');
  fs.writeFileSync(keyFile,'TEST_ONLY_FAKE_KEY_12345678901234567890',{mode:0o600});
  const dates=['2026-02-02','2026-03-02','2026-04-01'];
  const times=Array.from({length:75},(_,i)=>{const min=560+i*5;return String(Math.floor(min/60)).padStart(2,'0')+':'+String(min%60).padStart(2,'0')+':00';});
  const bars=dates.flatMap(date=>times.map((t,i)=>({timestamp:date+'T'+t+'+05:30',open:25000+i,high:25001+i,low:24999+i,close:25000+i})));
  // Completely artificial unit-test observations; not presented as real historical data.
  const symbol='NIFTY28APR2625000CE';
  const option=dates.flatMap(date=>times.map((t,i)=>{const price=i<2?20:25;return{timestamp:date+'T'+t+'+05:30',open:price,high:price+.1,low:price-.1,close:price,bid:price-.05,ask:price,bid_qty:65,ask_qty:65};}));
  const raw={schema_version:1,provenance:'historical_exact_options',source:'TEST HARNESS ONLY — synthetic observations for mocked orchestration, never real results',spot:bars,contracts:[{symbol,expiry:'2026-04-28',strike:25000,option_type:'CE',lot_size:65,bars:option}],decisions:[]};
  let now=outside.getTime();
  const cfg=()=>({...config(new Date(now)),max_total_requests:300,remaining_by_model:{[models.bull]:1000,[models.judge]:1000},reserve_by_model:{[models.bull]:10,[models.judge]:10},decision_latency_seconds:30,variants:[{id:'baseline',judge_advice:''},{id:'candidate',judge_advice:'Consider support bounce risk.'}]});
  const calls=[];
  const fetchImpl=async(url,request)=>{
    const body=JSON.parse(request.body),system=body.systemInstruction.parts[0].text,payload=JSON.parse(body.contents[0].parts[0].text);
    const judge=url.includes(models.judge),snap=judge?payload.snapshot:payload;
    calls.push({judge,at:snap.timestamp,candidate:system.includes('Predeclared lab-only candidate advisory')});
    const answer=judge?{verdict:'NO_TRADE',research_direction:snap.timestamp.includes('09:20:00')?'BUY CE':'NO_TRADE',contract_symbol:symbol,recommended_strike:25000,entry_price:20,stop_loss:16,target:23,confidence:7,reasoning:'mocked Judge'}:{confidence:7,strike:25000,thesis:'mocked role',arguments:['test only']};
    return {ok:true,json:async()=>({candidates:[{content:{parts:[{text:JSON.stringify(answer)}]}}]})};
  };
  const opts={keyFile,checkpointFile,outputFile,fetchImpl,clock:()=>new Date(now),sleep:async(ms)=>{now+=ms;}};
  try{
    const first=cfg();first.max_total_requests=3;
    const paused=await runGeminiResearch(raw,first,opts);
    assert.equal(paused.status,'PAUSED_QUOTA');assert.equal(calls.length,3);assert.equal(paused.completed_decisions,1);
    assert.equal(fs.existsSync(outputFile),false);
    await assert.rejects(runGeminiResearch(raw,first,opts),/fresh provider quota measurement/);assert.equal(calls.length,3);
    let complete;
    for(let i=0;i<5;i++){now+=1000;complete=await runGeminiResearch(raw,cfg(),opts);if(complete.status!=='PAUSED_QUOTA')break;}
    assert.equal(complete.status,'BLOCKED_NO_COMPARABLE_CANDIDATE');
    assert.equal(calls.some(c=>c.at.startsWith('2026-04')),false);
    const result=JSON.parse(fs.readFileSync(outputFile,'utf8'));
    assert.equal(result.result.selected_variant,null);
    assert.equal(result.dataset.decision_provenance.selection_frozen_before_holdout,false);
    assert.equal(JSON.stringify(result).includes('TEST_ONLY_FAKE_KEY'),false);
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('candle estimate adapter uses only observed same-time candidate close; no fabricated quote or future minute exposure',()=>{
  const {dataset,t}=mockDataset();
  dataset.evaluation_mode='CANDLE_ESTIMATE';dataset.minute_volume_unit='contracts_quantity';
  for(const c of dataset.contracts){c.bars[0].volume=650;c.minute_bars=[['2026-02-02T09:22:00+05:30',999,999,999,999,650]];}
  const snapshot=buildHistoricalSnapshot(dataset,t);
  assert.equal(snapshot.evaluation_mode,'CANDLE_ESTIMATE');assert.equal(snapshot.affordable_contracts.length,0);
  assert.equal(snapshot.estimated_candidate_contracts.length,2);
  const cand=snapshot.estimated_candidate_contracts.find(c=>c.option_type==='CE');
  assert.equal(cand.historical_close,20);assert.equal(cand.observed_volume,650);
  assert.equal('bid' in cand,false);assert.equal('ask' in cand,false);
  dataset.contracts[0].minute_bars[0][1]=888;
  assert.deepEqual(buildHistoricalSnapshot(dataset,t),snapshot);
  const judge={verdict:'NO_TRADE',research_direction:'BUY CE',contract_symbol:cand.symbol,recommended_strike:cand.strike,entry_price:20,stop_loss:16,target:25,confidence:7,reasoning:'mock research only'};
  const d=decisionFromJudge(snapshot,judge,'baseline',30);
  assert.equal(d.actual_verdict,'NO_TRADE');assert.equal(d.verdict,'BUY CE');assert.equal(d.research_direction,'BUY CE');
  assert.equal(decisionFromJudge(snapshot,{...judge,entry_price:999},'baseline',30).verdict,'NO_TRADE');
});

test('estimated research phase only starts baseline February and blocks early comparison, stale quota and incomplete calendar; mocked provider',async()=>{
  const fs=await import('node:fs'),os=await import('node:os'),path=await import('node:path');
  const {runGeminiResearch}=await import('./backtesting_lab.mjs');
  const {expectedSessionDates}=await import('../frontend/src/backtesting/engine.js');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'estimated-runner-test-'));
  const keyFile=path.join(dir,'mock-key'),checkpointFile=path.join(dir,'checkpoint.json'),outputFile=path.join(dir,'result.json');
  fs.writeFileSync(keyFile,'TEST_ONLY_FAKE_KEY_12345678901234567890',{mode:0o600});
  const dates=expectedSessionDates();
  const spots=dates.flatMap(date=>Array.from({length:75},(_,i)=>{const min=560+i*5,t=String(Math.floor(min/60)).padStart(2,'0')+':'+String(min%60).padStart(2,'0')+':00';return{timestamp:date+'T'+t+'+05:30',open:25000,high:25001,low:24999,close:25000};}));
  const symbol='NIFTY28APR2625000CE';
  const contracts=[{symbol,expiry:'2026-04-30',strike:25000,option_type:'CE',lot_size:65,bars:dates.map(date=>({timestamp:date+'T09:20:00+05:30',open:20,high:21,low:19,close:20,volume:650})),minute_bars:dates.map(date=>[date+'T09:22:00+05:30',20,24,19,23,650])}];
  const raw={schema_version:1,provenance:'historical_exact_options',source:'TEST HARNESS ONLY — synthetic mocked provider observations, not real results',evaluation_mode:'CANDLE_ESTIMATE',minute_volume_unit:'contracts_quantity',spot:spots,contracts,decisions:[]};
  let now=outside.getTime(),calls=[];
  const fetchImpl=async(url,request)=>{
    const body=JSON.parse(request.body),system=body.systemInstruction.parts[0].text,payload=JSON.parse(body.contents[0].parts[0].text);
    const judge=url.includes(models.judge),snap=judge?payload.snapshot:payload;
    calls.push({judge,t:snap.timestamp,hasCandidateAdvisory:system.includes('Predeclared lab-only candidate advisory'),estimate:snap.evaluation_mode});
    const answer=judge?{verdict:'NO_TRADE',research_direction:'BUY CE',contract_symbol:symbol,recommended_strike:25000,entry_price:20,stop_loss:16,target:23,confidence:7,reasoning:'estimated mock'}:{confidence:7,strike:25000,thesis:'mocked role',arguments:['test only']};
    return{ok:true,json:async()=>({candidates:[{content:{parts:[{text:JSON.stringify(answer)}]}}]})};
  };
  const c=(phase,variants)=>({...config(new Date(now)),research_phase:phase,discovery_reviewed:phase==='COMPARE_HOLDOUT',decision_latency_seconds:30,variants,max_total_requests:3,remaining_by_model:{[models.bull]:100,[models.judge]:100},reserve_by_model:{[models.bull]:1,[models.judge]:1}});
  const baseline=[{id:'baseline',judge_advice:''}],candidate=[...baseline,{id:'candidate',judge_advice:'Review support risk.'}];
  const opts={keyFile,checkpointFile,outputFile,fetchImpl,clock:()=>new Date(now),sleep:async(ms)=>{now+=ms;}};
  try{
    await assert.rejects(runGeminiResearch(raw,c('COMPARE_HOLDOUT',candidate),opts),/Complete baseline-only February/);assert.equal(calls.length,0);
    await assert.rejects(runGeminiResearch(raw,c('DISCOVERY',candidate),opts),/Discovery requires baseline only/);assert.equal(calls.length,0);
    await assert.rejects(runGeminiResearch({...raw,spot:spots.slice(1)},c('DISCOVERY',baseline),opts),/complete target spot calendar/);assert.equal(calls.length,0);
    const first=c('DISCOVERY',baseline),paused=await runGeminiResearch(raw,first,opts);
    assert.equal(paused.status,'PAUSED_QUOTA');assert.equal(paused.phase,'DISCOVERY');assert.equal(calls.length,3);
    assert.ok(calls.every(x=>x.t.startsWith('2026-02')&&x.estimate==='CANDLE_ESTIMATE'&&!x.hasCandidateAdvisory));
    const saved=JSON.parse(fs.readFileSync(checkpointFile,'utf8'));assert.equal(saved.decisions[0].actual_verdict,'NO_TRADE');assert.equal(saved.discovery_complete,false);
    await assert.rejects(runGeminiResearch(raw,first,opts),/fresh provider quota measurement/);assert.equal(calls.length,3);
    now+=1000;
    await assert.rejects(runGeminiResearch(raw,c('COMPARE_HOLDOUT',candidate),opts),/Complete baseline-only February/);assert.equal(calls.length,3);
    // Simulate a locally checkpointed completed synthetic baseline without
    // thousands of fake provider calls. The runner must recompute discovery,
    // not trust these flags alone, before the first March request.
    const crypto=await import('node:crypto');
    const writeState=(value)=>{const {integrity,...body}=value;value.integrity=crypto.createHash('sha256').update(JSON.stringify(body)).digest('hex');fs.writeFileSync(checkpointFile,JSON.stringify(value));};
    saved.discovery_complete=true;saved.discovery_eligible=true;writeState(saved);
    await assert.rejects(runGeminiResearch(raw,c('COMPARE_HOLDOUT',candidate),opts),/February discovery evidence is incomplete/);assert.equal(calls.length,3);
    const feb=spots.filter(b=>b.timestamp.startsWith('2026-02')&&b.timestamp.slice(11,16)<'15:10');
    saved.decisions=feb.map((b,i)=>({timestamp:b.timestamp,available_at:b.timestamp.replace(':00+05:30',':30+05:30'),variant_id:'baseline',verdict:i===0?'BUY CE':'NO_TRADE',actual_verdict:'NO_TRADE',research_direction:i===0?'BUY CE':'NO_TRADE',...(i===0?{contract:symbol,stop_loss:16,target:23}:{}),confidence:7,reasoning:'test-only completed baseline'}));
    writeState(saved);
    now+=1000;
    const march=await runGeminiResearch(raw,c('COMPARE_HOLDOUT',candidate),opts);
    assert.equal(march.status,'PAUSED_QUOTA');assert.equal(calls.length,6);
    assert.ok(calls.slice(3).every(x=>x.t.startsWith('2026-03')));
    const frozen=JSON.parse(fs.readFileSync(checkpointFile,'utf8'));assert.deepEqual(frozen.frozen_variants,candidate);
    now+=1000;
    await assert.rejects(runGeminiResearch(raw,c('COMPARE_HOLDOUT',[...baseline,{id:'candidate',judge_advice:'Different after March started.'}]),opts),/Candidate variants frozen/);assert.equal(calls.length,6);
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});
