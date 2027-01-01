import test from 'node:test';
import assert from 'node:assert/strict';
import {validateDataset as validate, partitionDates, runLab as run, estimateCharges, LAB_CONFIG, LAB_PERIOD, expectedSessionDates, isExpectedSessionDate, stageCoverage, selectCandidate} from '../src/backtesting/engine.js';
import {createFixtureDataset} from './fixtures/backtesting_fixture.js';
const validateDataset=(raw)=>validate(raw,{allowFixture:true});
const runLab=(raw,options={})=>run(raw,{...options,allowFixture:true});
const clone=()=>structuredClone(createFixtureDataset());
const day='2026-12-28';
const training=(r)=>r.stages.discovery.variants.baseline;
const first=(r)=>training(r).trades[0];

test('explicit synthetic fixture runs disjoint chronological research phases with observed fills',()=>{
  const d=clone(),r=runLab(d),parts=partitionDates(validateDataset(d));
  assert.deepEqual(parts,{discovery:['2026-12-28','2026-12-29'],comparison:['2026-12-30'],holdout:['2026-12-31']});
  assert.equal(r.provenance,'synthetic_fixture');assert.equal(r.config.position_max,2000);assert.equal(r.stages.holdout.status,'COMPLETED');
  assert.equal(first(r).quantity,65);assert.equal(first(r).entry_at,day+'T09:25:00+05:30');assert.equal(first(r).entry_price,20.15);
  assert.equal(first(r).exit_at,day+'T09:30:00+05:30');assert.equal(first(r).exit_price,23.95);
  assert.equal(first(r).fees,estimateCharges(20.15*65,23.95*65));assert.ok(first(r).all_in_cost<=2000);assert.ok(first(r).planned_net_risk<=700);
});

test('strict validation rejects missing provenance, nonchronological, crossed and off-grid bars',()=>{
  let d=clone();d.provenance='live';assert.throws(()=>validateDataset(d),/provenance/);
  d=clone();[d.spot[0],d.spot[1]]=[d.spot[1],d.spot[0]];assert.throws(()=>validateDataset(d),/chronological/);
  d=clone();d.contracts[0].bars[0].bid=100;assert.throws(()=>validateDataset(d),/crossed/);
  d=clone();d.spot[0].timestamp=day+'T09:21:00+05:30';assert.throws(()=>validateDataset(d),/5-minute/);
  d=clone();d.spot[0].timestamp=day+'T09:20:00Z';assert.throws(()=>validateDataset(d),/explicit IST/);
  d=clone();d.decisions[0].available_at=day+'T09:19:59+05:30';assert.throws(()=>validateDataset(d),/before its evidence/);
  d=clone();d.contracts[0].symbol='BANKNIFTY05JAN2725000CE';assert.throws(()=>validateDataset(d),/exact NIFTY/);
});

test('no recorded decisions blocks replay; no model, broker or network used by pure engine',()=>{
  const d=clone();d.decisions=[];assert.throws(()=>runLab(d),/No recorded decisions/);
  assert.throws(()=>validate(clone()),/test-only/);assert.throws(()=>run(clone()),/test-only/);
});

test('next-close fill is rejected when publication is even one millisecond after it',()=>{
  const d=clone();d.decisions.find(x=>x.variant_id==='baseline'&&x.timestamp===day+'T09:20:00+05:30').available_at=day+'T09:25:00.001+05:30';
  const r=training(runLab(d));assert.equal(r.trades.length,1);assert.ok(r.events.some(x=>x.reason==='Decision unavailable at next eligible quote'));
});

test('quote size and ask are mandatory at entry; no OHLC or LTP proxy',()=>{
  const d=clone();delete d.contracts[0].bars[1].ask_qty;
  const r=training(runLab(d));assert.equal(r.trades.length,1);assert.ok(r.events.some(e=>e.status==='UNRESOLVED'&&e.reason.includes('displayed')));
  const d2=clone();delete d2.contracts[0].bars[1].ask;
  assert.ok(training(runLab(d2)).events.some(e=>e.reason.includes('missing or invalid observed bid/ask')));
});

