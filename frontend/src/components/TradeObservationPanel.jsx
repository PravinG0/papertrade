import React,{useState} from 'react';
import api from '../api';
import {todayIST} from '../utils/tradeDates';
import {observationGroups, observationValue} from '../utils/tradeObservationView';

/** Explicit user click is the only fetch; no refresh effect, AI generation or polling. */
export default function TradeObservationPanel({market='ALL',date}) {
  const [selected,setSelected]=useState(todayIST);
  const [result,setResult]=useState(null);
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState(null);
  const chosen=date||selected;
  const visible=result?.date===chosen&&result?.market===market?result:null;
  async function load() {
    setLoading(true);setError(null);setResult(null);
    try {
      const {data}=await api.get('/reports/daily/observations',{params:{date:chosen,market}});
      if (!data?.observation_only || !Array.isArray(data.trades)) throw new Error('Unexpected report response.');
      setResult(data);
    } catch (err) {
      setError(typeof err?.response?.data?.detail==='string'?err.response.data.detail:err?.message||'Saved observations unavailable.');
    } finally {setLoading(false);}
  }
  return <section className="border border-slate-200 rounded-xl bg-white p-3 text-slate-800 text-xs space-y-2">
    <h3 className="font-bold text-slate-900 text-sm">Saved entry &amp; exit observations</h3>
    <p className="text-slate-600">Observation only · no fresh market or AI requests. Unknown values were not saved. Earlier snapshot quotes are not actual fill quotes.</p>
    <div className="flex flex-wrap gap-2 items-center">
      {!date&&<label className="flex items-center gap-2 text-slate-700">Date (IST)
        <input type="date" value={selected} disabled={loading} onChange={e=>{setSelected(e.target.value);setResult(null);setError(null);}}
          className="border border-slate-300 rounded-lg px-2 py-1 text-slate-900 bg-white"/>
      </label>}
      <button type="button" disabled={loading||!chosen} onClick={load}
        className="px-3 py-1.5 text-white bg-indigo-700 hover:bg-indigo-800 disabled:opacity-50 rounded-lg font-semibold">
        {loading?'Loading saved evidence…':'Load saved observations'}
      </button>
    </div>
    {error&&<p role="alert" className="text-rose-700">{error}</p>}
    {visible&&<>
      <p>{visible.trades.length} saved {market==='ALL'?'paper':market} trade(s) · {visible.date}</p>
      {!visible.trades.length&&<p>No saved trades for this date.</p>}
      {visible.trades.map((row,i)=><details key={row.trade_id||i} className="border border-slate-200 rounded-lg p-2">
        <summary className="font-semibold cursor-pointer">{row.symbol} · {row.status} · Net ₹{observationValue(row.accounting?.net_pnl)}</summary>
        <p className="text-slate-600 mt-1">Positive adverse fill = worse than saved trigger; favorable rebound does not undo a stop crossing. All levels are recorded context, not causal claims.</p>
        {observationGroups(row).map(group=><div key={group.title} className="mt-2">
          <h4 className="font-semibold text-slate-900">{group.title}</h4>
          <dl className="grid sm:grid-cols-2 gap-x-3 gap-y-1">
            {group.fields.map(([label,value])=><div key={label} className="flex justify-between gap-2 border-b border-slate-100 py-0.5">
              <dt className="text-slate-600">{label}</dt><dd className="font-medium text-slate-900 text-right break-words">{value}</dd>
            </div>)}
          </dl>
        </div>)}
      </details>)}
    </>}
  </section>;
}
