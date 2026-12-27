import React, { useEffect, useState } from 'react';
import { getBrokerQuota, getGeminiQuota, getHistoricalReadiness } from '../api';

export default function BrokerQuotaPanel({ symbol = "NIFTY", brokerStream, marketOpen, dataSource }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState(null);
  const [gemini, setGemini] = useState(null);
  const [readiness, setReadiness] = useState(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    if (!open) return;
    let alive = true;
    let timer;
    async function refresh() {
      try {
        const [brokerRes, geminiRes, readyRes] = await Promise.allSettled([
          getBrokerQuota(),
          getGeminiQuota(),
          getHistoricalReadiness(symbol),
        ]);
        if (!alive) return;
        if (brokerRes.status === 'fulfilled') {
          setData(brokerRes.value.data);
          setError(false);
        } else {
          setError(true);
        }
        if (geminiRes.status === 'fulfilled') {
          setGemini(geminiRes.value.data);
        } else { setGemini(null); }
        if (readyRes.status === 'fulfilled') {
          setReadiness(readyRes.value.data);
        } else { setReadiness(null); }
      } catch {
        if (alive) setError(true);
      } finally {
        if (alive) timer = setTimeout(refresh, 15000);
      }
    }
    refresh();
    return () => { alive = false; clearTimeout(timer); };
  }, [open, symbol]);

  const warnings = [];
  if (marketOpen && dataSource && dataSource !== "live") warnings.push("Live broker data unavailable");
  if (marketOpen && brokerStream?.enabled) {
    if (!brokerStream.connected) warnings.push('Broker stream disconnected');
    if (brokerStream.last_tick_age_seconds != null && brokerStream.last_tick_age_seconds > 15) warnings.push('Broker ticks are stale');
    if (brokerStream.error) warnings.push('Broker stream reported an error');
  }
  if (open) {
    if (error) warnings.push('Broker API status unavailable');
    if (!readiness) warnings.push('Candle cache status unavailable');
    for (const frame of readiness?.timeframes || []) {
      if (frame.status !== 'READY') warnings.push(`${frame.timeframe}: ${frame.status || 'UNKNOWN'}`);
    }
  }

  return (
    <details className="mb-3 rounded-xl bg-white border border-slate-200 p-3" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary className="cursor-pointer text-sm font-semibold text-ink">Market Data Health &amp; API Usage <span className={`ml-1 rounded-full px-2 py-0.5 text-[10px] font-bold ${warnings.length ? 'bg-amber-50 text-amber-800' : marketOpen === false ? 'bg-slate-100 text-slate-700' : 'bg-cyan-50 text-cyan-800'}`}>{warnings.length ? `${warnings.length} warning(s)` : marketOpen === false ? 'Market closed' : open ? 'No current warnings' : 'Tap to inspect'}</span></summary>
      {warnings.length > 0 && <div role="status" className="mt-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900"><strong>Market data monitor · Warning only</strong><ul className="list-disc pl-4 mt-1 space-y-0.5">{warnings.map((warning,i) => <li key={i}>{warning}</li>)}</ul><p className="mt-2">Monitoring does not block trades. Existing execution validity checks still apply.</p></div>}
      {open && (
        <div className="pt-3 space-y-4 text-xs readiness-readable">
          <div>
            <p className="mb-1.5">Market data health is observational only; recovery status is updated from existing cache and broker readings.</p>
            <p className="mb-1.5">Rolling TradeLab broker request attempts / configured safety ceilings. Other applications using the broker account are not counted.</p>
            {error ? (
              <p role="alert" className="text-amber-700">Broker quota status unavailable. Last values are not displayed as current.</p>
            ) : !data ? (
              <p>Loading…</p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left min-w-[460px]">
                  <thead>
                    <tr>
                      {['Endpoint', '1 second', '1 minute', '1 hour', 'Cooldown', 'Denied', 'Rate errors'].map(t => (
                        <th key={t} className="p-2">{t}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(data).map(([name, row]) => (
                      <tr key={name} className="border-t border-slate-200">
                        <td className="p-2 font-semibold capitalize">{name}</td>
                        {['1', '60', '3600'].map(w => (
                          <td key={w} className="p-2 tabular-nums">
                            {row.windows?.[w] ? `${row.windows[w].used} / ${row.windows[w].limit}` : '—'}
                          </td>
                        ))}
                        <td className="p-2">{Math.ceil(row.cooldown_seconds || 0)}s</td>
                        <td className="p-2">{row.denied}</td>
                        <td className="p-2">{row.rate_errors}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          {gemini && (
            <div className="border-t border-slate-200 pt-3">
              <div className="flex flex-wrap items-center justify-between gap-2 mb-1.5">
                <span className="font-semibold text-ink">Gemini Models &amp; Token Quota</span>
                <span className="tabular-nums text-[11px] text-slate-500">
                  Input TPM: {gemini.used_or_reserved ?? 0} / {gemini.limit ?? 200000} (measured: {gemini.measured ?? 0}, denied: {gemini.denied ?? 0})
                </span>
              </div>
              {Array.isArray(gemini.models) && gemini.models.length > 0 && (
                <div className="overflow-x-auto">
                  <table className="w-full text-left min-w-[760px]">
                    <thead>
                      <tr>
                        {['Model', 'Roles (Primary / Fallback)', 'Status', 'RPM', 'RPD', 'Remaining RPD', 'TPM', 'Avg Latency', 'OK / Fail', 'Fallbacks', 'Cooldown', 'Last Error'].map(t => (
                          <th key={t} className="p-1.5 whitespace-nowrap">{t}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {gemini.models.map(m => (
                        <tr key={m.model} className="border-t border-slate-200">
                          <td className="p-1.5 font-mono font-semibold text-ink whitespace-nowrap">{m.model}</td>
                          <td className="p-1.5 whitespace-nowrap">
                            <span>P: {m.primary_for?.length ? m.primary_for.join(', ') : '—'}</span>
                            <span className="text-slate-400"> · </span>
                            <span>F: {m.fallback_for?.length ? m.fallback_for.join(', ') : '—'}</span>
                          </td>
                          <td className="p-1.5 whitespace-nowrap">
                            <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${m.available ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'}`}>
                              {m.available ? 'AVAILABLE' : m.circuit_open ? 'CIRCUIT OPEN' : 'EXHAUSTED'}
                            </span>
                          </td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.rpm_used} / {m.rpm_limit}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.rpd_used} / {m.rpd_limit}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.remaining_rpd}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.tpm_used} / {m.tpm_limit}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.avg_response_ms ? `${Math.round(m.avg_response_ms)}ms` : '—'}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.success_count} / {m.failure_count}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{m.fallback_count}</td>
                          <td className="p-1.5 tabular-nums whitespace-nowrap">{Math.ceil(m.cooldown_seconds || 0)}s</td>
                          <td className="p-1.5 max-w-[200px] truncate text-rose-700" title={m.last_error || ''}>{m.last_error || '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}

          {Array.isArray(readiness?.timeframes) && readiness.timeframes.length > 0 && (
            <div className="border-t border-slate-200 pt-3">
              <div className="flex flex-wrap items-center justify-between gap-2 mb-1.5">
                <span className="font-semibold text-ink">Historical Candle Readiness · {readiness.symbol}</span>
                {readiness.analysis_quality && <span className={`rounded px-2 py-1 font-semibold ${readiness.analysis_quality.status === 'FULL' ? 'bg-emerald-100 text-emerald-900' : 'bg-amber-100 text-amber-900'}`}>Analysis candles: {readiness.analysis_quality.status} {readiness.analysis_quality.analysis_only ? '· No execution' : '· Live quote still required'}</span>}

              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-left min-w-[760px]">
                  <thead>
                    <tr>
                      {['Timeframe', 'Strict status', 'Analysis', 'Req / Avail / Consecutive', 'Coverage', 'Missing Timestamps', 'Oldest', 'Latest Completed', 'Expected', 'Source / WS bars', 'Last Backfill', 'Cooldown', 'Error'].map(t => (
                        <th key={t} className="p-1.5 whitespace-nowrap">{t}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {readiness.timeframes.map(tf => (
                      <tr key={tf.timeframe} className="border-t border-slate-200">
                        <td className="p-1.5 font-mono font-semibold text-ink">{tf.timeframe}</td>
                        <td className="p-1.5 whitespace-nowrap">
                          <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                            tf.status === 'READY'
                              ? 'bg-emerald-50 text-emerald-800'
                              : (tf.status === 'WARMING UP' || tf.status === 'RECOVERY IN PROGRESS')
                                ? 'bg-cyan-50 text-cyan-800'
                                : 'bg-rose-50 text-rose-800'
                          }`}>
                            {tf.status}
                          </span>
                        </td>
                        <td className="p-1.5 font-semibold text-ink" title={readiness.analysis_quality?.frames?.[tf.timeframe]?.reason || ''}>{readiness.analysis_quality?.frames?.[tf.timeframe]?.status || '—'}</td>
                        <td className="p-1.5 tabular-nums whitespace-nowrap">{tf.required} / {tf.available} / {tf.consecutive_valid}</td>
                        <td className="p-1.5 tabular-nums whitespace-nowrap">{tf.coverage ?? "—"} / {tf.expected ?? "—"}</td>
                        <td className="p-1.5 max-w-[220px] truncate text-slate-700 font-mono text-[10px]" title={(tf.missing_timestamps || []).join(', ')}>
                          {Array.isArray(tf.missing_timestamps) && tf.missing_timestamps.length > 0 ? tf.missing_timestamps.join(', ') : '—'}
                        </td>
                        <td className="p-1.5 tabular-nums whitespace-nowrap">{tf.oldest_ts || '—'}</td>
                        <td className="p-1.5 tabular-nums whitespace-nowrap">{tf.latest_ts || '—'}</td>
                        <td className="p-1.5 whitespace-nowrap">{tf.latest_expected || "—"}</td>
                        <td className="p-1.5 whitespace-nowrap">{tf.source} / {tf.websocket_bars ?? 0}</td>
                        <td className="p-1.5 tabular-nums whitespace-nowrap">{tf.last_backfill || '—'}</td>
                        <td className="p-1.5 tabular-nums whitespace-nowrap">{Math.ceil(tf.cooldown_seconds || 0)}s</td>
                        <td className="p-1.5 max-w-[200px] truncate text-rose-700" title={tf.error || ''}>{tf.error || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}
    </details>
  );
}