test('open position missing next exit observation remains unresolved, never fabricated',()=>{
  const d=clone();delete d.contracts[0].bars[2].bid_qty;const r=training(runLab(d));
  assert.equal(r.metrics.unresolved,1);assert.equal(r.metrics.trades,0);assert.equal(r.metrics.complete,false);assert.equal(r.metrics.net_pnl,0);
  assert.ok(r.events.some(e=>e.status==='UNRESOLVED'&&e.reason.includes('exit observation')));
});

test('all-in budget, stop geometry and spread gate use actual future executable quote',()=>{
  let d=clone();Object.assign(d.contracts[0].bars[1],{bid:31,ask:31.1});
  for(const x of d.decisions.filter(x=>x.timestamp===day+'T09:20:00+05:30')){x.stop_loss=26;x.target=35;}
  assert.ok(training(runLab(d)).events.some(e=>e.reason.includes('₹2,000')));
  d=clone();Object.assign(d.contracts[0].bars[1],{bid:20,ask:21});assert.ok(training(runLab(d)).events.some(e=>e.reason.includes('spread exceeds')));
  d=clone();d.decisions.find(x=>x.variant_id==='baseline'&&x.timestamp===day+'T09:20:00+05:30').stop_loss=20.14;
  assert.ok(training(runLab(d)).events.some(e=>e.reason.includes('stop/target')));
});

test('missing next interval never enters on later observed data or crosses date',()=>{
  const d=clone();const missing=day+'T09:25:00+05:30';d.spot=d.spot.filter(x=>x.timestamp!==missing);d.decisions=d.decisions.filter(x=>x.timestamp!==missing);
  const r=training(runLab(d));assert.ok(r.events.some(e=>e.reason.includes('Next exact 5-minute')));assert.equal(r.trades.length,1);
});

test('comparison-only result does not run holdout; final holdout selected-only decisions allowed',()=>{
  const d=clone();const before=runLab(d,{through:'comparison'});assert.equal(before.stages.holdout.status,'NOT_RUN');assert.equal(before.stages.holdout.metrics,null);
  const selected=before.selected_variant;assert.ok(selected);
  d.decisions=d.decisions.filter(x=>!x.timestamp.startsWith('2026-12-31')||x.variant_id===selected);
  const holdoutBar=d.contracts[0].bars.find(x=>x.timestamp==='2026-12-31T09:30:00+05:30');Object.assign(holdoutBar,{bid:13,ask:13.1,open:13,close:13,high:13.3,low:12.8});
  const after=runLab(d);assert.equal(after.selected_variant,selected);assert.ok(after.stages.holdout.metrics.net_pnl<0);assert.deepEqual(after.stages.comparison,before.stages.comparison);
});

test('incomplete recorded decisions prevent unfair selection',()=>{
  const d=clone();d.decisions=d.decisions.filter(x=>x.timestamp!==day+'T09:25:00+05:30');const r=runLab(d);
  assert.equal(r.selected_variant,null);assert.equal(r.stages.holdout.status,'BLOCKED_NO_COMPARABLE_CANDIDATE');assert.equal(training(r).metrics.missing_decisions,1);
});

test('resumable versioned checkpoint rejects changed dataset/config and tampered result',()=>{
  const d=clone();let checkpoint;assert.throws(()=>runLab(d,{onProgress:(p)=>{checkpoint=p.checkpoint;throw new Error('pause')}}),/pause/);
  assert.equal(checkpoint.completed,1);const resumed=runLab(d,{checkpoint});assert.deepEqual(resumed,runLab(d));
  const changed=clone();changed.source+=' changed';assert.throws(()=>runLab(changed,{checkpoint}),/does not match/);
  assert.throws(()=>runLab(d,{checkpoint,through:'comparison'}),/does not match/);
  const tampered=structuredClone(checkpoint);tampered.results['discovery:baseline'].metrics.net_pnl=999999;assert.throws(()=>runLab(d,{checkpoint:tampered}),/integrity mismatch/);
});


