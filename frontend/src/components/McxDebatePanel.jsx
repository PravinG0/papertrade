import React, { useCallback, useEffect, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  Brain,
  CheckCircle2,
  Clock,
  History,
  Loader2,
  Play,
  RefreshCw,
  Scale,
  ShieldAlert,
  TrendingDown,
  TrendingUp,
  X,
} from 'lucide-react';
import api from '../api';
import TradeObservationPanel from './TradeObservationPanel';
import { todayIST } from '../utils/tradeDates';
import { usePageVisible, mcxPollInterval } from '../utils/pollingPolicy';

const dateLabel = (t) =>
  t ? new Date(t).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' }) + ' IST' : '—';
const errorText = (e) =>
  (typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : e?.message) ||
  'MCX request failed. Check connection and backend logs.';
const money = (n) => Number(n || 0).toLocaleString('en-IN', { style: 'currency', currency: 'INR' });
const num = (n) => (n != null && Number.isFinite(Number(n)) ? Number(n).toLocaleString('en-IN', { maximumFractionDigits: 2 }) : '—');
const field = 'rounded-lg border border-slate-200 bg-white text-ink px-2.5 py-1.5 text-xs font-medium w-full';

const FRAME_ORDER = ['1d', '1h', '15m', '5m', '1m'];

function dirBadge(dir) {
  const d = String(dir || 'UNKNOWN').toUpperCase();
  if (d === 'BULLISH') return 'text-[#047857] bg-[#ecfdf5] border-[#a7f3d0]';
  if (d === 'BEARISH') return 'text-[#be123c] bg-[#fff1f2] border-[#fecdd3]';
  if (d === 'NEUTRAL' || d === 'SIDEWAYS') return 'text-[#92400e] bg-[#fffbeb] border-[#fde68a]';
  return 'text-[#475569] bg-[#f8fafc] border-[#e2e8f0]';
}

