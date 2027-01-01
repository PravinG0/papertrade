import React, { useEffect, useRef, useState } from 'react';
import {
  ArrowLeft, BarChart3, CheckCircle2, CircleAlert, Clock3, Download,
  FileJson, FlaskConical, FolderOpen, LockKeyhole, Pause, Play,
  RefreshCw, ShieldCheck, Sparkles, Upload,
} from 'lucide-react';
import { validateHistoricalLabInput, summarizeHistoricalCoverage, HISTORICAL_TEMPLATE, CANDLE_ESTIMATE_TEMPLATE, assertDatasetFileSize, STRICT_DATASET_MAX_BYTES, ESTIMATE_DATASET_MAX_BYTES } from '../backtesting/historicalInput.js';

const INR = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2 });
const panel = 'rounded-xl border border-slate-800 bg-white shadow-sm';
const primaryButton = 'inline-flex min-h-[40px] items-center justify-center gap-2 rounded-lg bg-cyan-600 px-3 py-2 text-xs font-bold text-white hover:bg-cyan-700 disabled:cursor-not-allowed disabled:opacity-50';
const secondaryButton = 'inline-flex min-h-[40px] items-center justify-center gap-2 rounded-lg border border-slate-800 bg-slate-900 px-3 py-2 text-xs font-semibold text-slate-300 hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50';
const stageInfo = [
  { id: 'discovery', number: '01', label: 'February · Baseline & discovery', description: 'Compare recorded candidate variants on imported February 2026 sessions.' },
  { id: 'comparison', number: '02', label: 'March · Candidate comparison', description: 'Evaluate candidates on imported March 2026 sessions and freeze the selection.' },
  { id: 'holdout', number: '03', label: 'April · Final holdout', description: 'Evaluate only the frozen candidate on imported April 2026 sessions. No retuning.' },
];
export const estimatedStageInfo = [
  { ...stageInfo[0], label: 'February · Baseline only & discovery', description: 'Evaluate the baseline only and identify weaknesses on February sessions.' },
  { ...stageInfo[1], description: 'Compare the baseline with predeclared improved candidates in March; freeze the research selection.' },
  { ...stageInfo[2], description: 'Evaluate the frozen research selection once on April sessions. No retuning.' },
];