test('real period partitions use February, March, April and official NSE session calendar',()=>{
  const raw={provenance:'historical_exact_options',spot:['2026-02-01','2026-02-02','2026-03-02','2026-04-01'].map(d=>({timestamp:d+'T09:20:00+05:30'}))};
  assert.deepEqual(partitionDates(raw),{discovery:['2026-02-01','2026-02-02'],comparison:['2026-03-02'],holdout:['2026-04-01']});
  assert.deepEqual(partitionDates({...raw,spot:raw.spot.filter(b=>!b.timestamp.startsWith('2026-03'))}).comparison,[]);
  assert.throws(()=>partitionDates({...raw,spot:[...raw.spot,{timestamp:'2026-05-01T09:20:00+05:30'}]}),/agreed February/);
  assert.throws(()=>partitionDates({...raw,spot:[...raw.spot,{timestamp:'2026-03-03T09:20:00+05:30'}]}),/holiday/);
  assert.equal(expectedSessionDates().length,60);assert.equal(expectedSessionDates('discovery').length,21);assert.equal(expectedSessionDates('comparison').length,19);assert.equal(expectedSessionDates('holdout').length,20);
  assert.equal(isExpectedSessionDate('2026-02-01'),true);assert.equal(isExpectedSessionDate('2026-02-08'),false);assert.equal(isExpectedSessionDate('2026-02-07'),false);
  for(const holiday of LAB_PERIOD.holidays)assert.equal(isExpectedSessionDate(holiday),false);
});

test('bounded decision provenance is retained, whitelisted and participates in checkpoint fingerprint',()=>{
  const d=clone();const noMeta=runLab(d);assert.equal(noMeta.decision_provenance.source,'synthetic_fixture_test_only');
  d.decision_provenance={source:'isolated_gemini_historical_research',runner:'lab-runner-v1',prompt_fingerprint:'a'.repeat(64),models:{bull:'gemini-3.1-flash-lite',bear:'gemini-3.1-flash-lite',judge:'gemini-3.5-flash-lite',secret:'not retained'},latency_assumption_seconds:10,variants:[{id:'baseline',judge_advice:'',token:'not retained'},{id:'candidate_a',judge_advice:'Evaluate observed bounce risk'}],selection_frozen_before_holdout:true,api_key:'not retained'};
  const r=runLab(d);assert.equal(r.decision_provenance.runner,'lab-runner-v1');assert.equal(r.decision_provenance.authenticity,'unverified_import');assert.equal(r.decision_provenance.models.judge,'gemini-3.5-flash-lite');assert.equal(r.decision_provenance.api_key,undefined);assert.equal(r.decision_provenance.models.secret,undefined);assert.equal(r.decision_provenance.variants[0].token,undefined);assert.notEqual(r.dataset_fingerprint,noMeta.dataset_fingerprint);
  assert.throws(()=>runLab(d,{checkpoint:noMeta.checkpoint}),/does not match/);
  d.decision_provenance.variants[1].judge_advice='api_key: confidential_value';assert.throws(()=>runLab(d),/Invalid provenance variant advice/);
  d.decision_provenance.variants[1].judge_advice='ok';d.decision_provenance.prompt_fingerprint='bad';assert.throws(()=>runLab(d),/Invalid prompt fingerprint/);
});

// Internal fabricated records for coverage validation only; never exposed in production.
function internalQuarterFixture(){
  const d=clone();const mapping={'2026-12-28':'2026-02-01','2026-12-29':'2026-02-02','2026-12-30':'2026-03-02','2026-12-31':'2026-04-01'};
  const change=(obj)=>({...obj,timestamp:mapping[obj.timestamp.slice(0,10)]+obj.timestamp.slice(10)});
  d.provenance='historical_exact_options';d.source='TEST HARNESS ONLY fabricated observations, not real data';
  d.spot=d.spot.map(change);d.contracts[0].bars=d.contracts[0].bars.map(change);d.decisions=d.decisions.map(x=>({...change(x),available_at:mapping[x.available_at.slice(0,10)]+x.available_at.slice(10)}));
  const known=new Set(d.spot.map(x=>x.timestamp));
  for(const date of expectedSessionDates())for(let minute=9*60+20;minute<=15*60+30;minute+=5){
    const timestamp=`${date}T${String(Math.floor(minute/60)).padStart(2,'0')}:${String(minute%60).padStart(2,'0')}:00+05:30`;
    if(known.has(timestamp))continue;
    d.spot.push({timestamp,open:25020,high:25025,low:25015,close:25020});
    d.contracts[0].bars.push({timestamp,open:20,high:20.2,low:19.8,close:20,bid:20,ask:20.05,bid_qty:65,ask_qty:65});
    for(const variant_id of ['baseline','candidate_a'])d.decisions.push({timestamp,available_at:timestamp,variant_id,verdict:'NO_TRADE'});
  }
  const byTime=(a,b)=>a.timestamp.localeCompare(b.timestamp);d.spot.sort(byTime);d.contracts[0].bars.sort(byTime);d.decisions.sort(byTime);return d;
}