function MarketMatrixBar({ result }) {
  const snap = result?.market_snapshot || {};
  const dq = snap.data_quality || {};
  const tf5 = snap.timeframes?.['5m'] || {};
  const isOffMarket = dq.mode === 'RECORDED_TEST' || snap.data_status === 'recorded_test';
  const isPartial = dq.mode === 'PARTIAL' || dq.status === 'PARTIAL';

  let statusKey = snap.data_status || 'unknown';
  if (isOffMarket) statusKey = 'recorded_test';
  else if (isPartial) statusKey = 'partial';

  const statusStyles = {
    live: 'bg-[#ecfdf5] text-[#047857] border-[#a7f3d0]',
    cached: 'bg-[#ecfeff] text-[#0e7490] border-[#a5f3fc]',
    recorded_test: 'bg-[#fffbeb] text-[#92400e] border-[#fde68a]',
    partial: 'bg-[#fffbeb] text-[#92400e] border-[#fde68a]',
    unknown: 'bg-[#f1f5f9] text-[#334155] border-[#cbd5e1]',
  };
  const statusLabels = {
    live: 'RECORDED LIVE SNAPSHOT',
    cached: 'RECORDED CACHE SNAPSHOT',
    recorded_test: 'OFF-MARKET RECORDED TEST',
    partial: 'PARTIAL DATA · ANALYSIS ONLY',
    unknown: 'SNAPSHOT',
  };

  return (
    <div className="rounded-xl bg-[#f8fafc] border border-[#e2e8f0] p-3 text-[#0f172a] space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className={`px-2 py-0.5 rounded-md border font-mono text-[10px] font-bold ${statusStyles[statusKey] || statusStyles.unknown}`}>
            {statusLabels[statusKey] || statusLabels.unknown}
          </span>
          {snap.candle_provenance === 'mixed_observed_websocket' && (
            <span className="text-[11px] text-[#92400e] font-semibold">Contains observed WebSocket candles (paper analysis)</span>
          )}
          <span className="px-2 py-0.5 rounded-md border bg-[#eef2f6] text-[#334155] border-[#cbd5e1] font-mono text-[10px] font-bold">
            LAST DEBATE INDICATORS
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-[11px] font-mono text-[#475569]">
          {dq.recorded_as_of && <span>Recorded as of: {dateLabel(dq.recorded_as_of)}</span>}
          <span>Snapshot: {dateLabel(result?.timestamp)}</span>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-4 text-xs font-mono text-[#334155] pt-1.5 border-t border-[#e2e8f0]">
        <span>FUTURES <strong className="text-[#0f172a]">₹{num(snap.spot_price)}</strong></span>
        <span>EMA 20/50 <strong className="text-[#0e7490]">{num(tf5.ema20)} / {num(tf5.ema50)}</strong></span>
        <span>{snap.session_reference || 'VWAP'} <strong className="text-[#4338ca]">₹{num(snap.vwap)}</strong></span>
        <span>RSI (14) <strong className="text-[#047857]">{num(tf5.rsi14)}</strong></span>
        <span>SUPERTREND <strong className="text-[#b45309]">{snap.supertrend_direction || tf5.supertrend || '—'}</strong></span>
        <span>REGIME <strong className="text-[#0f172a]">{snap.market_regime || 'UNKNOWN'}</strong></span>
      </div>
    </div>
  );
}

function DebateResult({ result }) {
  if (!result) {
    return (
      <div className="rounded-xl border border-dashed border-[#cbd5e1] bg-[#f8fafc] p-6 text-center text-sm text-[#475569]">
        No completed MCX debate yet. Click <strong>Run AI Debate</strong> or start <strong>Auto-Debate</strong> to evaluate {`CRUDEOIL`}.
      </div>
    );
  }

  const dq = result.market_snapshot?.data_quality || {};
  const frames = result.market_snapshot?.timeframes || {};
  const orderedFrames = [
    ...FRAME_ORDER.filter((f) => frames[f]),
    ...Object.keys(frames).filter((f) => !FRAME_ORDER.includes(f)),
  ];
  const reasons = [
    ...(result.quantitative_validation?.reasons || []),
    ...(result.option_validation?.reasons || []),
    ...(result.rechecked_direction?.reasons || []),
  ];
  const verdict = String(result.verdict || result.judge?.verdict || 'NO_TRADE').toUpperCase();
  const verdictStyle =
    verdict === 'BUY CE'
      ? 'bg-emerald-600 text-white'
      : verdict === 'BUY PE'
        ? 'bg-rose-600 text-white'
        : 'bg-slate-700 text-white';

  return (
    <div className="space-y-3">
      {dq.analysis_only && (
        <div role="status" className="rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
          <div className="flex items-center gap-2 font-bold">
            <ShieldAlert className="w-4 h-4 shrink-0 text-amber-700" />
            <span>
              {dq.mode === 'RECORDED_TEST'
                ? 'OFF-MARKET TEST / ANALYSIS ONLY — Execution permanently blocked'
                : 'PARTIAL DATA / ANALYSIS ONLY — Execution permanently blocked'}
            </span>
          </div>
          {dq.recorded_as_of && (
            <p className="text-xs mt-1 text-amber-800">
              Recorded as of {dateLabel(dq.recorded_as_of)}. Not a live quote.
            </p>
          )}
          {Array.isArray(dq.warnings) && dq.warnings.length > 0 && (
            <ul className="mt-1.5 list-disc pl-5 text-xs text-amber-900 space-y-0.5">
              {dq.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      {result.timings && (
        <details className="rounded-xl border border-[#e2e8f0] bg-[#f8fafc] p-3 text-xs text-ink">
          <summary className="cursor-pointer font-semibold text-ink">Debate execution timings</summary>
          <div className="mt-2 grid grid-cols-2 sm:grid-cols-4 gap-2">
            {Object.entries(result.timings)
              .filter(([, v]) => Number.isFinite(v))
              .map(([k, v]) => (
                <div key={k} className="border border-[#e2e8f0] bg-white rounded-lg p-2">
                  <div className="text-[#475569] capitalize">{k.replace(/_sec$/, '').replaceAll('_', ' ')}</div>
                  <strong className="text-ink font-mono">{v.toFixed(2)}s</strong>
                </div>
              ))}
          </div>
          <p className="mt-2 text-[#475569]">Parallel and nested stages may overlap; timings exclude ledger persistence.</p>
        </details>
      )}

      <MarketMatrixBar result={result} />

      {result.market_snapshot?.small_capital_affordability && (() => {
        const affordability = result.market_snapshot.small_capital_affordability;
        const contracts = Array.isArray(affordability.contracts) ? affordability.contracts : [];
        return (
          <div className="rounded-xl border border-slate-200 bg-white p-3 space-y-2 text-xs text-ink">
            <h4 className="font-bold text-sm">MCX evidence &amp; ₹5,000 paper budget</h4>
            <p>Judge research direction: <strong>{result.judge?.research_direction || '—'}</strong> · Final execution verdict: <strong>{verdict}</strong></p>
            <p className="font-semibold text-amber-800">{affordability.profile_execution_available ? "₹5,000 MCX paper profile active; final quote/data and risk validation still required." : "₹5,000 MCX paper execution not yet verified for this snapshot."}</p>
            {affordability.note && <p>{affordability.note}</p>}
            {contracts.length === 0 ? <p>No validated affordable MCX contracts in this snapshot.</p> : (
              <div className="space-y-1">
                <p className="font-bold">Observed affordable contracts (one lot + estimated fees)</p>
                {contracts.map((c, i) => <p key={c.symbol || i}>{c.symbol || c.strike} · {c.option_type} · Expiry {c.expiry || '—'} · Lot {c.lot_size ?? '—'} · Estimated cost {c.estimated_total_cost == null ? '—' : money(c.estimated_total_cost)}</p>)}
              </div>
            )}
          </div>
        );
      })()}

      {/* Quantitative Validation & 5-Timeframe Cards (matches NIFTY 50) */}
      <div className="rounded-xl border border-slate-200 bg-white p-3 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs font-bold text-ink">
            {result.quantitative_validation?.eligible ? (
              <CheckCircle2 className="w-4 h-4 text-emerald-600" />
            ) : (
              <AlertTriangle className="w-4 h-4 text-amber-600" />
            )}
            <span>
              Quantitative validation · {result.quantitative_validation?.eligible ? 'Direction passed' : 'NO TRADE / blocked'}
            </span>
          </div>
          <span className="text-xs text-slate-600 font-mono">
            {result.future} · {result.expiry} · Regime: <strong>{result.market_snapshot?.market_regime || 'UNKNOWN'}</strong>
          </span>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-5 gap-2">
          {orderedFrames.map((frame) => {
            const v = frames[frame] || {};
            return (
              <div key={frame} className={`rounded-lg border p-2.5 text-xs ${dirBadge(v.direction)}`}>
                <div className="font-mono font-bold uppercase">{frame}</div>
                <div className="font-bold mt-0.5">{v.direction || 'UNKNOWN'}</div>
                <div className="text-[11px] opacity-85 mt-0.5">{v.count || 0} bars</div>
              </div>
            );
          })}
        </div>

        {reasons.length > 0 && (
          <ul className="list-disc pl-5 text-xs text-amber-800 space-y-0.5">
            {reasons.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        )}
      </div>

      {/* Conviction Tug-of-War Bar (matches NIFTY 50) */}
      {(() => {
        const bullScore = Number(result.bull?.confidence || 0);
        const bearScore = Number(result.bear?.confidence || 0);
        const totalScore = Math.max(1, bullScore + bearScore);
        const bullPct = Math.round((bullScore / totalScore) * 100);
        const bearPct = 100 - bullPct;
        const diff = bullScore - bearScore;
        const edgeText =
          diff >= 1.5
            ? `Bull Dominance (+${diff.toFixed(1)} pts)`
            : diff <= -1.5
              ? `Bear Dominance (+${Math.abs(diff).toFixed(1)} pts)`
              : 'Balanced Conviction';
        const edgeColor =
          diff >= 1.5 ? 'text-[#047857]' : diff <= -1.5 ? 'text-[#be123c]' : 'text-[#b45309]';
        return (
          <div className="bg-white border border-[#e2e8f0] rounded-2xl p-4 sm:p-5 shadow-sm space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <div className="w-8 h-8 rounded-lg bg-[#eef2ff] border border-[#c7d2fe] flex items-center justify-center text-[#4338ca]">
                  <Scale className="w-4 h-4" />
                </div>
                <div>
                  <h3 className="text-xs sm:text-sm font-bold text-[#0f172a] tracking-wide">
                    Conviction Tug-of-War
                  </h3>
                  <p className="text-[11px] text-[#475569]">
                    Adversarial conviction balance between Bull &amp; Bear quantitative models
                  </p>
                </div>
              </div>
              <span className={`text-xs font-bold font-mono px-2.5 py-1 rounded-md bg-[#f8fafc] border border-[#e2e8f0] ${edgeColor}`}>
                {edgeText}
              </span>
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs font-mono font-bold tabular-nums">
                <div className="flex items-center gap-1.5 text-[#047857]">
                  <span>🐂 Bull Agent</span>
                  <span className="px-1.5 py-0.5 rounded bg-[#ecfdf5] border border-[#a7f3d0] text-[11px]">
                    {bullScore.toFixed(1)}/10 ({bullPct}%)
                  </span>
                </div>
                <div className="flex items-center gap-1.5 text-[#be123c]">
                  <span className="px-1.5 py-0.5 rounded bg-[#fff1f2] border border-[#fecdd3] text-[11px]">
                    ({bearPct}%) {bearScore.toFixed(1)}/10
                  </span>
                  <span>Bear Agent 🐻</span>
                </div>
              </div>
              <div className="relative h-3.5 bg-[#f1f5f9] rounded-full overflow-hidden p-0.5 border border-[#e2e8f0] flex shadow-inner">
                <div
                  className="h-full bg-gradient-to-r from-emerald-600 to-emerald-400 rounded-l-full transition-all duration-700 ease-out"
                  style={{ width: `${bullPct}%` }}
                />
                <div className="w-1 h-full bg-white shadow-sm z-10 -ml-0.5" />
                <div
                  className="h-full bg-gradient-to-l from-rose-600 to-rose-400 rounded-r-full transition-all duration-700 ease-out"
                  style={{ width: `${bearPct}%` }}
                />
              </div>
            </div>
          </div>
        );
      })()}

      {/* Three-Column Arena Grid (Bull | Bear | Judge & Risk Manager — matches NIFTY 50) */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {['bull', 'bear'].map((role) => {
          const agent = result[role] || {};
          const isBull = role === 'bull';
          const src = String(agent.analysis_source || '').toLowerCase();
          const isGemini = src === 'gemini';
          return (
            <article
              key={role}
              className="bg-white border border-[#e2e8f0] rounded-2xl overflow-hidden shadow-sm flex flex-col justify-between"
            >
              <div>
                <div className={`h-1.5 bg-gradient-to-r ${isBull ? 'from-emerald-500 to-teal-400' : 'from-rose-500 to-pink-500'}`} />
                <div className="p-4 sm:p-5 space-y-3.5">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="text-2xl">{isBull ? '🐂' : '🐻'}</span>
                      <div>
                        <div className="flex items-center gap-1.5">
                          <h3 className="font-bold text-[#0f172a] text-sm sm:text-base">
                            {isBull ? 'Bull Agent' : 'Bear Agent'}
                          </h3>
                          {agent.analysis_source && (
                            <span
                              className={`px-1.5 py-0.5 rounded font-mono text-[10px] font-bold uppercase ${
                                isGemini
                                  ? 'bg-[#eef2ff] text-[#4338ca] border border-[#c7d2fe]'
                                  : 'bg-[#fffbeb] text-[#92400e] border border-[#fde68a]'
                              }`}
                            >
                              {isGemini ? 'GEMINI AI' : agent.analysis_source}
                            </span>
                          )}
                        </div>
                        <p className={`text-[11px] font-medium ${isBull ? 'text-[#047857]' : 'text-[#be123c]'}`}>
                          {isBull ? 'CE Call Option Strategist' : 'PE Put Option Strategist'}
                        </p>
                      </div>
                    </div>
                    <span
                      className={`px-2.5 py-1 rounded-lg border font-mono font-bold text-xs ${
                        isBull
                          ? 'bg-[#ecfdf5] border-[#a7f3d0] text-[#047857]'
                          : 'bg-[#fff1f2] border-[#fecdd3] text-[#be123c]'
                      }`}
                    >
                      {agent.confidence ?? 0}/10
                    </span>
                  </div>

                  <div
                    className={`p-3 rounded-xl bg-[#f8fafc] border border-[#e2e8f0] text-xs text-[#0f172a] italic leading-relaxed border-l-2 ${
                      isBull ? 'border-l-emerald-500' : 'border-l-rose-500'
                    }`}
                  >
                    &ldquo;{agent.thesis || 'No thesis recorded.'}&rdquo;
                  </div>

                  <div className="flex items-center justify-between p-2.5 rounded-xl bg-[#f8fafc] border border-[#e2e8f0]">
                    <div>
                      <span className="text-[10px] text-[#475569] uppercase font-semibold">Advocated Strike</span>
                      <div className={`font-mono font-bold text-xs ${isBull ? 'text-[#047857]' : 'text-[#be123c]'}`}>
                        {agent.strike ? `${Math.round(agent.strike)} ${isBull ? 'CE' : 'PE'}` : isBull ? 'ATM CE' : 'ATM PE'}
                      </div>
                    </div>
                    <span className="text-[10px] font-mono text-[#475569]">{result.future || 'CRUDEOIL'}</span>
                  </div>

                  <ul className="list-disc pl-5 text-xs space-y-1 text-[#334155]">
                    {(agent.arguments || []).map((v, i) => (
                      <li key={i}>{v}</li>
                    ))}
                  </ul>
                </div>
              </div>
            </article>
          );
        })}

        {/* ── JUDGE & RISK MANAGER CARD ── */}
        <article className="bg-white border border-[#e2e8f0] rounded-2xl overflow-hidden shadow-sm flex flex-col justify-between">
          <div>
            <div className="h-1.5 bg-gradient-to-r from-amber-500 to-indigo-500" />
            <div className="p-4 sm:p-5 space-y-3.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <div className="w-8 h-8 rounded-lg bg-[#fffbeb] border border-[#fde68a] flex items-center justify-center text-[#b45309]">
                    <Scale className="w-4 h-4" />
                  </div>
                  <div>
                    <div className="flex items-center gap-1.5">
                      <h3 className="font-bold text-[#0f172a] text-sm sm:text-base">Judge &amp; Risk Manager</h3>
                      {result.judge?.analysis_source && (
                        <span
                          className={`px-1.5 py-0.5 rounded font-mono text-[10px] font-bold uppercase ${
                            String(result.judge.analysis_source).toLowerCase() === 'gemini'
                              ? 'bg-[#eef2ff] text-[#4338ca] border border-[#c7d2fe]'
                              : 'bg-[#fffbeb] text-[#92400e] border border-[#fde68a]'
                          }`}
                        >
                          {String(result.judge.analysis_source).toLowerCase() === 'gemini' ? 'GEMINI AI' : result.judge.analysis_source}
                        </span>
                      )}
                    </div>
                    <p className="text-[11px] text-[#475569] font-medium">Chief Risk Officer Final Verdict</p>
                  </div>
                </div>
              </div>

              <div className="rounded-xl border border-[#e2e8f0] bg-[#f8fafc] p-3 text-center">
                <span className={`inline-block px-3 py-1 rounded-full text-sm font-bold ${verdictStyle}`}>
                  {verdict.replace('_', ' ')}
                </span>
                <div className="text-xs text-[#475569] mt-1 font-semibold">
                  {result.judge?.confidence ?? '—'}/10 conviction
                </div>
              </div>

              <div className="p-3 rounded-xl bg-[#fffbeb] border border-[#fde68a] text-xs text-[#0f172a] space-y-1">
                <div className="text-[10px] font-bold uppercase tracking-wide text-[#92400e]">CRO Decision Rationale</div>
                <p className="leading-relaxed">{result.judge?.reasoning || 'No reasoning recorded.'}</p>
              </div>

              <div className="grid grid-cols-2 gap-2 text-xs font-mono">
                <div className="rounded-lg border border-[#e2e8f0] bg-[#f8fafc] p-2">
                  <div className="text-[10px] text-[#475569]">Strike</div>
                  <strong className="text-[#0f172a]">{result.recommended_strike || '—'}</strong>
                </div>
                <div className="rounded-lg border border-[#e2e8f0] bg-[#f8fafc] p-2">
                  <div className="text-[10px] text-[#475569]">Proposed Entry</div>
                  <strong className="text-[#0f172a]">{money(result.judge?.entry_price)}</strong>
                </div>
                <div className="rounded-lg border border-[#e2e8f0] bg-[#f8fafc] p-2">
                  <div className="text-[10px] text-[#475569]">Stop Loss</div>
                  <strong className="text-[#be123c]">{money(result.judge?.stop_loss)}</strong>
                </div>
                <div className="rounded-lg border border-[#e2e8f0] bg-[#f8fafc] p-2">
                  <div className="text-[10px] text-[#475569]">Target</div>
                  <strong className="text-[#047857]">{money(result.judge?.target)}</strong>
                </div>
              </div>

              <div className="text-xs text-[#475569] border-t border-[#e2e8f0] pt-2">
                Execution: <strong className="text-[#0f172a]">{result.execution?.status || 'NOT_EXECUTED'}</strong>{' '}
                {result.execution?.reason || ''}
              </div>
            </div>
          </div>
        </article>
      </div>

      {/* MCX Adaptive Learning Memory */}
      <details className="border border-slate-200 bg-white rounded-xl p-3 text-ink">
        <summary className="font-semibold text-sm cursor-pointer text-ink">MCX Adaptive Learning Memory</summary>
        <p className="text-xs mt-1 text-slate-600">Measured closed outcomes; research outcomes are hypothetical.</p>
        {Object.entries(result.memory || {}).map(([name, windows]) => (
          <div key={name} className="mt-3">
            <h4 className="font-semibold text-xs uppercase tracking-wide text-slate-700">{name.replaceAll('_', ' ')}</h4>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 mt-1">
              {Object.entries(windows).map(([key, m]) => (
                <div className="border border-slate-200 rounded-lg p-2 text-xs text-ink" key={key}>
                  <div className="text-slate-600">{key.replaceAll('_', ' ')}</div>
                  <strong>{m.sample_size} trades · {m.wins} wins</strong>
                  <div className="font-mono">{money(m.net_pnl)}</div>
                </div>
              ))}
            </div>
          </div>
        ))}
      </details>
    </div>
  );
}

export default function McxDebatePanel({ future, expiry, marketOpen = false, resetBlocked = false, onWalletProfileChange }) {
  const pageVisible = usePageVisible();
  const [status, setStatus] = useState(null);
  const [interval, setIntervalValue] = useState(10);
  const [lots, setLots] = useState(1);
  const [cap, setCap] = useState(5);
  const [auto, setAuto] = useState(false);
  const [resetConfirmed, setResetConfirmed] = useState(false);
  const [clearHistory, setClearHistory] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const [manual, setManual] = useState(null);
  const [countdown, setCountdown] = useState('—');
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyList, setHistoryList] = useState([]);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [selectedArchived, setSelectedArchived] = useState(null);

  const loadHistory = useCallback(async () => {
    try {
      const r = await api.get('/mcx/debate/history', { params: { limit: 25, offset: 0 } });
      setHistoryList(r.data?.debates || []);
      setHistoryTotal(r.data?.total || 0);
    } catch {
      /* ignore */
    }
  }, []);

  useEffect(() => {
    loadHistory();
  }, [loadHistory]);

  useEffect(() => {
    if (!pageVisible) return;
    let alive = true;
    let timer;
    async function poll() {
      try {
        const r = await api.get('/mcx/debate/status', { timeout: 35000 });
        if (alive) {
          setStatus(r.data);
          setErr((prev) => (prev && prev.includes('timeout') ? '' : prev));
        }
      } catch (e) {
        if (alive && !busy) setErr(errorText(e));
      } finally {
        if (alive) timer = setTimeout(poll, mcxPollInterval(true,marketOpen,false,'debate'));
      }
    }
    poll();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [busy, pageVisible, marketOpen]);

  useEffect(() => {
    if (status) {
      setIntervalValue(status.interval);
      setLots(status.lots);
      setCap(status.max_trades);
      setAuto(status.auto_execute);
    }
  }, [status?.generation]);

  useEffect(() => {
    const tick = () => {
      if (!status?.enabled || !status?.next_run) {
        setCountdown('—');
        return;
      }
      const diff = Math.max(0, Math.floor((new Date(status.next_run).getTime() - Date.now()) / 1000));
      const m = String(Math.floor(diff / 60)).padStart(2, '0');
      const s = String(diff % 60).padStart(2, '0');
      setCountdown(`${m}:${s}`);
    };
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [status?.enabled, status?.next_run]);

  const profileActive = status?.wallet_profile?.id === 'small_capital_5000';
  const exactMapping = (status?.verified_mapping_pairs || []).some(p => p.future === future && p.expiry === expiry);
  const expiryEligible = Boolean(expiry && expiry > todayIST());
  const canAuto = Boolean(profileActive && status?.operator_verification && status?.calendar_valid !== false && exactMapping && expiryEligible);
  const leaseActive = status?.lease_until && new Date(status.lease_until).getTime() > Date.now();
  const canReset = Boolean(status && !profileActive && !status.enabled && !status.auto_execute &&
    !leaseActive && status.open_position_count === 0 && !resetBlocked && resetConfirmed);

  async function activateWallet() {
    if (!canReset || busy) return;
    setBusy(true);
    setErr('');
    try {
      const r = await api.post('/mcx/debate/config', {
        wallet_profile: 'small_capital_5000', clear_closed_trade_history: clearHistory,
        enabled: false, auto_execute: false,
      });
      setStatus(r.data);
      setResetConfirmed(false);
      setClearHistory(false);
      await onWalletProfileChange?.();
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  async function configure(enabled) {
    if (enabled && auto && !canAuto) { setErr('Select the exact operator-verified MCX future and option expiry before enabling automatic execution.'); return; }
    setBusy(true);
    setErr('');
    try {
      const r = await api.post(
        '/mcx/debate/config',
        enabled ? { enabled, auto_execute: auto, interval, lots, max_trades: cap, future, expiry } : { enabled: false, auto_execute: false },
      );
      setStatus(r.data);
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  async function run() {
    setBusy(true);
    setErr('');
    setSelectedArchived(null);
    try {
      const r = await api.post('/mcx/debate/run', null, { params: { future, expiry }, timeout: 180000 });
      setManual(r.data);
      await loadHistory();
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  const latestResult =
    manual && (!status?.last_debate || manual.timestamp >= status.last_debate.timestamp)
      ? manual
      : status?.last_debate;
  const displayed = selectedArchived || latestResult;

  return (
    <div className="space-y-4 text-ink">
      <section className="rounded-2xl border border-slate-200 bg-white p-4 space-y-2 text-sm">
        <h3 className="font-bold">₹5,000 MCX Paper Wallet</h3>
        <p className="text-xs text-slate-600">MCX-only. One exact broker lot, maximum ₹1,500 position cost including estimated charges; one open position and ₹700 projected risk per trade. No daily entry or loss cap for the continuous paper test; virtual cash may become negative. Simulated only; stops do not guarantee the maximum loss.</p>
        {profileActive ? <p className="text-emerald-700 font-medium">₹5,000 profile active. {status.wallet_profile.closed_history_cleared ? 'Old closed MCX paper trade history cleared.' : 'Historic closed trades retained.'}</p> : status && (
          <div className="space-y-2">
            <p>One-time activation changes only this signed-in MCX paper wallet. Current closed MCX paper trades: {status.closed_trade_count}. NIFTY, MCX candle data, debate history and research ledgers are unchanged.</p>
            <label className="flex items-start gap-2 text-xs">
              <input type="checkbox" checked={resetConfirmed} onChange={e => setResetConfirmed(e.target.checked)} />
              I confirm changing this MCX paper wallet to ₹5,000 virtual starting capital.
            </label>
            <label className="flex items-start gap-2 text-xs">
              <input type="checkbox" checked={clearHistory} onChange={e => setClearHistory(e.target.checked)} />
              Also permanently clear only my old closed MCX primary paper trade history.
            </label>
            {(status.open_position_count > 0 || status.enabled || status.auto_execute || leaseActive || resetBlocked) &&
              <p role="alert" className="text-amber-800 text-xs">Stop scheduling, resolve open positions and pending orders, and wait for any active debate to finish before activation.</p>}
            <button type="button" onClick={activateWallet} disabled={!canReset || busy} className="px-3 py-2 rounded-xl bg-cyan-700 text-white font-bold text-xs disabled:opacity-50">
              {clearHistory ? 'Activate ₹5,000 & clear old closed MCX trades' : 'Activate ₹5,000 & retain history'}
            </button>
          </div>
        )}
        {profileActive && !canAuto && <p className="text-amber-800 text-xs">Auto-execution blocked until the selected future and unexpired option series are exactly mapped, commodity specifications and calendar are verified, and paper-only operator verification is available.</p>}
      </section>

      {/* Auto-Debate Control Strip (matches NIFTY 50) */}
      <section className="bg-white border border-slate-200 rounded-2xl p-3 sm:p-4 shadow-sm space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={busy || (!status?.enabled && (!future || !expiry || (auto && !canAuto)))}
              onClick={() => configure(!status?.enabled)}
              className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-xl text-xs font-bold border transition ${
                status?.enabled
                  ? 'bg-emerald-700 text-white border-emerald-700'
                  : 'bg-[#eef1f6] text-[#0f172a] border-[#cbd5e1] hover:bg-[#e2e8f0]'
              } disabled:opacity-50`}
            >
              <span className={`w-2 h-2 rounded-full ${status?.enabled ? 'bg-emerald-300 animate-pulse' : 'bg-[#64748b]'}`} />
              Auto-Debate: {status?.enabled ? 'ON' : 'OFF'}
            </button>

            <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-xl text-xs font-semibold bg-[#f1f5f9] text-[#334155] border border-[#e2e8f0]">
              <Activity className="w-3.5 h-3.5 text-cyan-700" />
              {status?.enabled ? 'Active Schedule' : 'Standby'} · {status?.session_active ? 'MARKET OPEN' : 'MARKET CLOSED'}
            </span>

            {status?.enabled && (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-xl text-xs font-mono font-semibold bg-[#ecfeff] text-[#0e7490] border border-[#a5f3fc]">
                <Clock className="w-3.5 h-3.5" />
                Next run in: {countdown}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <label className="inline-flex items-center gap-1.5 text-xs font-medium text-ink">
              <input type="checkbox" checked={auto} disabled={!canAuto && !auto} onChange={(e) => setAuto(e.target.checked)} />
              Auto-Execute Judge Paper Trades
              {!canAuto && (
                <span className="px-1.5 py-0.5 rounded bg-[#fef3c7] text-[#92400e] text-[10px] font-bold">Disabled</span>
              )}
            </label>

            <label className="inline-flex items-center gap-1.5 text-xs font-medium text-[#334155]" title="MCX scheduler runs during verified MCX market hours only">
              <input type="checkbox" checked readOnly disabled />
              Market hours only
            </label>

            <span className="px-2.5 py-1 rounded-xl bg-[#eef2ff] text-[#3730a3] border border-[#c7d2fe] text-xs font-bold">
              Debates Run: {historyTotal}
            </span>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-2 border-t border-slate-100 items-end">
          <label className="text-[11px] font-semibold text-slate-700">
            Interval
            <select className={field} value={interval} onChange={(e) => setIntervalValue(Number(e.target.value))}>
              {[3, 5, 10, 15, 30].map((v) => (
                <option key={v} value={v}>{v}m</option>
              ))}
            </select>
          </label>
          <label className="text-[11px] font-semibold text-slate-700">
            Lots
            <input className={field} type="number" min="1" max={profileActive ? "1" : "20"} disabled={profileActive} value={lots} onChange={(e) => setLots(Number(e.target.value))} />
          </label>
          <label className="text-[11px] font-semibold text-slate-700">
            Daily Trade Cap
            {profileActive ? <p className="py-2 text-slate-700">Unlimited (paper)</p> : <input className={field} type="number" min="0" max="100" value={cap} onChange={(e) => setCap(Number(e.target.value))} />}
          </label>
          <div className="flex gap-2">
            {status?.enabled && (
              <button
                type="button"
                disabled={busy || !future || !expiry || (auto && !canAuto)}
                onClick={() => configure(true)}
                className="px-3 py-1.5 rounded-lg bg-cyan-700 text-white text-xs font-semibold disabled:opacity-50"
              >
                Update
              </button>
            )}
            {status?.enabled && (
              <button
                type="button"
                disabled={busy}
                onClick={() => configure(false)}
                className="px-3 py-1.5 rounded-lg bg-rose-700 text-white text-xs font-semibold disabled:opacity-50"
              >
                Stop
              </button>
            )}
          </div>
        </div>

        <div className="rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs space-y-1">
          <p className="font-semibold">Scheduled MCX expiry rollover</p>
          <p>On the selected option expiry day, the scheduler rolls to the next exact operator-verified listed option/future pair if available. Manual selections stay unchanged; paper-wallet risk limits remain in force.</p>
          {status?.last_rollover && <p className="text-emerald-700">Last rollover: {status.last_rollover.from?.future} / {status.last_rollover.from?.expiry} → {status.last_rollover.to?.future} / {status.last_rollover.to?.expiry} · {dateLabel(status.last_rollover.timestamp)}</p>}
          {status?.rollover_wait_reason && <p role="alert" className="text-amber-800 font-semibold">{status.rollover_wait_reason} Your schedule preference is retained; no trade is forced.</p>}
          {status?.last_rollover && status?.enabled && (future !== status.future || expiry !== status.expiry) && <p className="text-amber-800">The scheduled pair has changed. Select it in the contract controls before updating the schedule; manual selection is independent.</p>}
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
          <span>
            Contract: <strong className="text-ink">{status?.future || future || '—'}</strong> · Expiry:{' '}
            <strong className="text-ink">{status?.expiry || expiry || '—'}</strong> · Shadow:{' '}
            <strong>{status?.shadow_enabled ? 'ON' : 'OFF'}</strong>
          </span>
          {(err || status?.last_error) && (
            <span className="text-rose-700 font-medium">{err || status?.last_error}</span>
          )}
        </div>
      </section>

      {/* AI DEBATE STUDIO Header Card (matches NIFTY 50) */}
      <section className="bg-white border border-slate-200 rounded-2xl p-4 space-y-4 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-indigo-600 to-purple-600 flex items-center justify-center text-white shadow-sm">
              <Brain className="w-5 h-5" />
            </div>
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="font-bold text-base text-ink">AI DEBATE STUDIO</h2>
                <span className="px-2 py-0.5 rounded bg-indigo-50 text-indigo-700 border border-indigo-200 font-mono text-[10px] font-bold">
                  GEMINI 3-AGENT SYSTEM
                </span>
              </div>
              <p className="text-xs text-slate-600">
                Adversarial quantitative deliberation: Bull vs Bear judged by Institutional CRO (MCX Crude Oil)
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <span className="px-3 py-1.5 rounded-xl bg-cyan-700 text-white text-xs font-bold">
              CRUDEOIL
            </span>
            <button
              type="button"
              onClick={() => setHistoryOpen((v) => !v)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-[#cbd5e1] bg-white hover:bg-[#f1f5f9] text-xs font-semibold text-ink"
            >
              <History className="w-3.5 h-3.5" />
              History ({historyTotal})
            </button>
            <button
              type="button"
              disabled={busy || !future || !expiry}
              onClick={run}
              className="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-gradient-to-r from-indigo-600 to-purple-600 text-white text-xs font-bold shadow-sm hover:opacity-95 disabled:opacity-50"
            >
              {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
              {busy ? 'Agents deliberating…' : 'Run AI Debate'}
            </button>
          </div>
        </div>

        {err && (
          <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 p-3 flex items-center justify-between gap-2 text-xs text-rose-800">
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0 text-rose-600" />
              <span>{err}</span>
            </div>
            <button
              type="button"
              onClick={run}
              disabled={busy}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-rose-700 text-white font-semibold"
            >
              <RefreshCw className="w-3 h-3" /> Retry
            </button>
          </div>
        )}

        {historyOpen && (
          <div className="rounded-xl border border-[#e2e8f0] bg-[#f8fafc] p-3 space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-bold text-ink">Recent MCX Debates ({historyTotal})</span>
              <button type="button" onClick={() => setHistoryOpen(false)} className="text-slate-600 hover:text-ink">
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="max-h-56 overflow-y-auto space-y-1.5">
              {historyList.map((d) => (
                <button
                  key={d.id}
                  type="button"
                  onClick={() => {
                    setSelectedArchived(d);
                    setHistoryOpen(false);
                  }}
                  className="w-full text-left rounded-lg border border-slate-200 bg-white hover:bg-indigo-50/40 px-3 py-2 text-xs flex items-center justify-between gap-2"
                >
                  <span className="font-medium text-ink">{dateLabel(d.timestamp)} · {d.future}</span>
                  <span className="font-mono font-bold text-indigo-700">{d.verdict}</span>
                </button>
              ))}
              {!historyList.length && <p className="text-xs text-slate-600">No archived MCX debates yet.</p>}
            </div>
          </div>
        )}

        {selectedArchived && (
          <div className="flex items-center justify-between rounded-lg bg-amber-50 border border-amber-200 px-3 py-2 text-xs text-amber-900">
            <span>Viewing archived MCX debate from {dateLabel(selectedArchived.timestamp)}</span>
            <button
              type="button"
              onClick={() => setSelectedArchived(null)}
              className="font-bold underline"
            >
              Back to latest
            </button>
          </div>
        )}

        <DebateResult result={displayed} />
      </section>
    </div>
  );
}

export function McxHistory({ paper }) {
  const [debates, setDebates] = useState([]);
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [research, setResearch] = useState(null);
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [selected, setSelected] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    Promise.all([
      api.get('/mcx/debate/history', { params: { limit: 20, offset } }),
      api.get('/mcx/research/summary'),
    ])
      .then(([h, r]) => {
        if (active) {
          setDebates(h.data.debates);
          setTotal(h.data.total);
          setResearch(r.data);
        }
      })
      .catch((e) => {
        if (active) setError(errorText(e));
      });
    return () => {
      active = false;
    };
  }, [offset]);

  const day = (t) => {
    if (!t || !Number.isFinite(new Date(t).getTime())) return '';
    const parts = Object.fromEntries(
      new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Kolkata',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
      })
        .formatToParts(new Date(t))
        .map((p) => [p.type, p.value]),
    );
    return `${parts.year}-${parts.month}-${parts.day}`;
  };

  const trades = (paper?.trades || []).filter((t) => {
    const d = day(t.closed_at);
    return (!from || d >= from) && (!to || d <= to);
  });

  return (
    <section className="bg-white border border-slate-200 rounded-2xl p-4 space-y-4 text-ink">
      <h2 className="font-bold text-ink">MCX Trade &amp; Debate History</h2>
      {error && <p role="alert" className="text-rose-700 text-sm">{error}</p>}
      <div className="grid sm:grid-cols-2 gap-2">
        <label className="text-xs font-semibold text-slate-700">
          Exit date from
          <input type="date" className={field} value={from} onChange={(e) => setFrom(e.target.value)} />
        </label>
        <label className="text-xs font-semibold text-slate-700">
          Exit date to
          <input type="date" className={field} value={to} onChange={(e) => setTo(e.target.value)} />
        </label>
      </div>
      <p className="text-sm text-ink">
        {trades.length} closed trades · Net realized{' '}
        <strong>{money(trades.reduce((s, t) => s + Number(t.net_pnl || 0), 0))}</strong>
      </p>
      <div className="overflow-x-auto">
        <table className="text-xs w-full whitespace-nowrap text-left">
          <thead>
            <tr className="text-slate-600">
              {['Contract', 'Entry (IST)', 'Exit (IST)', 'Exit reason', 'Net P&L'].map((x) => (
                <th className="p-2" key={x}>{x}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {trades.map((t) => (
              <tr className="border-t border-slate-200" key={t.id}>
                <td className="p-2 font-medium">{t.symbol}</td>
                <td className="p-2">{dateLabel(t.entered_at)}</td>
                <td className="p-2">{dateLabel(t.closed_at)}</td>
                <td className="p-2">{t.exit_reason}</td>
                <td className={`p-2 font-semibold ${Number(t.net_pnl) >= 0 ? 'text-emerald-700' : 'text-rose-700'}`}>
                  {money(t.net_pnl)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <TradeObservationPanel market="MCX" />
      <h3 className="font-bold text-ink">Daily realized reports</h3>
      {(paper?.daily_reports || [])
        .filter((r) => (!from || r.date >= from) && (!to || r.date <= to))
        .map((r) => (
          <article className="border border-slate-200 rounded-lg p-2.5 text-sm" key={r.date}>
            <strong>{r.date}</strong> · {r.trades} trades · {r.wins} wins · {r.losses} losses · {money(r.net_pnl)}
            <p className="text-xs text-slate-600">
              Estimated charges {money(r.estimated_charges)} ·{' '}
              {Object.entries(r.exit_reasons || {})
                .map(([k, v]) => `${k}: ${v}`)
                .join(' · ')}
            </p>
          </article>
        ))}

      <h3 className="font-bold text-ink">Debate history</h3>
      <div className="space-y-1.5">
        {debates.map((d) => (
          <button
            key={d.id}
            className="block text-left border border-slate-200 hover:bg-slate-50 rounded-lg p-2.5 w-full text-sm text-ink"
            onClick={() => setSelected(d)}
          >
            {dateLabel(d.timestamp)} · <strong>{d.future}</strong> · <span className="font-mono">{d.verdict}</span>
          </button>
        ))}
      </div>
      <div className="flex items-center gap-3 text-sm">
        <button
          disabled={!offset}
          onClick={() => setOffset(Math.max(0, offset - 20))}
          className="px-3 py-1 rounded border border-slate-200 disabled:opacity-40"
        >
          Previous
        </button>
        <span className="text-slate-600">{total} debates</span>
        <button
          disabled={offset + 20 >= total}
          onClick={() => setOffset(offset + 20)}
          className="px-3 py-1 rounded border border-slate-200 disabled:opacity-40"
        >
          Next
        </button>
      </div>
      {selected && <DebateResult result={selected} />}

      <h3 className="font-bold text-ink">Hypothetical Champion vs Challenger</h3>
      <div className="grid sm:grid-cols-2 gap-3">
        {Object.entries(research || {}).map(([name, r]) => (
          <article key={name} className="border border-slate-200 rounded-xl p-3 text-sm">
            <strong className="capitalize text-ink">{name}</strong>
            <p className="text-slate-700">Cash {money(r.cash_balance)}</p>
            <p className="text-slate-700">Closed {r.trades?.length || 0} · Open {r.positions?.length || 0}</p>
            <p className="text-slate-700">Net realized {money(r.realized_pnl)}</p>
            <p className="text-slate-700">Wins {(r.trades || []).filter((t) => t.net_pnl > 0).length}</p>
          </article>
        ))}
      </div>
    </section>
  );
}
