#!/usr/bin/env node
/**
 * Standalone, operator-run Backtesting Lab. No imports from live Python runtime,
 * DB, broker, scheduler, production keys, or production environment settings.
 * Default path is offline. Optional Gemini calls require explicit isolated
 * credential file, measured quota and opt-in; no retries or fallbacks.
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';
import { validateDataset, partitionDates, runLab, estimateCharges } from '../frontend/src/backtesting/engine.js';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export const RUNNER_VERSION = 'lab-runner-v1';
const IST_OFFSET = 330 * 60_000;
const CAP = 2000;
const PREFERRED = 1000;
const MAX_LAB_REQUESTS = 300;
const MAX_REQUESTS_PER_MINUTE = 12;
const MAX_CONFIG_AGE_MS = 30 * 60_000;
const hash = (value) => crypto.createHash('sha256').update(JSON.stringify(value)).digest('hex');
const validNum = (n) => typeof n === 'number' && Number.isFinite(n);
const round = (n) => validNum(n) ? Math.round(n * 100) / 100 : null;
const timestamp = (iso) => Date.parse(iso);
const istTimestamp = (ms) => new Date(ms+IST_OFFSET).toISOString().slice(0,19)+'+05:30';
const day = (iso) => new Date(timestamp(iso) + IST_OFFSET).toISOString().slice(0, 10);
const localMinute = (iso) => { const d = new Date(timestamp(iso) + IST_OFFSET); return d.getUTCHours() * 60 + d.getUTCMinutes(); };

export function marketHoursBlocked(now = new Date()) {
  const d = new Date(now.getTime() + IST_OFFSET);
  const weekday = d.getUTCDay();
  const minute = d.getUTCHours() * 60 + d.getUTCMinutes();
  // Conservative pre/post-market buffer; no holiday exemptions or override.
  return weekday >= 1 && weekday <= 5 && minute >= 8 * 60 + 45 && minute < 16 * 60;
}

// AST reads constants only: never imports production modules or .env.
export function readCurrentRolePrompts(repo = REPO) {
  const py = `
import ast, json, pathlib, sys
root=pathlib.Path(sys.argv[1])
out={"prompts":{},"models":{}}
for role in ("bull","bear","judge"):
    tree=ast.parse((root/"backend"/"agents"/(role+"_agent.py")).read_text())
    name="_"+role.upper()+"_SYSTEM_PROMPT"
    for item in tree.body:
        if isinstance(item,ast.Assign) and any(isinstance(t,ast.Name) and t.id==name for t in item.targets):
            out["prompts"][role]=ast.literal_eval(item.value)
    config=ast.parse((root/"backend"/"config.py").read_text())
    model="GEMINI_"+role.upper()+"_MODEL"
    for item in ast.walk(config):
        if isinstance(item,ast.AnnAssign) and isinstance(item.target,ast.Name) and item.target.id==model and isinstance(item.value,ast.Call):
            out["models"][role]=ast.literal_eval(next(k.value for k in item.value.keywords if k.arg=="default"))
assert set(out["prompts"])=={"bull","bear","judge"} and set(out["models"])=={"bull","bear","judge"}
print(json.dumps(out))
`;
  const result = JSON.parse(execFileSync('python3', ['-c', py, repo], { encoding: 'utf8', maxBuffer: 1024 * 1024 }));
  return { ...result, fingerprint: hash(result) };
}

function assertInteger(n, min, max, label) {
  if (!Number.isInteger(n) || n < min || n > max) throw new Error(`Invalid ${label} (must be integer ${min}–${max})`);
}

export function validateQuotaConfig(config, models, now = new Date()) {
  if (!config || config.isolated_project_confirmed !== true || config.free_tier_confirmed !== true || config.measurement_source !== 'manual_provider_quota') {
    throw new Error('Explicit isolated free-tier project and measured provider quota confirmation required');
  }
  const measured = timestamp(config.measured_at);
  if (!Number.isFinite(measured) || measured > now.getTime() || now.getTime() - measured > MAX_CONFIG_AGE_MS) {
    throw new Error('Quota measurement missing or older than 30 minutes; no request sent');
  }
  assertInteger(config.max_total_requests, 3, MAX_LAB_REQUESTS, 'max_total_requests');
  assertInteger(config.max_requests_per_minute, 1, MAX_REQUESTS_PER_MINUTE, 'max_requests_per_minute');
  const caps = {};
  for (const model of new Set(Object.values(models))) {
    const measuredRemaining = config.remaining_by_model?.[model];
    const reserve = config.reserve_by_model?.[model];
    assertInteger(measuredRemaining, 0, 100000, `remaining quota for ${model}`);
    assertInteger(reserve, 1, 100000, `reserved quota for ${model}`);
    if (reserve > measuredRemaining) throw new Error(`No usable budget for ${model}`);
    caps[model] = measuredRemaining - reserve;
  }
  return caps;
}

export class QuotaGuard {
  constructor(config, models, { now = () => new Date(), sleep = (ms) => new Promise(r => setTimeout(r, ms)) } = {}) {
    this.config = config; this.models = models; this.now = now; this.sleep = sleep;
    this.caps = validateQuotaConfig(config, models, now());
    this.used = {}; this.total = 0; this.lastAttempt = -Infinity;
  }
  assertClock() {
    if (marketHoursBlocked(this.now())) throw new Error('Lab Gemini blocked during weekday 08:45–16:00 IST; live quota protected');
    validateQuotaConfig(this.config, this.models, this.now());
  }
  canStartDebate() {
    this.assertClock();
    const needed = {};
    for (const model of Object.values(this.models)) needed[model] = (needed[model] || 0) + 1;
    return this.total + 3 <= this.config.max_total_requests &&
      Object.entries(needed).every(([model, n]) => (this.used[model] || 0) + n <= this.caps[model]);
  }
  async reserve(model) {
    this.assertClock();
    if (!(model in this.caps) || this.total >= this.config.max_total_requests || (this.used[model] || 0) >= this.caps[model]) {
      throw new Error('Lab quota limit reached; no request sent');
    }
    const wait = Math.ceil(60_000 / this.config.max_requests_per_minute) - (this.now().getTime() - this.lastAttempt);
    if (wait > 0) await this.sleep(wait);
    this.assertClock();
    this.lastAttempt = this.now().getTime(); this.total++; this.used[model] = (this.used[model] || 0) + 1;
  }
}

function ema(values, period) {
  if (values.length < period || values.some(v => !validNum(v))) return null;
  let v = values.slice(0, period).reduce((s, n) => s+n, 0) / period;
  const k = 2 / (period + 1);
  for (const n of values.slice(period)) v += (n-v)*k;
  return round(v);
}
function rsi(values, period = 14) {
  if (values.length < period + 1) return null;
  const changes = values.slice(1).map((v, i) => v - values[i]);
  let gain = 0, loss = 0;
  for (const c of changes.slice(0, period)) { gain += Math.max(c, 0); loss += Math.max(-c, 0); }
  gain /= period; loss /= period;
  for (const c of changes.slice(period)) { gain = (gain*(period-1)+Math.max(c,0))/period; loss = (loss*(period-1)+Math.max(-c,0))/period; }
  return round(loss === 0 ? (gain === 0 ? 50 : 100) : 100 - 100/(1+gain/loss));
}
function atr(rows, period=14) {
  if (rows.length < period+1) return null;
  const trs = rows.slice(1).map((r,i)=>Math.max(r.high-r.low, Math.abs(r.high-rows[i].close), Math.abs(r.low-rows[i].close)));
  let v=trs.slice(0,period).reduce((s,n)=>s+n,0)/period;
  for (const t of trs.slice(period)) v=(v*(period-1)+t)/period;
  return round(v);
}
function completeAggregates(rows, interval) {
  const groups = new Map();
  const n = interval / 5;
  for (const b of rows) {
    const elapsed = localMinute(b.timestamp)-555;
    if (elapsed < 5 || elapsed > 375 || elapsed % 5 !== 0) continue;
    const bucket = Math.ceil(elapsed/interval);
    const key=day(b.timestamp)+':'+bucket;
    if(!groups.has(key)) groups.set(key, []);
    groups.get(key).push(b);
  }
  return [...groups.values()].filter(g => g.length === n && g.every((b,i)=>i===0||timestamp(b.timestamp)-timestamp(g[i-1].timestamp)===300000))
    .map(g=>({timestamp:g.at(-1).timestamp,open:g[0].open,high:Math.max(...g.map(b=>b.high)),low:Math.min(...g.map(b=>b.low)),close:g.at(-1).close}));
}
function frame(rows) {
  const closes=rows.map(r=>r.close), fast=ema(closes,20), slow=ema(closes,50);
  return { bars:rows.length, ema_20:fast, ema_50:slow, rsi:rsi(closes), direction:fast===null||slow===null?'UNKNOWN':fast>slow?'BULLISH':fast<slow?'BEARISH':'NEUTRAL', last_completed:rows.at(-1)?.timestamp??null };
}
export function buildHistoricalSnapshot(dataset, at) {
  const atMs=timestamp(at);
  const spot=dataset.spot.filter(b=>timestamp(b.timestamp)<=atMs);
  const current=spot.at(-1);
  if (!current || timestamp(current.timestamp)!==atMs) throw new Error('Decision requires an actual completed spot bar');
  const today=day(at);
  const session=spot.filter(b=>day(b.timestamp)===today);
  const closes=spot.map(r=>r.close);
  const options=[], observedOptions=[];
  for(const c of dataset.contracts) {
    if(c.expiry<today) continue;
    const b=c.bars.find(q=>timestamp(q.timestamp)===atMs);
    if(!b)continue;
    const oi=b.open_interest??b.oi;
    const prior=c.bars.find(q=>timestamp(q.timestamp)===atMs-300000);
    const priorOi=prior?.open_interest??prior?.oi;
    observedOptions.push({symbol:c.symbol,expiry:c.expiry,strike:c.strike,option_type:c.option_type,
      historical_close:b.close,close_is_not_executable:true,volume:validNum(b.volume)&&b.volume>=0?b.volume:null,
      open_interest:validNum(oi)&&oi>=0?oi:null,open_interest_change:validNum(oi)&&oi>=0&&validNum(priorOi)&&priorOi>=0?round(oi-priorOi):null});
    if (!validNum(b.bid)||!validNum(b.ask)||b.bid<=0||b.ask<b.bid ||
      !Number.isInteger(b.ask_qty)||b.ask_qty<c.lot_size||!Number.isInteger(b.bid_qty)||b.bid_qty<c.lot_size) continue;
    const spread=100*(b.ask-b.bid)/((b.ask+b.bid)/2);
    const premium=b.ask*c.lot_size;
    const cost=premium+estimateCharges(premium,premium);
    if (cost>CAP || spread>2) continue;
    options.push({symbol:c.symbol,expiry:c.expiry,strike:c.strike,option_type:c.option_type,lot_size:c.lot_size,bid:b.bid,ask:b.ask,bid_qty:b.bid_qty,ask_qty:b.ask_qty,spread_pct:round(spread),estimated_total_cost:round(cost),budget_fit:cost<=PREFERRED?'within_preferred':'within_max',exchange_timestamp:b.timestamp,otm_pts:round(c.option_type==='CE'?c.strike-current.close:current.close-c.strike)});
  }
  options.sort((a,b)=>Math.abs(a.strike-current.close)-Math.abs(b.strike-current.close)||a.symbol.localeCompare(b.symbol));
  observedOptions.sort((a,b)=>Math.abs(a.strike-current.close)-Math.abs(b.strike-current.close)||a.symbol.localeCompare(b.symbol));
  const observedSubset=observedOptions.slice(0,12);
  const sums={CE:0,PE:0},counts={CE:0,PE:0};
  for(const c of observedSubset){if(c.open_interest!==null){sums[c.option_type]+=c.open_interest;counts[c.option_type]++;}}
  const daily=completeAggregates(spot,375);
  const five=frame(spot);
  const fifteen=frame(completeAggregates(spot,15));
  const hour=frame(completeAggregates(spot,60));
  const oneDay=frame(daily);
  const known=[five,fifteen,hour,oneDay].filter(f=>f.direction!=='UNKNOWN');
  return {
    symbol:'NIFTY', timestamp:at, data_status:'historical_research_only', spot_price:current.close,
    ema_20:five.ema_20,ema_50:five.ema_50,rsi:rsi(closes),atr:atr(spot),vwap:null,session_reference:'UNAVAILABLE',
    vix:null,pcr:null,ce_oi_change:null,pe_oi_change:null,call_oi_wall:null,put_oi_wall:null,
    supertrend_direction:'UNAVAILABLE',supertrend_value:null,cpr_width_type:'UNAVAILABLE',
    day_high:Math.max(...session.map(b=>b.high)),day_low:Math.min(...session.map(b=>b.low)),day_open:session[0].open,
    timeframes:{'1m':{direction:'UNKNOWN',reason:'not supplied'},'5m':five,'15m':fifteen,'1h':hour,'1d':oneDay},
    market_regime:known.length&&known.every(f=>f.direction===known[0].direction)?known[0].direction:'RANGE_OR_TRANSITION',
    minutes_to_close:Math.max(0,930-localMinute(at)),
    affordable_contracts:options.slice(0,12),
    observed_option_candles:observedSubset,
    observed_oi_subset:{scope:'imported_nearby_contract_subset_not_market_pcr',ce_records:counts.CE,pe_records:counts.PE,ce_open_interest:counts.CE?sums.CE:null,pe_open_interest:counts.PE?sums.PE:null,ratio:counts.CE&&counts.PE&&sums.CE>0?round(sums.PE/sums.CE):null},
    limitations:['Historical completed OHLC only. No live spot, no synthetic indicators or quotes. Missing market-wide OI/PCR/VIX/VWAP/Greeks remain unavailable. Supplied option OI/volume/close are explicitly non-executable subset evidence.','No later bars or future outcome supplied to model.']
  };
}

const LAB_ADAPTER = `
ISOLATED HISTORICAL BACKTEST ONLY — no live order, no live execution, no account or brokerage access.
The snapshot contains only completed historical observations known at the decision timestamp.
Keep the recorded-analysis rule: verdict NO_TRADE. If evidence supports hypothetical
research_direction BUY CE or BUY PE, also return contract_symbol exactly as present
in affordable_contracts, recommended_strike, entry_price equal to that contract's observed
ask, positive stop_loss below entry_price and target above entry_price. If unsuitable,
return research_direction NO_TRADE. Missing is UNAVAILABLE. These fields are
hypotheses for an isolated simulator and must never be used for live orders.
No prediction of certainty or profit. This adapter does not convert historical analyses to live trades.
`;

function validateVariantConfig(variants) {
  if (!Array.isArray(variants)||variants.length<2||variants.length>4) throw new Error('Require 2–4 explicitly named variants, including baseline');
  const ids=new Set();
  for(const v of variants) {
    if(!v||typeof v.id!=='string'||!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(v.id)||['constructor','prototype','__proto__'].includes(v.id)||ids.has(v.id)||typeof v.judge_advice!=='string'||v.judge_advice.length>800) throw new Error('Invalid variant id/advice');
    ids.add(v.id);
  }
  if (variants.find(v=>v.id==='baseline')?.judge_advice!=='') throw new Error('baseline must have no extra Judge advice');
  return variants;
}

function validateRoleOutput(role, data) {
  if (!data || typeof data!=='object' || !Number.isInteger(data.confidence)||data.confidence<1||data.confidence>10) throw new Error(`Invalid ${role} response (not retried)`);
  if (role === 'judge') {
    if (data.verdict!=='NO_TRADE'||!['BUY CE','BUY PE','NO_TRADE'].includes(data.research_direction)||typeof data.reasoning!=='string'||!data.reasoning.trim()) throw new Error('Invalid historical Judge response (not retried)');
  } else if (!validNum(data.strike)||data.strike<=0||typeof data.thesis!=='string'||!data.thesis.trim()||!Array.isArray(data.arguments)||!data.arguments.length||!data.arguments.every(a=>typeof a==='string'&&a.trim())) {
    throw new Error(`Invalid ${role} response (not retried)`);
  }
  return data;
}

export async function generateRole(role, system, payload, model, {guard, apiKey, fetchImpl=fetch, recordAttempt=()=>{}}) {
  await guard.reserve(model);
  recordAttempt({role,model,timestamp:new Date().toISOString()});
  const response=await fetchImpl(`https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,{
    method:'POST',headers:{'content-type':'application/json','x-goog-api-key':apiKey},
    body:JSON.stringify({systemInstruction:{parts:[{text:system}]},contents:[{role:'user',parts:[{text:JSON.stringify(payload)}]}],
      generationConfig:{temperature:0.2,maxOutputTokens:role==='judge'?3072:2048,responseMimeType:'application/json'}}),
    signal:AbortSignal.timeout(30000),redirect:'error'
  });
  if(!response.ok) throw new Error(`Gemini ${role} HTTP ${response.status}; no retry/fallback`);
  const body=await response.json();
  const raw=body.candidates?.[0]?.content?.parts?.filter(p=>!p.thought).map(p=>p.text||'').join('');
  let data;try{data=JSON.parse(raw);}catch{throw new Error(`Invalid ${role} JSON; no retry/fallback`);}
  return validateRoleOutput(role,data);
}

export function decisionFromJudge(snapshot, judge, variantId, latencySeconds, metadata={}) {
  const research=judge.research_direction;
  const candidate=snapshot.affordable_contracts.find(c=>c.symbol===judge.contract_symbol && c.option_type===research.slice(-2) && c.strike===judge.recommended_strike);
  const valid=research!=='NO_TRADE'&&candidate&&validNum(judge.entry_price)&&Math.abs(judge.entry_price-candidate.ask)<0.005&&validNum(judge.stop_loss)&&validNum(judge.target)&&0<judge.stop_loss&&judge.stop_loss<candidate.ask&&candidate.ask<judge.target;
  return {timestamp:snapshot.timestamp,available_at:istTimestamp(timestamp(snapshot.timestamp)+latencySeconds*1000),variant_id:variantId,
    verdict:valid?research:'NO_TRADE',contract:valid?candidate.symbol:null,
    stop_loss:valid?judge.stop_loss:0,target:valid?judge.target:0,confidence:judge.confidence,
    reasoning:(valid||research==='NO_TRADE'?judge.reasoning:'Unexecutable historical model proposal (exact observed contract/ask or price geometry invalid): '+judge.reasoning).slice(0,2000),
    historical_judge_verdict:'NO_TRADE',research_direction:research,metadata};
}

function writeJson(file,value) {
  const temp=file+'.'+crypto.randomUUID()+'.tmp';
  fs.writeFileSync(temp,JSON.stringify(value,null,2)+'\n',{flag:'wx',mode:0o600});
  try{fs.renameSync(temp,file);}catch(e){fs.unlinkSync(temp);throw e;}
}
function externalPath(file) {
  const absolute=path.resolve(file);
  const canonical=fs.existsSync(absolute)?fs.realpathSync(absolute):path.join(fs.realpathSync(path.dirname(absolute)),path.basename(absolute));
  if(canonical===REPO||canonical.startsWith(REPO+path.sep)) throw new Error('Real lab key/data/config/checkpoint/output must be outside repository to prevent accidental commit');
  return canonical;
}
function keyFromFile(file) {
  const absolute=externalPath(file);
  const stat=fs.statSync(absolute);
  if(!stat.isFile()||stat.size>512||((stat.mode&0o077)!==0)) throw new Error('Isolated key file must be private (0600) and small');
  const key=fs.readFileSync(absolute,'utf8').trim();
  if(!/^[A-Za-z0-9_-]{20,200}$/.test(key)) throw new Error('Invalid isolated key format');
  return key;
}
function readJson(file){return JSON.parse(fs.readFileSync(file,'utf8'));}
function checkpointHash(state){const {integrity,...payload}=state;return hash(payload);}
function saveCheckpoint(file,state){state.integrity=checkpointHash(state);writeJson(file,state);}
function ensureDistinct(paths){if(new Set(paths).size!==paths.length)throw new Error('Input, configuration, key, checkpoint and output paths must be distinct');}
function decisionKey(at, variant){return timestamp(at)+':'+variant;}

export async function runGeminiResearch(raw, config, {keyFile,checkpointFile,outputFile, fetchImpl=fetch, clock=()=>new Date(), sleep}={}) {
  if(raw.provenance!=='historical_exact_options')throw new Error('Gemini research requires explicitly sourced historical exact options, not fixture data');
  validateDataset(raw);
  if((raw.decisions||[]).length) throw new Error('Start Gemini generation from raw historical data with no existing decisions; use checkpoint to resume');
  const prompts=readCurrentRolePrompts();
  const variants=validateVariantConfig(config.variants);
  assertInteger(config.decision_latency_seconds,1,299,'decision_latency_seconds');
  // Validate provenance/advice before any provider request (including credential-like strings).
  validateDataset({...raw,decision_provenance:{source:'isolated_gemini_historical_research',runner:RUNNER_VERSION,prompt_fingerprint:prompts.fingerprint,models:prompts.models,variants,latency_assumption_seconds:config.decision_latency_seconds,selection_frozen_before_holdout:false}});
  const guard=new QuotaGuard(config,prompts.models,{now:clock,sleep});
  guard.assertClock(); // before reading explicit credential, never automatic key loading
  const cp=externalPath(checkpointFile), out=externalPath(outputFile), keyPath=externalPath(keyFile);
  ensureDistinct([cp,out,keyPath]);
  if(fs.existsSync(out))throw new Error('Output file already exists; choose a new output filename');
  const lock=cp+'.lock';
  const lockFd=fs.openSync(lock,'wx',0o600);
  try {
  const identity=hash({dataset:raw,variants,latency:config.decision_latency_seconds,prompts:prompts.fingerprint,runner:RUNNER_VERSION});
  const resumed=fs.existsSync(cp);
  const state=resumed?readJson(cp):{schema_version:1,runner_version:RUNNER_VERSION,identity,decisions:[],attempts:[],pending:null,selected_variant:null};
  if(resumed&&state.integrity!==checkpointHash(state))throw new Error('Checkpoint integrity mismatch; no request sent');
  if(state.identity!==identity||state.runner_version!==RUNNER_VERSION||!Array.isArray(state.decisions)||!Array.isArray(state.attempts))throw new Error('Checkpoint mismatch; use a new checkpoint file');
  if(state.pending)throw new Error('An interrupted/failed provider attempt is in checkpoint. No automatic duplicate/retry; inspect locally before starting a separate explicit job.');
  if(state.attempts.some(a=>timestamp(a.timestamp)>=timestamp(config.measured_at)))throw new Error('Resume requires a fresh provider quota measurement after previous attempts; no request sent');
  const key=keyFromFile(keyPath);
  const done=new Set(state.decisions.map(d=>decisionKey(d.timestamp,d.variant_id)));
  const partitions=partitionDates(raw);
  const isTraining=new Set([...partitions.discovery,...partitions.comparison]);
  const isHoldout=new Set(partitions.holdout);
  const sorted=raw.spot.map(b=>b.timestamp).sort((a,b)=>timestamp(a)-timestamp(b));
  // Do not give a model the last completed market sample; no subsequent fill possible.
  const eligible=sorted.filter(t=>localMinute(t)<910 && localMinute(t)>=560);
  const plan=async(times, selectedVariants)=>{
    for(const at of times)for(const variant of selectedVariants){
      const id=decisionKey(at,variant.id);
      if(done.has(id))continue;
      if(!guard.canStartDebate()){saveCheckpoint(cp,state);return false;}
      state.pending={timestamp:at,variant_id:variant.id};saveCheckpoint(cp,state);
      const snap=buildHistoricalSnapshot(raw,at);
      const recordAttempt=(attempt)=>{state.attempts.push({...attempt,id,timestamp:clock().toISOString()});saveCheckpoint(cp,state);};
      const opts={guard,apiKey:key,fetchImpl,recordAttempt};
      // Separate calls only; no fallback, no provider retry or parallel budget race.
      const bull=await generateRole('bull',prompts.prompts.bull,snap,prompts.models.bull,opts);
      const bear=await generateRole('bear',prompts.prompts.bear,snap,prompts.models.bear,opts);
      const judgeSystem=prompts.prompts.judge+'\n'+LAB_ADAPTER+(variant.judge_advice?'\nPredeclared lab-only candidate advisory: '+variant.judge_advice:'');
      const judge=await generateRole('judge',judgeSystem,{snapshot:snap,bull,bear},prompts.models.judge,opts);
      state.decisions.push(decisionFromJudge(snap,judge,variant.id,config.decision_latency_seconds,{runner:RUNNER_VERSION,model_config:prompts.models,prompt_fingerprint:prompts.fingerprint,decision_latency_assumption_seconds:config.decision_latency_seconds}));
      state.pending=null;done.add(id);saveCheckpoint(cp,state);
    }
    return true;
  };
  const trained=await plan(eligible.filter(t=>isTraining.has(day(t))),variants);
  if(!trained)return {status:'PAUSED_QUOTA',completed_decisions:state.decisions.length,requests_used_this_invocation:guard.total};
  const comparison=await runLab({...raw,decisions:state.decisions},{through:'comparison'});
  if(state.selected_variant&&state.selected_variant!==comparison.selected_variant)throw new Error('Checkpoint candidate selection changed; stop before holdout');
  state.selected_variant=comparison.selected_variant;
  if(!state.selected_variant){
    saveCheckpoint(cp,state);
    const dataset={...raw,decisions:state.decisions,decision_provenance:{source:'isolated_gemini_historical_research',runner:RUNNER_VERSION,prompt_fingerprint:prompts.fingerprint,models:prompts.models,selection_frozen_before_holdout:false,variants,latency_assumption_seconds:config.decision_latency_seconds}};
    writeJson(out,{schema_version:1,dataset,result:comparison});
    return {status:'BLOCKED_NO_COMPARABLE_CANDIDATE',completed_decisions:state.decisions.length,requests_used_this_invocation:guard.total};
  }
  if(!variants.some(v=>v.id===state.selected_variant))throw new Error('Comparison did not select a valid candidate');
  saveCheckpoint(cp,state);
  // The holdout is generated only for the frozen selected variant, never available to selection.
  const holdout=await plan(eligible.filter(t=>isHoldout.has(day(t))),variants.filter(v=>v.id===state.selected_variant));
  if(!holdout)return {status:'PAUSED_QUOTA',completed_decisions:state.decisions.length,selected_variant:state.selected_variant,requests_used_this_invocation:guard.total};
  const dataset={...raw,decisions:state.decisions,decision_provenance:{source:'isolated_gemini_historical_research',runner:RUNNER_VERSION,prompt_fingerprint:prompts.fingerprint,models:prompts.models,selection_frozen_before_holdout:true,variants,latency_assumption_seconds:config.decision_latency_seconds}};
  const result=await runLab(dataset);
  if(result.selected_variant!==state.selected_variant)throw new Error('Holdout changed selected variant (invalid)');
  writeJson(out,{schema_version:1,dataset,result});
  return {status:'COMPLETE',completed_decisions:state.decisions.length,selected_variant:state.selected_variant,requests_used_this_invocation:guard.total};
  } finally { fs.closeSync(lockFd); fs.unlinkSync(lock); }
}
function parseArgs(argv) {
  const opts={};
  for(let i=0;i<argv.length;i++){
    const k=argv[i];
    if(['--generate-gemini','--confirm-isolated-key'].includes(k))opts[k]=true;
    else if(['--input','--output','--config','--key-file','--checkpoint'].includes(k)&&argv[i+1]&&!argv[i+1].startsWith('--'))opts[k]=argv[++i];
    else throw new Error('Unknown or incomplete option: '+k);
  }
  return opts;
}
export async function main(argv=process.argv.slice(2)) {
  const args=parseArgs(argv);
  if(!args['--output'])throw new Error('Required: --output <result.json>');
  if(args['--generate-gemini']){
    if(!args['--confirm-isolated-key']||!args['--input']||!args['--config']||!args['--key-file']||!args['--checkpoint'])throw new Error('Gemini mode requires explicit input, config, isolated key confirmation/file and checkpoint; no fixture');
    const input=externalPath(args['--input']),cfg=externalPath(args['--config']);
    ensureDistinct([input,cfg,externalPath(args['--key-file']),externalPath(args['--checkpoint']),externalPath(args['--output'])]);
    const result=await runGeminiResearch(readJson(input),readJson(cfg),{keyFile:args['--key-file'],checkpointFile:args['--checkpoint'],outputFile:args['--output']});
    console.log(JSON.stringify(result));return;
  }
  if(args['--config']||args['--key-file']||args['--confirm-isolated-key'])throw new Error('Quota/key options accepted only in explicit --generate-gemini mode');
  if(!args['--input'])throw new Error('Required: --input <historical-with-decisions.json>');
  const input=externalPath(args['--input']),out=externalPath(args['--output']);
  const cp=args['--checkpoint']?externalPath(args['--checkpoint']):null;
  ensureDistinct(cp?[input,out,cp]:[input,out]);
  if(fs.existsSync(out))throw new Error('Output file already exists; choose a new output filename');
  const dataset=readJson(input);
  if(dataset.provenance!=='historical_exact_options')throw new Error('Real historical exact-option dataset required; synthetic fixtures are tests only');
  const checkpoint=cp&&fs.existsSync(cp)?readJson(cp):undefined;
  const result=await runLab(dataset,{checkpoint,onProgress:p=>{if(cp)writeJson(cp,p.checkpoint);}});
  writeJson(out,{schema_version:1,dataset,result});
  console.log(JSON.stringify({status:'COMPLETE',provenance:dataset.provenance,selected_variant:result.selected_variant}));
}
if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url)){
  main().catch(e=>{console.error('Lab stopped: '+e.message);process.exitCode=1;});
}