test('real import rejects option observations or decision availability outside February–April and non-session bars',()=>{
  let d=internalQuarterFixture();d.contracts[0].bars.push({...d.contracts[0].bars.at(-1),timestamp:'2026-05-01T09:20:00+05:30'});
  assert.throws(()=>validate(d),/observation outside agreed February/);
  d=internalQuarterFixture();d.decisions.at(-1).available_at='2026-05-01T09:20:00+05:30';assert.throws(()=>validate(d),/decision availability outside agreed February/);
  d=internalQuarterFixture();const r=validate(d);assert.equal(r.decision_provenance.source,'user_imported_recorded_decisions');assert.equal(r.spot[0].timestamp,'2026-02-01T09:20:00+05:30');
  d=internalQuarterFixture();d.contracts[0].bars.push({...d.contracts[0].bars.at(-1),timestamp:'2026-03-03T09:20:00+05:30'});d.contracts[0].bars.sort((a,b)=>a.timestamp.localeCompare(b.timestamp));assert.throws(()=>validate(d),/weekend or holiday/);
  d=internalQuarterFixture();d.spot.push({...d.spot[0],timestamp:'2026-02-08T09:20:00+05:30'});d.spot.sort((a,b)=>a.timestamp.localeCompare(b.timestamp));assert.throws(()=>validate(d),/weekend or holiday/);
});

test('real expected-session coverage is explicit, complete eligible, missing interior, edges or whole dates partial/ineligible',()=>{
  let d=internalQuarterFixture(),r=run(d);
  assert.equal(r.stages.discovery.coverage.expected_spot_closes,1575);assert.equal(r.stages.discovery.coverage.observed_spot_closes,1575);assert.equal(r.stages.discovery.coverage.coverage_complete,true);assert.equal(r.stages.holdout.status,'COMPLETED');
  const gap='2026-02-01T10:00:00+05:30';d.spot=d.spot.filter(b=>b.timestamp!==gap);d.decisions=d.decisions.filter(x=>x.timestamp!==gap);r=run(d);
  assert.equal(r.stages.discovery.coverage.missing_spot_closes,1);assert.equal(r.stages.discovery.coverage.missing_interior_spot_closes,1);assert.equal(r.stages.discovery.coverage.coverage_complete,false);assert.equal(r.stages.discovery.variants.baseline.metrics.complete,false);assert.equal(r.selected_variant,null);assert.equal(r.stages.holdout.status,'BLOCKED_NO_COMPARABLE_CANDIDATE');
  d=internalQuarterFixture();d.spot=d.spot.filter(b=>b.timestamp!=='2026-04-01T15:30:00+05:30');d.decisions=d.decisions.filter(x=>x.timestamp!=='2026-04-01T15:30:00+05:30');r=run(d);
  assert.ok(r.selected_variant);assert.equal(r.stages.holdout.coverage.missing_spot_closes,1);assert.equal(r.stages.holdout.coverage.missing_interior_spot_closes,0);assert.equal(r.stages.holdout.status,'INCOMPLETE');
  d=internalQuarterFixture();d.spot=d.spot.filter(b=>!b.timestamp.startsWith('2026-02-02'));d.decisions=d.decisions.filter(x=>!x.timestamp.startsWith('2026-02-02'));r=run(d);
  assert.equal(r.stages.discovery.coverage.expected_sessions,21);assert.equal(r.stages.discovery.coverage.observed_sessions,20);assert.equal(r.stages.discovery.coverage.missing_sessions,1);assert.deepEqual(r.stages.discovery.coverage.missing_session_dates,['2026-02-02']);assert.equal(r.stages.discovery.coverage.missing_spot_closes,75);assert.equal(r.selected_variant,null);
  d=internalQuarterFixture();d.spot=d.spot.filter(b=>!b.timestamp.startsWith('2026-03'));d.decisions=d.decisions.filter(x=>!x.timestamp.startsWith('2026-03'));const normalized=validate(d),parts=partitionDates(normalized);assert.deepEqual(parts.comparison,[]);const empty=stageCoverage(normalized,parts.comparison,'comparison');assert.equal(empty.expected_sessions,19);assert.equal(empty.missing_sessions,19);assert.equal(empty.missing_spot_closes,1425);r=run(d);assert.equal(r.selected_variant,null);
});

