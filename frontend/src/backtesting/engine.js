import {parseMinuteBars, simulateCandleVariant, candleEvidence} from './candleEstimate.js';
/**
 * Isolated historical research engine. No live app, database, network or provider imports.
 * All timestamps are 5-minute candle CLOSE times in explicit IST (+05:30).
 * Quotes are observed at that timestamp, not inferred from OHLC. One long option lot only.
 */
export const ENGINE_VERSION = '1.2.0';
// NSE F&O normal calendar for the agreed period, including the Union Budget
// Sunday session on 1 February 2026 (NSE/FAOP/72352).
export const LAB_PERIOD = Object.freeze({start:'2026-02-01',end:'2026-04-30',label:'February–April 2026',stage_months:Object.freeze({discovery:'2026-02',comparison:'2026-03',holdout:'2026-04'}),special_sessions:Object.freeze(['2026-02-01']),holidays:Object.freeze(['2026-03-03','2026-03-26','2026-03-31','2026-04-03','2026-04-14']),calendar_version:'nse-fo-feb-apr-2026-FAOP72352'});
export const LAB_CONFIG = Object.freeze({ initial_capital:5000, position_max:2000, preferred_position:1000, daily_risk_max:700, spread_max_pct:2, interval_minutes:5, entry_cutoff:'15:15', tick_size:0.05, adverse_ticks:1, fee_version:'papertrade-nifty-2026-04',calendar_version:LAB_PERIOD.calendar_version });
const IST = 19800000, STEP=300000;
const inTargetPeriod=(timestamp)=>dateOf(timestamp)>=LAB_PERIOD.start&&dateOf(timestamp)<=LAB_PERIOD.end;
export function isExpectedSessionDate(date){
  if(typeof date!=='string'||date<LAB_PERIOD.start||date>LAB_PERIOD.end||LAB_PERIOD.holidays.includes(date))return false;
  if(LAB_PERIOD.special_sessions.includes(date))return true;
  const parsed=new Date(date+'T00:00:00Z');if(!Number.isFinite(parsed.getTime())||parsed.toISOString().slice(0,10)!==date)return false;
  const dow=parsed.getUTCDay();return dow!==0&&dow!==6;
}
export function expectedSessionDates(stage){
  if(stage!=null&&!Object.hasOwn(LAB_PERIOD.stage_months,stage))throw new Error('Invalid calendar stage');
  const dates=[];for(let t=Date.parse(LAB_PERIOD.start);t<=Date.parse(LAB_PERIOD.end);t+=86400000){const date=new Date(t).toISOString().slice(0,10);if(isExpectedSessionDate(date)&&(!stage||date.startsWith(LAB_PERIOD.stage_months[stage])))dates.push(date);}
  return dates;
}
const LIMITS={spot:10000,contracts:2500,optionBars:120000,decisions:50000,variants:8};
const LIMITATIONS=[
  'Historical results are hypothetical. No live brokerage execution, live wallet access, or auto-promotion.',
  'Every fill uses imported exact-contract bid/ask and displayed quantity at a 5-minute close. Candle-only data yields SIGNAL_ONLY with no fill performance. Partial quote evidence yields observed-subset results and cannot select a candidate. One adverse tick and estimated charges do not guarantee actual fills.',
  'Stops/targets are evaluated at observed 5-minute bid snapshots, not intrabar OHLC; this may miss intrabar movements and late fills can exceed planned loss. Missing position exit evidence stops that variant rather than inventing a liquidation.',
  'The lab uses a conservative cash-constrained research wallet and gross-loss daily ₹700 risk budget; live continuous-paper deficit behavior and broker execution are not enabled here.',
  'The fee schedule mirrors the current NIFTY paper model (2026-04 rates) as a fixed estimate; historical statutory costs may differ.',
  'Only recorded point-in-time decisions are replayed. Importers must attest that model/decision evidence was generated without future data; file provenance and timestamps cannot prove authenticity.',
  'Real partitions: February 2026 discovery, March comparison, April untouched holdout. Eligibility requires every expected session and all 75 five-minute closes (09:20–15:30 IST), including the official Sunday 1 February Budget session and excluding the listed NSE F&O holidays. Missing dates/slots remain incomplete; no synthetic recovery. Each stage has an independent ₹5,000 research wallet.'
];
const num=(v)=>typeof v==='number'&&Number.isFinite(v);
const pos=(v)=>num(v)&&v>0;
const int=(v)=>Number.isInteger(v)&&v>0;
const round=(v)=>Math.round((v+Number.EPSILON)*100)/100;
function assert(ok,msg){if(!ok) throw new Error(msg);}
function dateOf(t){return t.slice(0,10);}
function timeOf(t){return t.slice(11,16);}
function parseTime(t,label){
  assert(typeof t==='string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?\+05:30$/.test(t), `${label}: timestamp must use explicit IST +05:30`);
  const n=Date.parse(t); assert(Number.isFinite(n),`${label}: invalid timestamp`);
  assert(new Date(n+IST).toISOString().slice(0,19)===t.slice(0,19),`${label}: invalid calendar timestamp`);
  return n;
}
function canonicalTime(n){const iso=new Date(n+IST).toISOString();return iso.slice(0,n%1000?23:19)+'+05:30';}
function parseDate(d,label){assert(typeof d==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(d),`${label}: invalid expiry/date`);parseTime(d+'T00:00:00+05:30',label); return d;}
function parseBars(rows,label,{quote=false,expiry,targetPeriod=false}={}){
  assert(Array.isArray(rows)&&rows.length>0,`${label}: nonempty bars required`);
  let last=-Infinity; return rows.map((r,i)=>{
    const name=`${label}[${i}]`;
    assert(r&&typeof r==='object',`${name}: row must be an object`);
    const ts=parseTime(r.timestamp,name); const timestamp=canonicalTime(ts);
    assert(ts>last,`${name}: rows must be strictly chronological without duplicates`);last=ts;
    assert(ts%STEP===0&&timeOf(timestamp)>='09:20'&&timeOf(timestamp)<='15:30',`${name}: expected completed 5-minute close from 09:20 to 15:30 IST`);
    const dow=new Date(ts+IST).getUTCDay();
    assert(!targetPeriod||inTargetPeriod(timestamp),`${name}: observation outside agreed February–April 2026 period`);
    if(targetPeriod)assert(isExpectedSessionDate(dateOf(timestamp)),`${name}: not an NSE F&O trading session (weekend or holiday)`);
    else assert(dow!==0&&dow!==6,`${name}: weekend bars invalid for test-only regular NIFTY replay`);
    assert(!expiry||dateOf(timestamp)<=expiry,`${name}: option bar after exact contract expiry`);
    const {open,high,low,close}=r;
    assert([open,high,low,close].every(pos)&&high>=Math.max(open,close)&&low<=Math.min(open,close)&&high>=low,`${name}: invalid OHLC`);
    const out={timestamp,open,high,low,close};
    if(r.volume!=null){assert(num(r.volume)&&r.volume>=0,`${name}: invalid volume`);out.volume=r.volume;}
    if(quote){
      const oi=r.oi??r.open_interest;
      if(oi!=null){assert(num(oi)&&oi>=0,`${name}: invalid OI`);assert(r.oi==null||r.open_interest==null||r.oi===r.open_interest,`${name}: conflicting OI fields`);out.oi=oi;}
      for(const key of ['bid','ask','bid_qty','ask_qty']) if(r[key]!=null){
        assert(key.endsWith('_qty')?Number.isInteger(r[key])&&r[key]>=0:pos(r[key]),`${name}: invalid ${key}`); out[key]=r[key];
      }
      assert(!(pos(out.bid)&&pos(out.ask)&&out.bid>out.ask),`${name}: crossed bid/ask`);
    }
    return out;
  });
}
function safeDecisionProvenance(raw, fixture=false, candle=false){
  if(raw==null)return {source:fixture?'synthetic_fixture_test_only':'user_imported_recorded_decisions',authenticity:'unverified_import'};
  assert(raw&&typeof raw==='object'&&!Array.isArray(raw),'decision_provenance must be an object');
  const source=raw.source??'user_imported_recorded_decisions';
  assert(['user_imported_recorded_decisions','isolated_gemini_historical_research'].includes(source),'Invalid decision_provenance source');
  const clean={source,authenticity:'unverified_import'};
  const secretLike=/(?:AIza[0-9A-Za-z_-]{20,}|(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{10,}|(?:api[_ -]?key|access[_ -]?token|secret|password)\s*[:=]\s*\S+)/i;
  const publicLabel=(v,max,pattern,label)=>{assert(typeof v==='string'&&v.length>0&&v.length<=max&&pattern.test(v)&&!secretLike.test(v),`Invalid ${label}`);return v;};
  if(raw.runner!=null)clean.runner=publicLabel(raw.runner,80,/^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/,'decision provenance runner');
  if(raw.prompt_fingerprint!=null){assert(typeof raw.prompt_fingerprint==='string'&&/^[0-9a-f]{64}$/i.test(raw.prompt_fingerprint),'Invalid prompt fingerprint');clean.prompt_fingerprint=raw.prompt_fingerprint.toLowerCase();}
  if(raw.models!=null){
    assert(raw.models&&typeof raw.models==='object'&&!Array.isArray(raw.models),'Invalid provenance model map');clean.models={};
    for(const role of ['bull','bear','judge'])if(raw.models[role]!=null)clean.models[role]=publicLabel(raw.models[role],120,/^gemini-[a-z0-9][a-z0-9.-]*$/i,`provenance ${role} model`);
  }
  if(raw.latency_assumption_seconds!=null){assert(Number.isInteger(raw.latency_assumption_seconds)&&raw.latency_assumption_seconds>=1&&raw.latency_assumption_seconds<=299,'Invalid provenance decision latency assumption');clean.latency_assumption_seconds=raw.latency_assumption_seconds;}
  if(raw.variants!=null){
    assert(Array.isArray(raw.variants)&&raw.variants.length<=LIMITS.variants,'Invalid provenance variants');const seen=new Set();
    clean.variants=raw.variants.map(v=>{
      assert(v&&typeof v==='object','Invalid provenance variant');
      const id=publicLabel(v.id,80,/^[A-Za-z0-9][A-Za-z0-9_.-]*$/,'provenance variant id');assert(!seen.has(id),'Duplicate provenance variant id');seen.add(id);
      assert(typeof v.judge_advice==='string'&&v.judge_advice.length<=800&&!secretLike.test(v.judge_advice),'Invalid provenance variant advice (max 800 characters; no credentials)');
      return {id,judge_advice:v.judge_advice};
    });
  }
  if(raw.selection_frozen_before_holdout!=null){assert(typeof raw.selection_frozen_before_holdout==='boolean','Invalid frozen selection marker');clean.selection_frozen_before_holdout=raw.selection_frozen_before_holdout;}
  if(source==='isolated_gemini_historical_research')assert(clean.runner&&clean.prompt_fingerprint&&Object.keys(clean.models||{}).length===3&&clean.latency_assumption_seconds&&clean.variants?.length>=(candle?1:2)&&typeof clean.selection_frozen_before_holdout==='boolean','Incomplete isolated Gemini decision provenance');
  return clean;
}
/** Validate and normalize explicitly supplied data; throws useful errors, never fetches data. */
export function validateDataset(raw,{allowFixture=false}={}){
  assert(raw&&typeof raw==='object'&&!Array.isArray(raw),'Dataset must be a JSON object');
  assert(raw.schema_version===1,'Unsupported dataset schema_version; expected 1');
  assert(raw.provenance==='historical_exact_options'||(allowFixture&&raw.provenance==='synthetic_fixture'),'Explicit real historical_exact_options provenance required; synthetic fixtures are test-only');
  assert(typeof raw.source==='string'&&raw.source.trim().length>0&&raw.source.length<=500,'Required source (nonempty, max 500 chars)');
  assert(Array.isArray(raw.spot)&&raw.spot.length<=LIMITS.spot,'NIFTY spot input exceeds 10,000 bars or is missing');
  const real=raw.provenance==='historical_exact_options';
  const candle=raw.evaluation_mode==='CANDLE_ESTIMATE';
  assert(raw.evaluation_mode==null||candle||raw.evaluation_mode==='QUOTE_BASED','Invalid evaluation_mode');
  if(candle)assert(raw.minute_volume_unit==='contracts_quantity','Candle estimate requires declared minute_volume_unit contracts_quantity');
  const spot=parseBars(raw.spot,'spot',{targetPeriod:real});
  partitionDates({provenance:raw.provenance,spot});
  assert(Array.isArray(raw.contracts)&&raw.contracts.length>0&&raw.contracts.length<=LIMITS.contracts,'Exact option contracts required (max 2,500)');
  const bySymbol=new Map(); let optionBarCount=0, minuteCount=0;
  const contracts=raw.contracts.map((c,i)=>{
    const label=`contracts[${i}]`; assert(c&&typeof c==='object',`${label}: invalid contract`);
    const {symbol,strike,option_type,lot_size}=c; const expiry=parseDate(c.expiry,label);
    assert(typeof symbol==='string'&&/^NIFTY[0-9][0-9A-Z_.-]*(?:CE|PE)$/.test(symbol)&&symbol.length<=80,`${label}: exact NIFTY option symbol required`);
    assert(['CE','PE'].includes(option_type)&&symbol.endsWith(option_type)&&pos(strike)&&int(lot_size)&&lot_size<=5000,`${label}: strike, option type and actual lot size required`);
    assert(!bySymbol.has(symbol),`${label}: duplicate contract symbol`);
    assert(Array.isArray(c.bars),`${label}: missing bars`); optionBarCount+=c.bars.length; assert(optionBarCount<=LIMITS.optionBars,'Option input exceeds 120,000 bars');
    const bars=parseBars(c.bars,label+'.bars',{quote:true,expiry,targetPeriod:real}); const out={symbol,expiry,strike,option_type,lot_size,bars}; if(candle){
      assert(lot_size===65, label+': candle estimate requires actual historical NIFTY lot of 65');
      const minute_bars=c.minute_bars??[];assert(Array.isArray(minute_bars),label+': invalid minute_bars');minuteCount+=minute_bars.length;
      assert(minuteCount<=1500000,'Minute input exceeds 1,500,000 rows');
      out.minute_bars=parseMinuteBars(minute_bars,label,expiry,real,isExpectedSessionDate,parseTime,canonicalTime);
    }
    bySymbol.set(symbol,out);return out;
  });
  const spotTimes=new Set(spot.map(b=>b.timestamp)); let lastDecision=-Infinity; const unique=new Set(); const variants=new Set();
  const rawDecisions=raw.decisions??[]; assert(Array.isArray(rawDecisions)&&rawDecisions.length<=LIMITS.decisions,'Decision input exceeds 50,000 rows or is invalid');
  const decisions=rawDecisions.map((d,i)=>{
    const label=`decisions[${i}]`;assert(d&&typeof d==='object',`${label}: invalid decision`);
    const decisionTime=parseTime(d.timestamp,label), available=parseTime(d.available_at,label+'.available_at');const timestamp=canonicalTime(decisionTime);
    assert(!real||inTargetPeriod(canonicalTime(available)),`${label}: decision availability outside agreed February–April 2026 period`);
    assert(decisionTime>=lastDecision,`${label}: decisions must be chronological`);lastDecision=decisionTime;
    assert(spotTimes.has(timestamp),`${label}: decision must refer to an imported completed spot candle`);
    assert(available>=decisionTime,`${label}: decision cannot be available before its evidence`);
    assert(typeof d.variant_id==='string'&&/^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/.test(d.variant_id)&&!['constructor','__proto__','prototype'].includes(d.variant_id),`${label}: invalid variant_id`);
    variants.add(d.variant_id);assert(variants.size<=LIMITS.variants,'Too many variants (max 8)');
    const id=`${d.variant_id}|${timestamp}`;assert(!unique.has(id),`${label}: duplicate variant decision at timestamp`);unique.add(id);
    assert(['BUY CE','BUY PE','NO_TRADE'].includes(d.verdict),`${label}: invalid verdict`);
    const out={timestamp,variant_id:d.variant_id,verdict:d.verdict,available_at:canonicalTime(available)};
    if(candle){assert(d.actual_verdict==null||d.actual_verdict==='NO_TRADE',label+': actual executable verdict must be NO_TRADE for candle estimate');out.actual_verdict='NO_TRADE';}
    if(d.research_direction!=null){assert(['BUY CE','BUY PE','NO_TRADE'].includes(d.research_direction),`${label}: invalid research_direction`);out.research_direction=d.research_direction;}
    if(d.verdict!=='NO_TRADE'){
      const c=bySymbol.get(d.contract);assert(c&&c.option_type===d.verdict.slice(-2),`${label}: exact matching option contract required`);
      assert(c.expiry>=dateOf(timestamp),`${label}: expired option contract`);
      assert(pos(d.stop_loss)&&pos(d.target)&&d.stop_loss<d.target,`${label}: invalid stop or target`);
      out.contract=d.contract;out.stop_loss=d.stop_loss;out.target=d.target;
    }
    if(d.confidence!=null){assert(num(d.confidence),`${label}: invalid confidence`);out.confidence=d.confidence;}
    if(d.reasoning!=null){assert(typeof d.reasoning==='string'&&d.reasoning.length<=2000,`${label}: max 2,000 reasoning characters`);out.reasoning=d.reasoning;}
    return out;
  });
  if(candle&&decisions.length){
    const parts=partitionDates({provenance:raw.provenance,spot});
    const discovery=new Set(parts.discovery),holdout=new Set(parts.holdout);
    const declared=raw.decision_provenance?.variants?.map(v=>v.id)??[];
    assert(declared.includes('baseline'),'Candle estimates require predeclared baseline variant');
    if(declared.length===1)assert(decisions.every(d=>discovery.has(dateOf(d.timestamp))),'Baseline-only discovery cannot contain March or April decisions');
    assert(decisions.every(d=>declared.includes(d.variant_id)),'Undeclared candle estimate variant');
    assert(decisions.every(d=>!discovery.has(dateOf(d.timestamp))||d.variant_id==='baseline'),'February accepts baseline decisions only');
    assert(new Set(decisions.filter(d=>holdout.has(dateOf(d.timestamp))).map(d=>d.variant_id)).size<=1,'April accepts one frozen variant only');
  }
  return {schema_version:1,...(candle?{evaluation_mode:'CANDLE_ESTIMATE',minute_volume_unit:'contracts_quantity'}:{}),provenance:raw.provenance,source:raw.source.trim(),decision_provenance:safeDecisionProvenance(raw.decision_provenance,raw.provenance==='synthetic_fixture',candle),spot,contracts,decisions};
}
/** Partition by complete date, independent of any verdict or price outcome. */
export function partitionDates(raw){
  const dates=[...new Set(raw.spot.map(b=>dateOf(b.timestamp)))].sort();
  if(raw.provenance==='historical_exact_options'){
    assert(dates.length>0,'At least one imported trading date required');
    assert(dates.every(d=>d>=LAB_PERIOD.start&&d<=LAB_PERIOD.end),'Real lab spot dates must fall in the agreed February–April 2026 period');
    assert(dates.every(isExpectedSessionDate),'Real lab spot dates must be NSE F&O trading sessions (weekend or holiday invalid)');
    return Object.fromEntries(Object.entries(LAB_PERIOD.stage_months).map(([stage,month])=>[stage,dates.filter(d=>d.startsWith(month))]));
  }
  assert(dates.length>=3,'At least three trading dates required');
  const n=dates.length, d=Math.max(1,Math.floor(n*.5)), c=Math.max(1,Math.min(n-d-1,Math.floor(n*.25)));
  return {discovery:dates.slice(0,d),comparison:dates.slice(d,d+c),holdout:dates.slice(d+c)};
}
// Stable content fingerprint for resume identity, not an authenticity attestation.
function stringify(v){if(v===null||typeof v!=='object')return JSON.stringify(v);if(Array.isArray(v))return '['+v.map(stringify).join(',')+']';return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+stringify(v[k])).join(',')+'}';}
function fingerprint(v){
  // Stream the exact canonical serialization into the existing hash rather
  // than building a second 60–100 MiB string for a large minute dataset.
  let a=2166136261,b=0x9e3779b9;
  const add=s=>{for(let i=0;i<s.length;i++){const n=s.charCodeAt(i);a=Math.imul(a^n,16777619);b=Math.imul(b^n,2246822519);}};
  function walk(x){
    if(x===null||typeof x!=='object'){add(JSON.stringify(x));return;}
    if(Array.isArray(x)){add('[');for(let i=0;i<x.length;i++){if(i)add(',');walk(x[i]);}add(']');return;}
    add('{');const keys=Object.keys(x).sort();for(let i=0;i<keys.length;i++){if(i)add(',');const k=keys[i];add(JSON.stringify(k));add(':');walk(x[k]);}add('}');
  }
  walk(v);return (a>>>0).toString(16).padStart(8,'0')+(b>>>0).toString(16).padStart(8,'0');
}
export function estimateCharges(buy,sell){
  const brokerage=40,stt=round(sell*0.0015),exchange=round((buy+sell)*0.0003553),sebi=round((buy+sell)*0.000001),stamp=round(buy*0.00003),gst=round((brokerage+exchange+sebi)*0.18);
  return round(brokerage+stt+exchange+sebi+stamp+gst);
}
function hasQuoteSize(b){return !!(b&&pos(b.bid)&&pos(b.ask)&&b.bid<=b.ask&&Number.isInteger(b.bid_qty)&&b.bid_qty>=0&&Number.isInteger(b.ask_qty)&&b.ask_qty>=0);}
function quoteEligibility(b,qty,side){
  if(!b||!pos(b.bid)||!pos(b.ask)||b.bid>b.ask)return {status:'UNRESOLVED',reason:'missing or invalid observed bid/ask'};
  const size=side==='BUY'?b.ask_qty:b.bid_qty;
  if(!Number.isInteger(size)||size<0)return {status:'UNRESOLVED',reason:'missing displayed side quantity'};
  const spread=100*(b.ask-b.bid)/((b.ask+b.bid)/2);
  if(spread>LAB_CONFIG.spread_max_pct+1e-9)return {status:'REJECTED',reason:'observed spread exceeds 2%'};
  if(size<qty)return {status:'REJECTED',reason:'insufficient displayed side quantity'};
  return null;
}
function executionPrice(b,side){const tick=LAB_CONFIG.tick_size,price=side==='BUY'?b.ask:b.bid;return round(side==='BUY'?Math.ceil((price+tick*LAB_CONFIG.adverse_ticks-1e-8)/tick)*tick:Math.floor((price-tick*LAB_CONFIG.adverse_ticks+1e-8)/tick)*tick);}
/** Real coverage uses the complete agreed NSE calendar, including wholly missing dates. */
export function stageCoverage(dataset,dates,stage){
  let expectedDates=dates;
  if(dataset.provenance==='historical_exact_options'){
    const key=stage??Object.keys(LAB_PERIOD.stage_months).find(k=>dates[0]?.startsWith(LAB_PERIOD.stage_months[k]));
    assert(key!=null,'Specify a stage for coverage of an empty real month');
    expectedDates=expectedSessionDates(key);
  }
  const actual=new Set(dataset.spot.map(b=>b.timestamp));let missing=0,interiorMissing=0;const samples=[];
  const observedDates=expectedDates.filter(date=>dataset.spot.some(b=>dateOf(b.timestamp)===date));
  const missingDates=expectedDates.filter(date=>!observedDates.includes(date));
  for(const date of expectedDates){
    const observed=dataset.spot.filter(b=>dateOf(b.timestamp)===date);
    const first=observed[0]?.timestamp,last=observed.at(-1)?.timestamp;
    for(let minute=9*60+20;minute<=15*60+30;minute+=5){
      const t=`${date}T${String(Math.floor(minute/60)).padStart(2,'0')}:${String(minute%60).padStart(2,'0')}:00+05:30`;
      if(!actual.has(t)){missing++;if(first&&last&&t>first&&t<last)interiorMissing++;if(samples.length<100)samples.push(t);}
    }
  }
  const expected=75*expectedDates.length,observed=expected-missing;
  return {expected_sessions:expectedDates.length,observed_sessions:observedDates.length,missing_sessions:missingDates.length,expected_session_dates:expectedDates,observed_session_dates:observedDates,missing_session_dates:missingDates,expected_spot_closes:expected,observed_spot_closes:observed,missing_spot_closes:missing,missing_interior_spot_closes:interiorMissing,spot_coverage_pct:expected?observed/expected:0,coverage_complete:missing===0,missing_spot_close_samples:samples};
}
/** Quote coverage counts actual supplied option observation rows, not a fabricated chain grid. */
export function stageQuoteEvidence(dataset,dates){
  if(dataset.evaluation_mode==='CANDLE_ESTIMATE')return candleEvidence(dataset,dates);
  const dateSet=new Set(dates);let option_observations=0,observed_quote_size_count=0;
  for(const contract of dataset.contracts)for(const bar of contract.bars)if(dateSet.has(dateOf(bar.timestamp))){option_observations++;if(hasQuoteSize(bar))observed_quote_size_count++;}
  const missing_quote_size_count=option_observations-observed_quote_size_count;
  return {option_observations,observed_quote_size_count,missing_quote_size_count,evaluation_mode:observed_quote_size_count===0?'SIGNAL_ONLY':missing_quote_size_count>0?'OBSERVED_SUBSET':'QUOTE_BASED'};
}
function summarizeSignals(spot,decisions){
  const counts={research_buy_ce:0,research_buy_pe:0,research_no_trade:0,research_unknown:0,executable_buy_ce:0,executable_buy_pe:0,executable_no_trade:0,decision_count:0,missing_decisions:0,opportunities:0};
  for(const b of spot){if(timeOf(b.timestamp)>='15:10')continue;counts.opportunities++;const d=decisions.get(b.timestamp);if(!d){counts.missing_decisions++;continue;}counts.decision_count++;
    const intent=d.research_direction;
    counts[intent==='BUY CE'?'research_buy_ce':intent==='BUY PE'?'research_buy_pe':intent==='NO_TRADE'?'research_no_trade':'research_unknown']++;
    counts[d.verdict==='BUY CE'?'executable_buy_ce':d.verdict==='BUY PE'?'executable_buy_pe':'executable_no_trade']++;
  }
  return {...counts,no_trade:counts.executable_no_trade};
}
function simulateVariant(dataset,dates,variant,stage){
  const coverage=stageCoverage(dataset,dates,stage),quoteEvidence=stageQuoteEvidence(dataset,dates);
  if(dataset.evaluation_mode==='CANDLE_ESTIMATE')return simulateCandleVariant(dataset,dates,variant,coverage,quoteEvidence,LAB_CONFIG,estimateCharges,summarizeSignals);
  const dateSet=new Set(dates), decisions=new Map(dataset.decisions.filter(d=>d.variant_id===variant&&dateSet.has(dateOf(d.timestamp))).map(d=>[d.timestamp,d]));
  const contracts=new Map(dataset.contracts.map(c=>[c.symbol,{...c,barMap:new Map(c.bars.map(b=>[b.timestamp,b]))}]));
  const spot=dataset.spot.filter(b=>dateSet.has(dateOf(b.timestamp))),signals=summarizeSignals(spot,decisions);
  if(quoteEvidence.evaluation_mode==='SIGNAL_ONLY'){
    const events=spot.filter(b=>timeOf(b.timestamp)<'15:10'&&decisions.has(b.timestamp)).slice(0,500).map(b=>{const d=decisions.get(b.timestamp);return {timestamp:b.timestamp,status:'SIGNAL_ONLY',reason:d.research_direction??'Research direction not supplied',verdict:d.verdict,contract:d.contract??null};});
    return {metrics:{initial_capital:null,ending_capital:null,trades:null,net_pnl:null,fees:null,win_rate:null,profit_factor:null,expectancy:null,max_drawdown:null,unresolved:null,rejected:null,...signals,...coverage,...quoteEvidence,complete:false},trades:[],events,events_truncated:signals.decision_count>500};
  }
  let equity=LAB_CONFIG.initial_capital, peak=equity,drawdown=0,fees=0,unresolved=0,rejected=0,missingQuoteEvidence=0,events=[],trades=[];
  let position=null,pending=null,blocked=false,dailyLoss=0,day=null,previous=null;
  const event=(timestamp,status,reason,extra={})=>{if(events.length<500)events.push({timestamp,status,reason,...extra});};
  const fail=(timestamp,reason,extra={})=>{unresolved++;event(timestamp,'UNRESOLVED',reason,extra);blocked=true;};
  for(const bar of spot){
    const t=bar.timestamp,tms=Date.parse(t),newDay=dateOf(t);
    if(newDay!==day){if(position){fail(t,'Prior session ended without an observed exit quote',{contract:position.contract.symbol});break;} if(pending){unresolved++;event(pending.timestamp,'UNRESOLVED','No next eligible close before session ended',{contract:pending.contract});} day=newDay;dailyLoss=0;pending=null;previous=null;}
    if(position){
      if(previous&&tms-Date.parse(previous)!==STEP){fail(t,'Gap in spot observations while position was open',{contract:position.contract.symbol});break;}
      const q=position.contract.barMap.get(t);const qerr=quoteEligibility(q,position.quantity,'SELL');
      if(qerr){if(qerr.status==='UNRESOLVED')missingQuoteEvidence++;fail(t,'Unresolved exit observation: '+qerr.reason,{contract:position.contract.symbol});break;}
      const bid=q.bid,reason=bid<=position.stop?'STOP':bid>=position.target?'TARGET':timeOf(t)>=LAB_CONFIG.entry_cutoff?'TIME':null;
      if(reason){
        const price=executionPrice(q,'SELL');if(!pos(price)){fail(t,'Observed bid cannot support a positive adverse-tick exit',{contract:position.contract.symbol});break;}
        const charge=estimateCharges(position.entry_price*position.quantity,price*position.quantity),net=round((price-position.entry_price)*position.quantity-charge);
        equity=round(equity+net);peak=Math.max(peak,equity);drawdown=Math.max(drawdown,peak-equity);fees+=charge;dailyLoss+=Math.max(0,-net);
        trades.push({variant_id:variant,contract:position.contract.symbol,expiry:position.contract.expiry,quantity:position.quantity,decision_at:position.decision_at,entry_at:position.entry_at,entry_price:position.entry_price,exit_at:t,exit_price:price,exit_reason:reason,net_pnl:net,fees:charge,all_in_cost:position.all_in_cost,planned_net_risk:position.planned_net_risk,entry_quote:position.entry_quote,exit_quote:{timestamp:t,bid:q.bid,ask:q.ask,bid_qty:q.bid_qty}});
        event(t,'EXIT',reason,{contract:position.contract.symbol});position=null;
      }
    }
    if(pending){
      const d=pending;pending=null;
      if(position){rejected++;event(t,'REJECTED','One position already open',{contract:d.contract});}
      else if(tms-Date.parse(d.timestamp)!==STEP){unresolved++;event(d.timestamp,'UNRESOLVED','Next exact 5-minute spot close unavailable',{contract:d.contract});}
      else if(Date.parse(d.available_at)>tms){rejected++;event(t,'REJECTED','Decision unavailable at next eligible quote',{contract:d.contract});}
      else if(timeOf(t)>=LAB_CONFIG.entry_cutoff){rejected++;event(t,'REJECTED','Entry cutoff reached',{contract:d.contract});}
      else {
        const c=contracts.get(d.contract),q=c?.barMap.get(t),qty=c.lot_size,qerr=quoteEligibility(q,qty,'BUY');
        if(qerr){if(qerr.status==='UNRESOLVED'){unresolved++;missingQuoteEvidence++;}else rejected++;event(t,qerr.status,'Entry: '+qerr.reason,{contract:d.contract});}
        else {
          const entry=executionPrice(q,'BUY'),cost=round(entry*qty+estimateCharges(entry*qty,entry*qty));
          const risk=round((entry-d.stop_loss)*qty+estimateCharges(entry*qty,d.stop_loss*qty));
          const reward=round((d.target-entry)*qty-estimateCharges(entry*qty,d.target*qty));
          let reason=null;
          if(!(0<d.stop_loss&&d.stop_loss<entry&&entry<d.target&&q.bid>d.stop_loss))reason='Invalid or already breached absolute stop/target';
          else if(cost>LAB_CONFIG.position_max)reason='All-in cost exceeds ₹2,000';
          else if(cost>equity)reason='Insufficient isolated research cash';
          else if(!(risk>0&&risk<=LAB_CONFIG.daily_risk_max&&dailyLoss+risk<=LAB_CONFIG.daily_risk_max))reason='₹700 planned risk or daily gross-loss budget exceeded';
          else if(reward<=0)reason='No positive estimated net reward after charges';
          if(reason){rejected++;event(t,'REJECTED',reason,{contract:d.contract,estimated_total_cost:cost});}
          else {position={contract:c,quantity:qty,decision_at:d.timestamp,entry_at:t,entry_price:entry,stop:d.stop_loss,target:d.target,all_in_cost:cost,planned_net_risk:risk,entry_quote:{timestamp:t,bid:q.bid,ask:q.ask,ask_qty:q.ask_qty}};event(t,'ENTRY','Observed next-close ask with adverse tick',{contract:d.contract,all_in_cost:cost});}
        }
      }
    }
    previous=t;
    if(timeOf(t)>='15:10')continue; // next close must be strictly before 15:15
    const d=decisions.get(t);
    if(!d){event(t,'MISSING_DECISION','No recorded variant decision at this completed slot');continue;}
    if(d.verdict==='NO_TRADE')continue;
    if(position){rejected++;event(t,'REJECTED','Decision while an existing position is open',{contract:d.contract});continue;}
    pending=d;
  }
  if(!blocked&&position)fail(previous||position.entry_at,'Data ended before an observed exit',{contract:position.contract.symbol});
  if(!blocked&&pending){unresolved++;event(pending.timestamp,'UNRESOLVED','Data ended before next eligible close',{contract:pending.contract});}
  const wins=trades.filter(t=>t.net_pnl>0),losses=trades.filter(t=>t.net_pnl<0),grossWins=wins.reduce((s,t)=>s+t.net_pnl,0),grossLoss=-losses.reduce((s,t)=>s+t.net_pnl,0);
  const evaluation_mode=missingQuoteEvidence>0?'OBSERVED_SUBSET':quoteEvidence.evaluation_mode;
  return {metrics:{initial_capital:LAB_CONFIG.initial_capital,ending_capital:equity,trades:trades.length,net_pnl:round(equity-LAB_CONFIG.initial_capital),fees:round(fees),win_rate:trades.length?wins.length/trades.length:null,profit_factor:grossLoss?grossWins/grossLoss:null,expectancy:trades.length?round((equity-LAB_CONFIG.initial_capital)/trades.length):null,max_drawdown:round(drawdown),unresolved,rejected,...signals,...coverage,...quoteEvidence,evaluation_mode,missing_required_quote_events:missingQuoteEvidence,complete:!blocked&&unresolved===0&&evaluation_mode==='QUOTE_BASED'&&(dataset.provenance==='synthetic_fixture'||coverage.coverage_complete)},trades,events,events_truncated:events.length>=500};
}
function eligibleResult(r){return r?.metrics?.complete&&['QUOTE_BASED','CANDLE_ESTIMATED'].includes(r.metrics.evaluation_mode)&&r.metrics.trades>0&&r.metrics.missing_decisions===0;}
/** Freeze selection from discovery/comparison only. Never read holdout outcomes. */
export function selectCandidate(discovery,comparison){
  const estimate=discovery.baseline?.metrics?.evaluation_mode==='CANDLE_ESTIMATED';
  if(estimate&&(!eligibleResult(discovery.baseline)||!eligibleResult(comparison.baseline)))return null;
  return Object.keys(estimate?comparison:discovery).filter(k=>eligibleResult(estimate?discovery.baseline:discovery[k])&&eligibleResult(comparison[k])&&comparison[k].metrics.evaluation_mode===(estimate?'CANDLE_ESTIMATED':'QUOTE_BASED')).sort((a,b)=>comparison[b].metrics.net_pnl-comparison[a].metrics.net_pnl||comparison[a].metrics.max_drawdown-comparison[b].metrics.max_drawdown||a.localeCompare(b))[0]??null;
}
/** Replay a versioned dataset in independent research stages. `through:'comparison'` never runs holdout. */
export function runLab(raw,{checkpoint=null,onProgress,through='holdout',allowFixture=false}={}){
  assert(['discovery','comparison','holdout'].includes(through),'Invalid run stage');const dataset=validateDataset(raw,{allowFixture});
  assert(dataset.decisions.length>0,'No recorded decisions. Import genuine point-in-time decisions generated by the isolated runner; no model called by browser.');
  if(through==='discovery')assert(dataset.evaluation_mode==='CANDLE_ESTIMATE','Discovery-only mode requires candle estimate');
  if(dataset.evaluation_mode==='CANDLE_ESTIMATE'){
    const declared=dataset.decision_provenance.variants??[];
    if(through==='discovery')assert(declared.length===1&&declared[0].id==='baseline','Discovery-only requires exactly one baseline');
    else assert(declared.length>=2,'Comparison requires predeclared baseline and candidate variants');
  }
  const parts=partitionDates(dataset),coverage={discovery:stageCoverage(dataset,parts.discovery,'discovery'),comparison:stageCoverage(dataset,parts.comparison,'comparison'),holdout:stageCoverage(dataset,parts.holdout,'holdout')},quoteEvidence={discovery:stageQuoteEvidence(dataset,parts.discovery),comparison:stageQuoteEvidence(dataset,parts.comparison),holdout:stageQuoteEvidence(dataset,parts.holdout)},trainingDates=new Set([...parts.discovery,...parts.comparison]);
  const candle=dataset.evaluation_mode==='CANDLE_ESTIMATE';
  const ids=(candle?dataset.decision_provenance.variants.map(v=>v.id):[...new Set(dataset.decisions.filter(d=>trainingDates.has(dateOf(d.timestamp))).map(d=>d.variant_id))]).sort();assert(ids.length>0,'No pre-holdout variant decisions');
  const dataset_fingerprint=fingerprint(dataset),config_signature=fingerprint({config:LAB_CONFIG,through});
  const discoveryIds=candle?['baseline']:ids;
  const tasks=[...discoveryIds.map(id=>({stage:'discovery',id})),...(through==='discovery'?[]:ids.map(id=>({stage:'comparison',id})))];
  let results={},completed=0;
  if(checkpoint){
    assert(checkpoint.schema_version===1&&checkpoint.engine_version===ENGINE_VERSION&&checkpoint.dataset_fingerprint===dataset_fingerprint&&checkpoint.config_signature===config_signature,'Checkpoint does not match exact dataset, run mode and configuration');
    assert(Number.isInteger(checkpoint.completed)&&checkpoint.completed>=0&&checkpoint.completed<=tasks.length+(through==='holdout'?1:0),'Invalid checkpoint progress');
    assert(checkpoint.results&&typeof checkpoint.results==='object'&&checkpoint.integrity===fingerprint(checkpoint.results),'Checkpoint result integrity mismatch');
    completed=checkpoint.completed;results=JSON.parse(JSON.stringify(checkpoint.results));
    const expectedKeys=tasks.slice(0,Math.min(completed,tasks.length)).map(t=>`${t.stage}:${t.id}`);
    if(completed>tasks.length)expectedKeys.push('holdout');
    assert(stringify(Object.keys(results).sort())===stringify(expectedKeys.sort()),'Checkpoint has unexpected or missing completed results');
  }
  const total=tasks.length+(through==='holdout'?1:0);
  function snapshot(){return {schema_version:1,engine_version:ENGINE_VERSION,dataset_fingerprint,config_signature,completed,results:JSON.parse(JSON.stringify(results)),integrity:fingerprint(results)};}
  function progress(){onProgress?.({completed,total,checkpoint:snapshot()});}
  for(let j=0;j<tasks.length;j++){
    const {stage,id}=tasks[j],key=`${stage}:${id}`;
    if(j<completed){
      const verified=simulateVariant(dataset,parts[stage],id,stage);
      assert(stringify(results[key])===stringify(verified),'Checkpoint completed result does not match deterministic dataset replay');
      results[key]=verified;continue;
    }
    results[key]=simulateVariant(dataset,parts[stage],id,stage);completed=j+1;progress();
  }
  const stageMap=stage=>Object.fromEntries((stage==='discovery'?discoveryIds:through==='discovery'?[]:ids).map(id=>[id,results[`${stage}:${id}`]]));
  const discovery=stageMap('discovery'),comparison=stageMap('comparison');const selected_variant=through==='discovery'?null:selectCandidate(discovery,comparison);
  let holdout={dates:parts.holdout,coverage:coverage.holdout,quote_evidence:quoteEvidence.holdout,evaluation_mode:quoteEvidence.holdout.evaluation_mode,selected_variant,metrics:null,trades:[],events:[],status:through!=='holdout'?'NOT_RUN':!selected_variant?'BLOCKED_NO_COMPARABLE_CANDIDATE':'PENDING'};
  if(through==='holdout'){
    if(selected_variant){if(candle)assert(dataset.decisions.filter(d=>parts.holdout.includes(dateOf(d.timestamp))).every(d=>d.variant_id===selected_variant),'April decisions do not match frozen selected variant');const run=simulateVariant(dataset,parts.holdout,selected_variant,'holdout');holdout={...holdout,...run,evaluation_mode:run.metrics.evaluation_mode,status:run.metrics.complete&&run.metrics.missing_decisions===0?'COMPLETED':'INCOMPLETE'};}
    if(completed>tasks.length){assert(stringify(results.holdout)===stringify(holdout),'Checkpoint holdout result does not match deterministic dataset replay');results.holdout=holdout;}
    else {results.holdout=holdout;completed=total;progress();}
  }
  const stageMode=(stage,variants)=>Object.values(variants).some(r=>r.metrics.evaluation_mode==='OBSERVED_SUBSET')?'OBSERVED_SUBSET':quoteEvidence[stage].evaluation_mode;
  const dMode=stageMode('discovery',discovery),cMode=stageMode('comparison',comparison),modes=[dMode,cMode,holdout.evaluation_mode];
  const evaluation_mode=candle?'CANDLE_ESTIMATED':modes.every(m=>m==='SIGNAL_ONLY')?'SIGNAL_ONLY':modes.every(m=>m==='QUOTE_BASED')?'QUOTE_BASED':'OBSERVED_SUBSET';
  return {schema_version:1,engine_version:ENGINE_VERSION,evaluation_mode,provenance:dataset.provenance,source:dataset.source,decision_provenance:dataset.decision_provenance,dataset_fingerprint,config:{...LAB_CONFIG,...(candle?{estimated_slippage_pct:1,estimated_min_adverse_tick:0.05,minute_volume_unit:'contracts_quantity',entry_method:'NEXT_FULL_MINUTE_OPEN',ambiguous_intrabar:'STOP_FIRST',stage_protocol:'FEB_BASELINE_MAR_COMPARE_APR_FROZEN'}:{})},stages:{discovery:{dates:parts.discovery,coverage:coverage.discovery,quote_evidence:quoteEvidence.discovery,evaluation_mode:dMode,variants:discovery},comparison:{dates:parts.comparison,coverage:coverage.comparison,quote_evidence:quoteEvidence.comparison,evaluation_mode:cMode,variants:comparison,...(through==='discovery'?{status:'NOT_RUN'}:{})},holdout},selected_variant,checkpoint:snapshot(),limitations:candle?[
    'CANDLE_ESTIMATED: hypothetical historical candle-price simulation only. Actual executable verdict is NO_TRADE; not quote-based; no broker fill, spread, depth, or live-performance claim.',
    'Entries use the next full minute open, exits use recorded minute OHLC with stop-first ambiguity policy, 1% adverse slippage (minimum one tick). Completed-minute total traded quantity is ex-post evidence, not available liquidity at the open/exit time; at least one lot is required for estimated observations but this cannot establish an executable fill.',
    'Missing or insufficient-volume observations remain unresolved, never fabricated. Planned losses may be exceeded by gaps. Estimated fees and research wallet only; no live promotion.',
    'February baseline only, March baseline and predeclared candidates, April frozen winner only. All expected calendar sessions and decision opportunities required for eligibility.'
  ]:[...LIMITATIONS]};
}