function money(value) {
  return value == null || !Number.isFinite(Number(value)) ? '—' : INR.format(Number(value));
}
function number(value) {
  return value == null || !Number.isFinite(Number(value)) ? '—' : Number(value).toLocaleString('en-IN', { maximumFractionDigits: 2 });
}
function percent(value) {
  return value == null || !Number.isFinite(Number(value)) ? '—' : `${(Number(value) * 100).toFixed(1)}%`;
}
function saveJSON(value, name) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
async function readJSON(file, maxBytes = STRICT_DATASET_MAX_BYTES) {
  if (!file) throw new Error('Choose a JSON file.');
  if (file.size > maxBytes) throw new Error('File exceeds the browser limit. Use the standalone local runner for larger datasets; no data is truncated.');
  return JSON.parse(await file.text());
}
function windowLabel(dates = []) {
  if (!dates.length) return 'Awaiting dataset';
  return dates.length === 1 ? dates[0] : `${dates[0]} to ${dates[dates.length - 1]} · ${dates.length} sessions`;
}
export function Metrics({ metrics, signalOnly = false }) {
  if (!metrics) return <p className="text-xs text-slate-400">No eligible frozen candidate or completed results.</p>;
  signalOnly = signalOnly || metrics.evaluation_mode === 'SIGNAL_ONLY';
  const estimated = metrics.evaluation_mode === 'CANDLE_ESTIMATED';
  const items = signalOnly ? [
    ['Recorded decisions', number(metrics.decision_count)],
    ['Opportunities', number(metrics.opportunities)],
    ['Research BUY CE', number(metrics.research_buy_ce)],
    ['Research BUY PE', number(metrics.research_buy_pe)],
    ['Research NO TRADE', number(metrics.research_no_trade)],
    ['Unknown direction', number(metrics.research_unknown)],
    ['Executable BUY CE proposals', number(metrics.executable_buy_ce)],
    ['Executable BUY PE proposals', number(metrics.executable_buy_pe)],
    ['Executable NO TRADE proposals', number(metrics.executable_no_trade)],
    ['Missing decisions', number(metrics.missing_decisions)],
    ['Imported-date coverage', percent(metrics.spot_coverage_pct)],
    ['Observed spot closes', number(metrics.observed_spot_closes)],
    ['Missing spot closes', number(metrics.missing_spot_closes)],
  ] : [
    [estimated ? 'Estimated net P&L' : 'Net P&L', money(metrics.net_pnl)], [estimated ? 'Estimated trades' : 'Trades', number(metrics.trades)],
    [estimated ? 'Estimated win rate' : 'Win rate', percent(metrics.win_rate)], [estimated ? 'Estimated max drawdown' : 'Max drawdown', money(metrics.max_drawdown)],
    [estimated ? 'Estimated fees' : 'Fees', money(metrics.fees)], [estimated ? 'Estimated profit factor' : 'Profit factor', number(metrics.profit_factor)],
    [estimated ? 'Estimated expectancy / trade' : 'Expectancy / trade', money(metrics.expectancy)], [estimated ? 'Estimated ending capital' : 'Ending capital', money(metrics.ending_capital)],
    ['Unresolved', number(metrics.unresolved)], ['Rejected', number(metrics.rejected)], ...(estimated ? [['Hypothetical BUY CE', number(metrics.hypothetical_buy_ce)], ['Hypothetical BUY PE', number(metrics.hypothetical_buy_pe)], ['Actual executable BUY', number((metrics.executable_buy_ce ?? 0) + (metrics.executable_buy_pe ?? 0))], ['Actual executable NO TRADE', number(metrics.executable_no_trade)], ['Missing required minutes', number(metrics.missing_required_minute_events)]] : [['No trade', number(metrics.no_trade)]]), ['Missing decisions', number(metrics.missing_decisions)], ['Opportunities', number(metrics.opportunities)], ['Imported-date coverage', percent(metrics.spot_coverage_pct)], ['Observed spot closes', number(metrics.observed_spot_closes)], ['Missing spot closes', number(metrics.missing_spot_closes)],
  ];
  return <>
  {estimated && <p className="text-[11px] rounded-md px-2 py-1.5 bg-amber-950 border border-amber-800 text-amber-700 font-semibold mb-2">Estimated candle-price results only. Not executable fills; volume is not proof of liquidity. Fees and reported P&amp;L are estimates.</p>}
  {metrics.evaluation_mode === 'OBSERVED_SUBSET' && <p className="text-[11px] rounded-md px-2 py-1.5 bg-amber-950 border border-amber-800 text-amber-700 font-semibold mb-2">Observed subset only — partial quote evidence. Hypothetical results are not eligible for candidate selection.</p>}
  {signalOnly && <p className="text-[11px] rounded-md px-2 py-1.5 bg-amber-950 border border-amber-800 text-amber-700 font-semibold mb-2">Signal analysis only. No executable quote evidence: P&amp;L, win rate, fills, equity and trade performance are unavailable.</p>}
  {(metrics.complete === false || metrics.missing_decisions > 0 || metrics.coverage_complete === false) && <p className="text-[11px] rounded-md px-2 py-1.5 bg-amber-950 border border-amber-800 text-amber-700 font-semibold mb-2">Incomplete observations — metrics are not a complete evaluation.</p>}
  <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3">
    {items.map(([label, value]) => (
      <div key={label} className="rounded-lg bg-slate-950 border border-slate-800/80 p-2.5 min-w-0">
        <dt className="text-[10px] uppercase tracking-wide font-semibold text-slate-400">{label}</dt>
        <dd className={`mt-1 text-sm font-bold font-mono num-tabular break-words ${(label === 'Estimated net P&L' || label === 'Net P&L') ? (Number(metrics.net_pnl) < 0 ? 'text-rose-600' : 'text-emerald-600') : 'text-ink'}`}>{value}</dd>
      </div>
    ))}
  </dl></>;
}
export function StageCard({ info, stage, preview, selected, signalOnly }) {
  signalOnly = signalOnly || stage?.evaluation_mode === 'SIGNAL_ONLY';
  const variants = stage?.variants ?? {};
  const evidence = stage || preview;
  const estimated = evidence?.evaluation_mode === 'CANDLE_ESTIMATED' || evidence?.quote_evidence?.evaluation_mode === 'CANDLE_ESTIMATED';
  return (
    <article className={panel + ' p-4 min-w-0'}>
      <div className="flex gap-2.5 items-start">
        <span className="rounded-lg bg-cyan-950 border border-cyan-800/60 text-cyan-600 font-mono font-bold text-xs p-2.5">{info.number}</span>
        <div className="min-w-0 flex-1">
          <h3 className="font-bold text-sm text-ink">{info.label}</h3>
          <p className="text-xs text-slate-400 mt-1">{info.description}</p>
        </div>
        {stage && stage.status !== 'NOT_RUN' && Object.keys(variants).length > 0 && info.id !== 'holdout' && <CheckCircle2 size={17} className="text-emerald-600 shrink-0" aria-label="Stage evaluated" />}{stage && (info.id === 'holdout' || stage.status === 'NOT_RUN') && <span className="text-[10px] font-bold uppercase shrink-0 text-slate-400">{String(stage.status || '').replaceAll('_',' ')}</span>}
      </div>
      <p className="mt-3 border-y border-slate-800 py-2 text-xs text-slate-400 font-medium">{evidence && !evidence.dates?.length ? "No sessions imported" : windowLabel(evidence?.dates)}</p>
      {(estimated || stage?.evaluation_mode) && <p className="mt-2 text-[10px] font-bold uppercase tracking-wide text-cyan-600">{estimated ? 'Estimated candle-price research' : String(stage.evaluation_mode).replaceAll('_', ' ')}</p>}
      {estimated && evidence?.quote_evidence && <div className="mt-2 text-[11px] text-amber-700 font-medium">Observed option minutes: {number(evidence.quote_evidence.minute_observations)}{evidence.quote_evidence.expected_minute_observations != null && <> / {number(evidence.quote_evidence.expected_minute_observations)} expected ({percent(evidence.quote_evidence.minute_coverage_pct)}) for {number(evidence.quote_evidence.contract_sessions)} sampled contract-sessions · missing minutes (including session edges): {number(evidence.quote_evidence.missing_minute_observations)}</>} · positive recorded volume: {number(evidence.quote_evidence.positive_volume_minute_count)} · volume at least one lot: {number(evidence.quote_evidence.usable_volume_minute_count)} · zero-volume rows: {number(evidence.quote_evidence.zero_volume_minute_count ?? evidence.quote_evidence.missing_or_zero_volume_minute_count)} · positive volume below one lot: {number(evidence.quote_evidence.sublot_volume_minute_count)}. {evidence.quote_evidence.minute_internal_gap_count != null && <> Internal gaps within observed contract-day spans (subset of missing minutes): {number(evidence.quote_evidence.minute_internal_gap_count)}.</>} Volume does not establish executable size or liquidity.</div>}
      {!estimated && evidence?.quote_evidence && <p className="mt-1 text-[11px] text-slate-400">Quote + size evidence: {number(evidence.quote_evidence.observed_quote_size_count)}/{number(evidence.quote_evidence.option_observations)} option observations · {number(evidence.quote_evidence.missing_quote_size_count)} missing.</p>}
      {evidence?.coverage && <div className="text-[11px] mt-2 text-slate-400"><strong>Expected-session spot coverage:</strong> {percent(evidence.coverage.spot_coverage_pct)} ({number(evidence.coverage.observed_spot_closes)}/{number(evidence.coverage.expected_spot_closes)} expected closes; {number(evidence.coverage.missing_spot_closes)} missing). {evidence.coverage.coverage_complete === false && <span className="font-semibold text-amber-700">Incomplete — selection blocked.</span>} {evidence.coverage.expected_sessions != null ? <> Expected sessions: {number(evidence.coverage.expected_sessions)} · imported: {number(evidence.coverage.observed_sessions)} · missing: {number(evidence.coverage.missing_sessions)}.</> : <>This is not whole-month coverage.</>}</div>}
      {preview && !stage && <p className="text-xs font-semibold text-amber-700 mt-2">Data coverage preview only · {number(preview.recorded_decisions)} recorded AI decisions. No replay results.</p>}
      <div className="mt-3 space-y-3">
        {stage?.status === 'NOT_RUN' ? <p className="py-3 text-xs text-slate-400">Not run. This stage requires its own predeclared decisions and the prior-stage research gate.</p> : info.id === 'holdout' && stage ? <>
          <p className="text-xs font-bold text-slate-300">{estimated ? "Frozen estimated-research variant:" : "Frozen variant:"} <span className="text-cyan-600">{stage.selected_variant ?? 'None — no comparable candidate'}</span></p>
          <Metrics metrics={stage.metrics} signalOnly={signalOnly} />
        </> : Object.keys(variants).length ? Object.entries(variants).map(([id, value]) => (
          <section key={id} className="space-y-2">
            <h4 className="text-xs font-semibold text-ink flex items-center gap-1.5 flex-wrap">{id}
              {info.id === 'comparison' && selected === id && <span className="bg-emerald-950 border border-emerald-800 rounded px-1.5 py-0.5 text-emerald-600 text-[10px] font-bold">{estimated ? "Frozen research selection" : "Frozen selection"}</span>}
            </h4>
            <Metrics metrics={value.metrics} signalOnly={signalOnly} />
          </section>
        )) : <p className="py-3 text-xs text-slate-400">{preview ? "No evaluation yet." : "Run the lab to calculate this stage."}</p>}
      </div>
    </article>
  );
}
function AuditTable({ result }) {
  const sources = [];
  for (const id of ['discovery', 'comparison']) {
    for (const [variant, value] of Object.entries(result.stages[id]?.variants || {})) sources.push({ key: `${id}:${variant}`, label: `${id} · ${variant}`, value });
  }
  const holdout = result.stages.holdout;
  if (holdout?.selected_variant) sources.push({ key: 'holdout', label: `holdout · ${holdout.selected_variant}`, value: holdout });
  const [choice, setChoice] = useState('holdout');
  const [mode, setMode] = useState('events');
  const [page, setPage] = useState(0);
  const source = sources.find(s => s.key === choice) || sources[0];
  const signalOnly = source?.value?.metrics?.evaluation_mode === 'SIGNAL_ONLY';
  const estimated = source?.value?.metrics?.evaluation_mode === 'CANDLE_ESTIMATED' || result.evaluation_mode === 'CANDLE_ESTIMATED';
  const rows = source?.value?.[signalOnly ? 'events' : mode] || [];
  const count = 30;
  const safePage = Math.max(0, Math.min(page, Math.ceil(rows.length / count) - 1));
  const columns = mode === 'trades' && !signalOnly
    ? [['Contract', ['contract', 'symbol']], ['Entry time', ['entry_at', 'entry_timestamp']], ['Exit time', ['exit_at', 'outcome_at', 'exit_timestamp']], [estimated ? 'Est. entry ₹' : 'Entry ₹', ['entry_price']], [estimated ? 'Est. exit ₹' : 'Exit ₹', ['exit_price']], ['Qty', ['quantity', 'qty']], [estimated ? 'Est. net ₹' : 'Net ₹', ['net_pnl']], ['Reason', ['exit_reason', 'reason']]]
    : [['Time', ['timestamp', 'decision_at', 'at']], ['Contract', ['contract', 'symbol']], ['Status', ['status', 'type', 'kind']], ['Proposal', ['verdict']], ['Reason', ['reason', 'message', 'reasoning']]];
  const read = (row, keys) => {
    const value = keys.map(key => row[key]).find(value => value != null);
    return value == null ? '—' : typeof value === 'object' ? JSON.stringify(value) : String(value);
  };
  return <section className={panel + ' p-4'}>
    <div className="flex flex-wrap justify-between items-center gap-2">
      <div><h2 className="text-sm font-bold text-ink">Trade & decision audit</h2><p className="text-xs text-slate-400 mt-1">{estimated ? "Estimated price scenarios, rejected or unresolved observations; no executable fills." : "Selected stage, executed simulations, rejected or unresolved observations."}</p></div>
      <div className="flex gap-2 flex-wrap">
        <label className="text-xs font-semibold text-slate-400">Stage / variant
          <select value={source?.key || ''} onChange={e => { setChoice(e.target.value); setPage(0); }} className="block mt-1 p-2 rounded-lg border border-slate-800 bg-white text-ink max-w-full">
            {!sources.length && <option value="">None</option>}
            {sources.map(s => <option value={s.key} key={s.key}>{s.label}</option>)}
          </select>
        </label>
        <label className="text-xs font-semibold text-slate-400">View
          <select value={signalOnly ? 'events' : mode} onChange={e => { setMode(e.target.value); setPage(0); }} className="block mt-1 p-2 rounded-lg border border-slate-800 bg-white text-ink">
            <option value="trades" disabled={signalOnly}>{estimated ? "Estimated trades" : "Trades"}</option><option value="events">Decision / event log</option>
          </select>
        </label>
      </div>
    </div>
    <div className="overflow-x-auto mt-4 rounded-lg border border-slate-800">
      <table className="w-full min-w-[600px] text-left text-xs">
        <thead className="bg-slate-900 text-slate-300"><tr>{columns.map(([label]) => <th scope="col" className="p-2.5 text-[10px] uppercase tracking-wide whitespace-nowrap" key={label}>{label}</th>)}<th scope="col" className="p-2.5">Evidence</th></tr></thead>
        <tbody className="divide-y divide-slate-800">
          {rows.length === 0 && <tr><td colSpan={columns.length + 1} className="p-6 text-center text-slate-400">No recorded {mode} for this selection.</td></tr>}
          {rows.slice(safePage * count, (safePage + 1) * count).map((row, i) => (
            <tr key={safePage * count + i} className="hover:bg-slate-950 align-top">
              {columns.map(([label, keys]) => <td className="p-2.5 font-mono num-tabular max-w-[240px] break-words" key={label}>{read(row, keys)}</td>)}
              <td className="p-2.5"><details><summary className="cursor-pointer text-cyan-600 font-semibold">Details</summary><pre className="whitespace-pre-wrap break-words text-[10px] min-w-[200px] max-w-[350px] mt-1">{JSON.stringify(row, null, 2)}</pre></details></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    {rows.length > count && <div className="mt-3 flex items-center justify-between text-xs"><button className={secondaryButton} disabled={safePage === 0} onClick={() => setPage(safePage - 1)}>Previous</button><span>{safePage * count + 1}–{Math.min((safePage + 1) * count, rows.length)} of {rows.length}</span><button className={secondaryButton} disabled={(safePage + 1) * count >= rows.length} onClick={() => setPage(safePage + 1)}>Next</button></div>}
  </section>;
}

export function EstimatedResearchBanner() {
  return <section role="status" className="rounded-xl border-2 border-amber-800 bg-amber-950 text-amber-700 p-4">
    <h2 className="text-sm font-bold">ESTIMATED CANDLE-PRICE RESEARCH</h2>
    <p className="font-semibold text-xs mt-1">Not executable fills · no bid/ask evidence · not live-ready</p>
    <p className="text-xs mt-2">Entry uses the next eligible minute open after decision availability, with at least 1% or one ₹0.05 tick adverse adjustment. Stop takes priority if both stop and target occur within the same minute; cutoff exit uses the 15:15 close. Missing minute evidence is not skipped. Recorded minute volume is not proof that an order would fill. Actual executable verdict remains NO TRADE in this mode. Results and estimated fees are not actual brokerage outcomes, comparable quote-based performance, or authorization to promote a live strategy.</p>
  </section>;
}

export default function BacktestingLab() {
  const [dataset, setDataset] = useState(null);
  const [coveragePreview, setCoveragePreview] = useState(null);
  const [filename, setFilename] = useState('');
  const [checkpoint, setCheckpoint] = useState(null);
  const [result, setResult] = useState(null);
  const [progress, setProgress] = useState(null);
  const [status, setStatus] = useState('idle');
  const [error, setError] = useState('');
  const workerRef = useRef(null);
  const checkpointRef = useRef(null);
  const generationRef = useRef(0);
  const busy = status === 'running' || status === 'loading';

  useEffect(() => {
    document.title = 'The TradeLab • Backtesting Lab';
    return () => workerRef.current?.terminate();
  }, []);

  function resetRun() {
    workerRef.current?.terminate();
    workerRef.current = null;
    generationRef.current++;
    checkpointRef.current = null;
    setCheckpoint(null);
    setProgress(null);
    setResult(null);
    setError('');
    setStatus('idle');
  }
  async function upload(event) {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    resetRun();
    setDataset(null);
    setCoveragePreview(null);
    setFilename('');
    setStatus('loading');
    try {
      const imported = await readJSON(file, ESTIMATE_DATASET_MAX_BYTES);
      // Runner envelopes include an audit result; never trust imported metrics.
      // Extract only original data and recompute via the isolated worker.
      const raw = imported?.schema_version === 1 && imported.dataset && imported.result ? imported.dataset : imported;
      assertDatasetFileSize(file.size, raw);
      const validated = validateHistoricalLabInput(raw, { requireDecisions: false });
      setCoveragePreview(summarizeHistoricalCoverage(validated));
      setDataset(raw);
      setFilename(file.name);
      setStatus(raw.decisions?.length ? 'ready' : 'needs decisions');
    } catch (err) { setError(err.message || 'Invalid dataset.'); setStatus('idle'); }
  }
  async function uploadCheckpoint(event) {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    if (!dataset) { setError('Load the exact original dataset first.'); return; }
    try {
      const restored = await readJSON(file);
      if (restored?.schema_version !== 1 || !restored.engine_version || !restored.dataset_fingerprint) throw new Error('Invalid checkpoint format.');
      checkpointRef.current = restored;
      setCheckpoint(restored);
      setProgress(null);
      setResult(null);
      setStatus('paused');
      setError('');
    } catch (err) { setError(err.message || 'Unable to load checkpoint.'); }
  }
  function run(resuming = false) {
    if (!dataset?.decisions?.length || busy) return;
    setError('');
    setResult(null);
    if (!resuming) { checkpointRef.current = null; setCheckpoint(null); setProgress(null); }
    const activeGeneration = ++generationRef.current;
    setStatus('running');
    let worker;
    try { worker = new Worker(new URL('../backtesting/labWorker.js', import.meta.url), { type: 'module' }); }
    catch (err) { setError(err.message || 'Worker could not start.'); setStatus('ready'); return; }
    workerRef.current = worker;
    const finish = () => { worker.terminate(); if (workerRef.current === worker) workerRef.current = null; };
    worker.onmessage = ({ data: msg }) => {
      if (activeGeneration !== generationRef.current) return;
      if (msg.type === 'progress') {
        checkpointRef.current = msg.checkpoint;
        setCheckpoint(msg.checkpoint);
        setProgress({ completed: msg.completed, total: msg.total });
      } else if (msg.type === 'result') {
        checkpointRef.current = msg.result.checkpoint;
        setCheckpoint(msg.result.checkpoint);
        setResult(msg.result);
        setStatus('complete');
        finish();
      } else if (msg.type === 'error') {
        setError(msg.message || 'Simulation stopped.');
        setStatus(checkpointRef.current ? 'paused' : 'ready');
        finish();
      }
    };
    worker.onerror = (event) => {
      if (activeGeneration !== generationRef.current) return;
      setError(event.message || 'Simulation worker stopped.');
      setStatus(checkpointRef.current ? 'paused' : 'ready');
      finish();
    };
    worker.postMessage({ dataset, checkpoint: resuming ? checkpointRef.current : null });
  }
  function pause() {
    generationRef.current++;
    workerRef.current?.terminate();
    workerRef.current = null;
    setStatus(checkpointRef.current ? 'paused' : 'ready');
    if (!checkpointRef.current) setError('Stopped before the first checkpoint. Restart the run.');
  }
  const readyToRun = Boolean(dataset?.decisions?.length);
  const fileLabel = dataset ? 'Imported historical exact-option data · user-supplied provenance' : 'Awaiting verified historical input';
  const savedStages = result?.stages || {};
  const provenance = result?.decision_provenance;
  const signalOnly = result?.evaluation_mode === 'SIGNAL_ONLY' || Boolean(result && Object.values(savedStages).every(stage => stage.evaluation_mode === 'SIGNAL_ONLY'));
  const estimated = dataset?.evaluation_mode === 'CANDLE_ESTIMATE' || result?.evaluation_mode === 'CANDLE_ESTIMATED';
  const discoveryOnly = estimated && dataset?.decision_provenance?.variants?.length === 1 && dataset.decision_provenance.variants[0]?.id === 'baseline';
  const anyNonExecutable = Boolean(result && Object.values(savedStages).some(stage => stage.evaluation_mode !== 'QUOTE_BASED'));
  const sessions = [...new Set((dataset?.spot || []).map(bar => bar.timestamp?.slice(0, 10)).filter(Boolean))];
  const progressPct = progress?.total ? Math.min(100, (progress.completed / progress.total) * 100) : status === 'complete' ? 100 : 0;

  return (
    <div className="min-h-screen bg-app text-ink">
      <header className="bg-[#f4f6fa] border-b border-slate-800 sticky top-0 z-30">
        <div className="max-w-[1440px] mx-auto px-3 sm:px-5 py-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-8 h-8 rounded-lg bg-gradient-to-tr from-cyan-600 via-blue-600 to-indigo-600 text-white grid place-items-center shadow-glow-cyan shrink-0"><Sparkles size={16} /></div>
            <div><div className="flex gap-2 items-center flex-wrap"><span className="font-black uppercase text-sm tracking-wider text-ink">The TradeLab</span><span className="rounded bg-cyan-950 border border-cyan-800 px-1.5 py-0.5 text-[10px] uppercase text-cyan-600 font-bold tracking-widest">Research</span></div><p className="text-[10px] text-slate-400">Isolated historical backtesting</p></div>
          </div>
          <a href="/" className={secondaryButton}><ArrowLeft size={14} /> Back to live terminal</a>
        </div>
      </header>
      <main className="max-w-[1440px] mx-auto px-3 sm:px-5 py-4 sm:py-6 space-y-4">
        <section className={panel + ' p-4 sm:p-6'}>
          <div className="flex flex-wrap justify-between items-start gap-4">
            <div className="min-w-0 max-w-3xl"><div className="flex items-center gap-2 text-xs font-semibold text-cyan-600 uppercase tracking-wide"><FlaskConical size={15} /> NIFTY 50 research</div><h1 className="text-2xl sm:text-3xl font-bold mt-2">Backtesting Lab</h1><p className="mt-2 text-sm text-slate-400">{estimated ? 'Replay the February baseline, compare predeclared March candidates, and evaluate one frozen April holdout.' : 'Replay recorded NIFTY option decisions in chronological order. Explore candidates, freeze a selection and evaluate it against a final untouched holdout.'}</p></div>
            <div className="rounded-full px-3 py-1.5 border border-emerald-800 bg-emerald-950 text-emerald-600 font-semibold text-xs flex items-center gap-1.5"><ShieldCheck size={15} /> Browser-local · No live trading</div>
          </div>
          <div className="mt-4 grid sm:grid-cols-3 gap-2">
            {[['Replay interval', estimated ? '5-minute decisions · 1-minute estimates' : '5-minute completed bars'], ['Research capital', '₹5,000 virtual · ₹2,000 cap'], ['Mode', 'No live orders or API calls']].map(([label, value]) => <div className="bg-slate-950 rounded-lg border border-slate-800 p-3" key={label}><p className="uppercase tracking-wide font-bold text-[10px] text-slate-400">{label}</p><p className="mt-1 text-sm font-semibold text-ink">{value}</p></div>)}
          </div>
        </section>

        {estimated && <EstimatedResearchBanner />}
        <div className="grid gap-4 lg:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]">
          <section className={panel + ' p-4 space-y-4'}>
            <div className="flex items-center gap-2"><FileJson className="text-cyan-600" size={18} /><h2 className="text-sm font-bold">1. Load research data</h2></div>
            <p className="text-xs text-slate-400">Import actual NIFTY spot candles, exact option contracts and recorded point-in-time decisions for 1 Feb – 30 Apr 2026. A configured offline-runner JSON envelope is also supported; this lab recomputes metrics. Files remain in this browser. For large minute datasets, the standalone local runner is recommended to reduce browser memory pressure. No input is truncated.</p>
            <label className="block rounded-xl border-2 border-dashed border-slate-800 bg-slate-950 p-4 text-center cursor-pointer hover:bg-slate-900">
              <Upload size={22} className="text-cyan-600 mx-auto" />
              <span className="block mt-2 text-sm font-semibold">Choose dataset JSON</span>
              <span className="block text-[10px] text-slate-400 mt-1">Strict mode: 50 MiB · Estimated mode: 100 MiB · No network upload</span>
              <input aria-label="Import backtesting dataset JSON" type="file" accept=".json,application/json" className="block w-full max-w-full text-xs mt-3 cursor-pointer" disabled={busy} onChange={upload} />
            </label>
            <div className="rounded-lg border px-3 py-2.5 text-xs bg-cyan-950 border-cyan-800 text-cyan-700">
              <p className="font-bold">{fileLabel}</p>
              {dataset && <><p className="mt-1 break-all">{filename}</p><p className="mt-1 break-words">Source: {dataset.source || 'Not provided'} · Coverage: {sessions[0]} to {sessions[sessions.length - 1]} · {sessions.length} imported sessions · {dataset.spot?.length ?? 0} spot bars · {dataset.contracts?.length ?? 0} exact contracts · {dataset.decisions?.length ?? 0} decisions</p><p className="mt-1">February: {sessions.filter(date => date.startsWith('2026-02')).length} · March: {sessions.filter(date => date.startsWith('2026-03')).length} · April: {sessions.filter(date => date.startsWith('2026-04')).length} sessions. Coverage and uploaded provenance are not independently verified.</p></>}
            </div>
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={() => saveJSON(HISTORICAL_TEMPLATE, 'backtesting-empty-schema-v1.json')} disabled={busy} className={secondaryButton}><Download size={14} /> Download empty template</button>
              <button type="button" onClick={() => saveJSON(CANDLE_ESTIMATE_TEMPLATE, 'backtesting-empty-candle-estimate-v1.json')} disabled={busy} className={secondaryButton}><Download size={14} /> Estimated-mode empty template</button>
            </div>
            <p className="text-[11px] text-amber-700 font-medium">Real historical files only. No demo prices, invented evidence or fake performance results.</p>
            <p className="text-xs text-slate-400">Default: strict quote evidence. The separate estimated candle-price mode requires an explicit CANDLE_ESTIMATE dataset with recorded option minutes; it does not substitute for quote-based results.</p>
            <details className="border-t border-slate-800 pt-3">
              <summary className="cursor-pointer text-xs font-semibold text-cyan-600">Dataset schema & requirements</summary>
              <div className="mt-3 text-[11px] text-slate-400 space-y-2">
                <p><strong>Schema v1:</strong> provenance, source, spot[], contracts[], decisions[]. Historical data must identify its source and actual option contracts, not index-only prices.</p>
                <p><strong>Time:</strong> timestamp in ISO 8601 with +05:30 timezone; each bar is timestamped at its completed 5-minute close. Dates must fall within 1 Feb – 30 Apr 2026, Partial data can be previewed. Comparable evaluation requires the expected exchange sessions and all expected completed 5-minute closes; missing sessions or bars remain visible.</p>
                <p><strong>Contract:</strong> symbol, expiry (YYYY-MM-DD), strike, option_type (CE/PE), lot_size and bars[] with OHLC plus recorded bid/ask and bid_qty/ask_qty for executable evidence. Missing quote/depth is never fabricated. Without quotes the default is signal research only. Explicit estimated mode can calculate hypothetical candle-price scenarios, not executable trade performance.</p>
                <p><strong>Estimated mode (opt-in):</strong> set evaluation_mode to CANDLE_ESTIMATE and minute_volume_unit to contracts_quantity. Each exact contract needs recorded minute_bars tuples [timestamp, open, high, low, close, volume]; timestamp is the completed 1-minute close in IST. Minimum adverse-price adjustment is 1% or one ₹0.05 tick; used minute volume must cover the contract quantity; missing data is not invented. Volume is not displayed liquidity.</p>
                <p><strong>Decision:</strong> timestamp, available_at, variant_id, verdict (BUY CE / BUY PE / NO_TRADE), exact contract symbol, stop_loss, target, optionally research_direction (BUY CE / BUY PE / NO_TRADE, separate from executable verdict), confidence and reasoning. In estimated mode the verdict is the hypothetical proposal; actual_verdict must be NO_TRADE. For February discovery, decision_provenance declares only baseline. After reviewing February, predeclare baseline and improved candidates before March comparison. April evaluates only the frozen selection. No future observations.</p>
              </div>
            </details>
          </section>

          <section className={panel + ' p-4 space-y-4'}>
            <div className="flex items-center gap-2"><BarChart3 size={18} className="text-cyan-600" /><h2 className="text-sm font-bold">2. Run & checkpoint</h2></div>
            <div className="rounded-lg bg-slate-950 border border-slate-800 p-3">
              <p className="text-xs text-slate-400 font-semibold uppercase tracking-wide">Run status</p>
              <p role="status" className="text-sm font-bold mt-1 capitalize">{status === 'complete' ? 'Completed' : status === 'loading' ? 'Validating dataset' : status}</p>
              <div role="progressbar" aria-label="Replay progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(progressPct)} className="mt-2 h-2 rounded-full bg-slate-800 overflow-hidden"><div className="h-full bg-cyan-600 rounded-full transition-all" style={{ width: `${progressPct}%` }} /></div>
              <p className="mt-2 text-xs text-slate-400">{progress ? `${progress.completed}/${progress.total} simulation units` : checkpoint ? 'Checkpoint loaded. Identity is checked on resume.' : 'Progress is checkpointed at completed simulation boundaries.'}</p>
            </div>
            {discoveryOnly && readyToRun && <p className="text-xs text-cyan-700 font-semibold">February baseline-only run. March and April are not run until predeclared follow-up decisions are imported.</p>}
            {dataset && !readyToRun && <p className="text-xs text-amber-700 font-semibold">Market data imported for coverage preview only. No recorded AI decisions; replay remains blocked until they are imported. No simulated trades or performance metrics.</p>}
            {error && <p role="alert" className="p-3 border rounded-lg bg-rose-950 border-rose-800 text-rose-600 text-xs flex gap-2 items-start"><CircleAlert size={15} className="shrink-0" /><span>{error}</span></p>}
            <div className="flex flex-wrap gap-2">
              <button type="button" className={primaryButton} disabled={!readyToRun || busy} onClick={() => run(false)}><Play size={14} /> {checkpoint ? 'Restart replay' : 'Run replay'}</button>
              <button type="button" className={secondaryButton} disabled={status !== 'running'} onClick={pause}><Pause size={14} /> Pause</button>
              <button type="button" className={secondaryButton} disabled={!readyToRun || !checkpoint || busy || status === 'complete'} onClick={() => run(true)}><RefreshCw size={14} /> Resume</button>
            </div>
            <div className="flex flex-wrap gap-2 items-center">
              <button type="button" className={secondaryButton} disabled={!checkpoint} onClick={() => saveJSON(checkpoint, 'backtesting-checkpoint-v1.json')}><Download size={14} /> Save checkpoint</button>
              <label className="text-xs text-slate-400 font-semibold flex items-center gap-2 flex-wrap"><FolderOpen size={15} /> Restore checkpoint<input type="file" accept=".json,application/json" aria-label="Restore backtesting checkpoint JSON" disabled={!readyToRun || busy} onChange={uploadCheckpoint} className="block w-full max-w-full text-xs" /></label>
            </div>
            <p className="text-[11px] text-slate-400">Checkpoints are local downloadable files. Pause retains only the last completed unit. To resume later, load the original dataset, restore its checkpoint and select Resume. No account storage or production database.</p>
            <div className="rounded-lg border border-amber-800/80 bg-amber-950 p-3 text-amber-700">
              <div className="flex gap-1.5 items-center text-xs font-bold"><LockKeyhole size={14} /> AI historical decisions are imported, not generated here</div>
              <p className="mt-1 text-[11px]">For real AI replay use the separate explicitly configured offline runner with bounded quota. No Gemini credentials, API keys, or live agent calls belong in this browser.</p>
            </div>
          </section>
        </div>
        <section>
          <div className="flex items-center justify-between gap-2 flex-wrap mb-3"><div className="flex gap-2 items-center"><Clock3 size={18} className="text-cyan-600" /><h2 className="text-sm font-bold">3. Chronological research stages</h2></div>{result && <button className={secondaryButton} onClick={() => saveJSON(result, 'backtesting-results-v1.json')}><Download size={14} /> Export versioned results</button>}</div>
          {result && <div className="text-xs rounded-lg bg-cyan-950 border border-cyan-800 px-3 py-2 mb-3 text-cyan-700 break-words"><strong>HISTORICAL RESEARCH ONLY</strong> · engine {result.engine_version} · dataset {result.dataset_fingerprint} · {estimated ? 'estimated research selection' : 'selected'} {result.selected_variant || 'None'}</div>}
          {anyNonExecutable && !signalOnly && !estimated && <p className="text-xs rounded-lg bg-amber-950 border border-amber-800 p-3 mb-3 text-amber-700">Some stages lack complete executable quote evidence. Signal-only and observed-subset stages are labelled separately; missing prices are never inferred.</p>}
          {signalOnly && <div role="status" className="rounded-lg border border-amber-800 bg-amber-950 text-amber-700 text-xs font-semibold p-3 mb-3">SIGNAL-ONLY RESEARCH · Historical candles are not executable quotes. No simulated executions, P&amp;L, win rate or selected trading strategy are produced without qualifying quote and size evidence.</div>}
          {provenance && <div className="text-xs rounded-lg bg-slate-950 border border-slate-800 p-3 mb-3 break-words">
            <p><strong>Decision source:</strong> {String(provenance.source || 'Imported recorded decisions').replaceAll('_', ' ')} · <strong>Authenticity:</strong> unverified import</p>
            {provenance.models && <p className="mt-1">Models: Bull {provenance.models.bull || 'Unknown'} · Bear {provenance.models.bear || 'Unknown'} · Judge {provenance.models.judge || 'Unknown'}</p>}
            {provenance.prompt_fingerprint && <p className="mt-1 font-mono text-[10px]">Prompt fingerprint: {provenance.prompt_fingerprint}</p>}
          </div>}
          <div className="grid gap-3 xl:grid-cols-3">{(estimated ? estimatedStageInfo : stageInfo).map(info => <StageCard key={info.id} info={info} stage={savedStages[info.id]} preview={coveragePreview?.[info.id]} selected={result?.selected_variant} signalOnly={signalOnly} />)}</div>
        </section>
        {result && <AuditTable key={result.dataset_fingerprint} result={result} />}
        <section className={panel + ' p-4'}>
          <div className="flex items-center gap-2 text-sm font-bold"><ShieldCheck size={17} className="text-emerald-600" /> Interpretation & assumptions</div>
          <ul className="list-disc list-inside text-xs text-slate-400 space-y-1.5 mt-3">
            <li>Replay is isolated research; it never places trades, writes wallet records, modifies live prompts, or promotes a strategy.</li>
            <li>Strict quote mode requires recorded exact option quotes and displayed size; no inferred prices or missing-data substitution. Without quotes this default mode gives signal analysis only. Estimated candle-price mode is a separate, non-executable research scenario using actual minute evidence and conservative assumptions. Neither mode establishes actual fills.</li>
            <li>All-in position budget and estimated charges are included; later data cannot be used for entry decisions. Results do not guarantee profitability or readiness for live trading.</li>
            {(result?.limitations || []).map((item, i) => <li key={i}>{String(item)}</li>)}
          </ul>
          {result?.config && <details className="text-xs mt-3"><summary className="font-semibold cursor-pointer text-cyan-600">Versioned run configuration</summary><pre className="mt-2 overflow-auto whitespace-pre-wrap break-words bg-slate-950 rounded-lg p-3 text-[11px]">{JSON.stringify(result.config, null, 2)}</pre></details>}
        </section>
      </main>
    </div>
  );
}