test('checkpoint with forged checksum still rejected by deterministic replay comparison',()=>{
  function stable(v){if(v===null||typeof v!=='object')return JSON.stringify(v);if(Array.isArray(v))return '['+v.map(stable).join(',')+']';return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+stable(v[k])).join(',')+'}';}
  function integrity(v){let a=2166136261,b=0x9e3779b9,s=stable(v);for(let i=0;i<s.length;i++){const n=s.charCodeAt(i);a=Math.imul(a^n,16777619);b=Math.imul(b^n,2246822519);}return (a>>>0).toString(16).padStart(8,'0')+(b>>>0).toString(16).padStart(8,'0');}
  const d=clone(),r=runLab(d),cp=structuredClone(r.checkpoint);cp.results['discovery:baseline'].metrics.net_pnl=999999;cp.integrity=integrity(cp.results);
  assert.throws(()=>runLab(d,{checkpoint:cp}),/does not match deterministic dataset replay/);
  const cp2=structuredClone(r.checkpoint);cp2.results.holdout.metrics.net_pnl=999999;cp2.integrity=integrity(cp2.results);
  assert.throws(()=>runLab(d,{checkpoint:cp2}),/holdout result does not match deterministic dataset replay/);
});


test('genuine OHLC/OI-only import yields signal counts, no fake fills, no selection or holdout performance',()=>{
  const d=internalQuarterFixture();for(const b of d.contracts[0].bars){delete b.bid;delete b.ask;delete b.bid_qty;delete b.ask_qty;b.oi=100;}
  for(const x of d.decisions){x.research_direction=x.verdict;x.verdict='NO_TRADE';delete x.contract;delete x.stop_loss;delete x.target;}
  const normalized=validate(d);assert.equal(normalized.contracts[0].bars[0].oi,100);assert.equal(normalized.decisions[0].research_direction,'BUY CE');
  const r=run(d),metrics=r.stages.discovery.variants.baseline.metrics;assert.equal(r.evaluation_mode,'SIGNAL_ONLY');assert.equal(r.stages.discovery.evaluation_mode,'SIGNAL_ONLY');
  assert.equal(metrics.research_buy_ce,2);assert.equal(metrics.executable_buy_ce,0);assert.equal(metrics.research_unknown,0);assert.equal(metrics.trades,null);assert.equal(metrics.net_pnl,null);assert.equal(metrics.fees,null);assert.equal(metrics.ending_capital,null);assert.equal(metrics.complete,false);
  assert.deepEqual(r.stages.discovery.variants.baseline.trades,[]);assert.equal(r.selected_variant,null);assert.equal(r.stages.holdout.metrics,null);assert.equal(r.stages.holdout.status,'BLOCKED_NO_COMPARABLE_CANDIDATE');
});

test('partial quote evidence yields observed-subset and missing proposed entry is unresolved, not a reject or winner',()=>{
  const d=internalQuarterFixture();delete d.contracts[0].bars[1].ask_qty;const r=run(d),m=r.stages.discovery.variants.baseline.metrics;
  assert.equal(m.evaluation_mode,'OBSERVED_SUBSET');assert.equal(r.stages.discovery.evaluation_mode,'OBSERVED_SUBSET');assert.equal(m.missing_quote_size_count,1);assert.equal(m.missing_required_quote_events,1);assert.equal(m.unresolved,1);assert.equal(m.rejected,0);assert.equal(m.trades,1);assert.equal(m.complete,false);assert.equal(r.selected_variant,null);
});

test('known insufficient quantity remains an objective rejection, not missing observation',()=>{
  const d=internalQuarterFixture();d.contracts[0].bars[1].ask_qty=1;const m=run(d).stages.discovery.variants.baseline.metrics;
  assert.equal(m.evaluation_mode,'QUOTE_BASED');assert.equal(m.unresolved,0);assert.equal(m.rejected,1);assert.equal(m.missing_required_quote_events,0);assert.equal(m.trades,1);
});
