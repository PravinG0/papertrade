import React, { useEffect, useState } from 'react';
import { getBrokerQuota } from '../api';

export default function BrokerQuotaPanel() {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    if (!open) return;
    let alive = true;
    let timer;
    async function refresh() {
      try {
        const response = await getBrokerQuota();
        if (alive) { setData(response.data); setError(false); }
      } catch {
        if (alive) setError(true);
      } finally {
        if (alive) timer = setTimeout(refresh, 15000);
      }
    }
    refresh();
    return () => { alive = false; clearTimeout(timer); };
  }, [open]);
  return <details className="mb-3 rounded-xl bg-white border border-slate-200 p-3" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary className="cursor-pointer text-sm font-semibold text-ink">Angel One API usage &amp; cooldowns</summary>
    {open && <div className="pt-3 space-y-2 text-xs text-slate-600">
      <p>Rolling TradeLab request attempts / configured safety ceilings. Other applications using the broker account are not counted.</p>
      {error ? <p role="alert" className="text-amber-700">Quota status unavailable. Last values are not displayed as current.</p> : !data ? <p>Loading…</p> :
        <div className="overflow-x-auto"><table className="w-full text-left min-w-[460px]"><thead><tr>{['Endpoint','1 second','1 minute','1 hour','Cooldown','Denied','Rate errors'].map(t => <th key={t} className="p-2">{t}</th>)}</tr></thead>
          <tbody>{Object.entries(data).map(([name,row]) => <tr key={name} className="border-t border-slate-200"><td className="p-2 font-semibold capitalize">{name}</td>{['1','60','3600'].map(w => <td key={w} className="p-2 tabular-nums">{row.windows?.[w] ? `${row.windows[w].used} / ${row.windows[w].limit}` : '—'}</td>)}<td className="p-2">{Math.ceil(row.cooldown_seconds || 0)}s</td><td className="p-2">{row.denied}</td><td className="p-2">{row.rate_errors}</td></tr>)}</tbody></table></div>}
    </div>}
  </details>;
}
