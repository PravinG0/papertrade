import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createChart, CandlestickSeries, LineSeries } from 'lightweight-charts';
import api from '../api';
import {useMarketQuotes,overlayQuote,hasStreamQuote,stampQuote} from '../utils/marketStream';
import McxDebatePanel, { McxHistory } from './McxDebatePanel';
import { usePageVisible, mcxPollInterval } from '../utils/pollingPolicy';

const FRAMES = ['1m', '5m', '15m', '1h', '1d'];
const price = n => n == null || !Number.isFinite(Number(n)) ? '—' : Number(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const integer = n => n == null || !Number.isFinite(Number(n)) ? '—' : Number(n).toLocaleString('en-IN');
const stamp = s => { if (!s) return '—'; const dt = new Date(s); return Number.isNaN(dt.valueOf()) ? s : dt.toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', dateStyle: 'medium', timeStyle: 'medium' }) + ' IST'; };
const errorText = e => typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : 'Market data request failed. Try again when the feed is available.';

function computeEmaSeries(data, period) {
  if (!data.length) return [];
  const k = 2 / (period + 1);
  let prev = data[0].close;
  return data.map((d, i) => {
    prev = i === 0 ? d.close : d.close * k + prev * (1 - k);
    return { time: d.time, value: Number(prev.toFixed(2)) };
  });
}

function FutureChart({ rows, showEma20, showEma50 }) {
  const element = useRef(null), chart = useRef(null), series = useRef(null), ema20Ref = useRef(null), ema50Ref = useRef(null), seen = useRef(false);
  useEffect(() => {
    if (!element.current) return;
    const c = createChart(element.current, {
      autoSize: true, height: 300,
      layout: { background: { color: '#ffffff' }, textColor: '#334155' },
      grid: { vertLines: { color: '#f1f5f9' }, horzLines: { color: '#f1f5f9' } },
      timeScale: { timeVisible: true, secondsVisible: false },
    });
    chart.current = c;
    series.current = c.addSeries(CandlestickSeries, { upColor: '#059669', downColor: '#e11d48', borderVisible: false, wickUpColor: '#059669', wickDownColor: '#e11d48' });
    ema20Ref.current = c.addSeries(LineSeries, { color: '#d97706', lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false });
    ema50Ref.current = c.addSeries(LineSeries, { color: '#0284c7', lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false });
    return () => { c.remove(); chart.current = null; series.current = null; ema20Ref.current = null; ema50Ref.current = null; seen.current = false; };
  }, []);
  useEffect(() => {
    if (!series.current) return;
    const byTime = new Map();
    for (const r of rows) {
      if (![r.time, r.open, r.high, r.low, r.close].every(Number.isFinite)) continue;
      if (r.low > Math.min(r.open, r.close) || r.high < Math.max(r.open, r.close)) continue;
      byTime.set(r.time, { time: r.time + 19800, open: r.open, high: r.high, low: r.low, close: r.close });
    }
    const data = [...byTime.values()].sort((a, b) => a.time - b.time);
    series.current.setData(data);
    ema20Ref.current?.setData(showEma20 ? computeEmaSeries(data, 20) : []);
    ema50Ref.current?.setData(showEma50 ? computeEmaSeries(data, 50) : []);
    if (data.length && !seen.current) { chart.current?.timeScale().fitContent(); seen.current = true; }
  }, [rows, showEma20, showEma50]);
  return <div ref={element} className="min-w-0 w-full" style={{ height: 300 }} aria-label="Historical Crude Oil futures candles in IST" />;
}

export default function McxResearch({ signedIn, userId }) {
  const [future, setFuture] = useState('');
  const [expiry, setExpiry] = useState('');
  const [frame, setFrame] = useState('5m');
  const pageVisible = usePageVisible();
  const [baseMarket, setMarket] = useState(null);
  const sessionRef=useRef('UNKNOWN');
  const marketOpen=baseMarket?.session_status==='OPEN';
  const contracts=[baseMarket?.future,...(baseMarket?.options||[])].filter(Boolean);
  const quotes=useMarketQuotes(contracts,signedIn&&pageVisible&&marketOpen);
  const streaming=contracts.length>0&&contracts.every(c=>hasStreamQuote(c,quotes));
  const streamRef=useRef(false);streamRef.current=streaming;
  const market=baseMarket?.session_status==='OPEN'?{...baseMarket,future:overlayQuote(baseMarket.future,quotes),options:baseMarket.options.map(c=>overlayQuote(c,quotes))}:baseMarket;
  const [meta, setMeta] = useState(null);
  const [marketError, setMarketError] = useState('');
  const [chartError, setChartError] = useState('');
  const [tab,setTab] = useState('trade');
  const [mcxPaper, setMcxPaper] = useState(null);
  const [orderMsg, setOrderMsg] = useState('');
  const storageKey=userId==null?null:`tl-mcx-pending:${userId}`;
  const pendingBuy = useRef(null), buyBusy = useRef(false);
  const [pendingRequest,setPendingRequest]=useState(()=>{
    try {return storageKey?JSON.parse(sessionStorage.getItem(storageKey)):null;} catch {return null;}
  });
  if (!buyBusy.current) pendingBuy.current=pendingRequest;
  function rememberPending(value){
    pendingBuy.current=value;setPendingRequest(value);
    try {if(storageKey){if(value)sessionStorage.setItem(storageKey,JSON.stringify(value));else sessionStorage.removeItem(storageKey);}}catch{}
  }
  const [buying, setBuying] = useState(false);
  const [chainFilter, setChainFilter] = useState('ALL');
  const [showEma20, setShowEma20] = useState(true);
  const [showEma50, setShowEma50] = useState(true);

  const groupedStrikes = useMemo(() => {
    const map = new Map();
    for (const c of market?.options || []) {
      const k = Number(c.strike);
      if (!map.has(k)) map.set(k, { strike: k, CE: null, PE: null });
      const row = map.get(k);
      if (String(c.option_type).toUpperCase() === 'CE') row.CE = c;
      else if (String(c.option_type).toUpperCase() === 'PE') row.PE = c;
    }
    return [...map.values()].sort((a, b) => a.strike - b.strike);
  }, [market?.options]);

  const loadMcxPaper = async () => {
    if (!signedIn) return;
    try { const r = await api.get('/mcx/paper/state'); setMcxPaper(r.data); } catch { /* ignore */ }
  };
  useEffect(() => { if (!signedIn || !pageVisible) return; let active=true,timer; async function refresh(){try{const r=await api.get('/mcx/paper/state');if(active)setMcxPaper(r.data);}catch{}finally{if(active && marketOpen)timer=setTimeout(refresh,mcxPollInterval(true,true,false,'wallet'));}}refresh();return()=>{active=false;clearTimeout(timer);}; }, [signedIn,pageVisible,marketOpen]);

  const handleMcxBuy = async (sym) => {
    if (buyBusy.current) return;
    if (pendingBuy.current && pendingBuy.current.symbol !== sym) {
      setOrderMsg('Retry the previous uncertain order first to confirm its outcome.'); return;
    }
    const wasPending=Boolean(pendingBuy.current);
    buyBusy.current = true;
    if (!pendingBuy.current) rememberPending({symbol: sym, lots: 1, request_id: crypto.randomUUID()}); setBuying(true); setOrderMsg('');
    try {
      const r = await api.post('/mcx/paper/order', pendingBuy.current);
      rememberPending(null);
      setOrderMsg(`Filled MCX paper BUY 1 lot ${sym} @ ₹${r.data?.position?.entry_price}`);
      await loadMcxPaper();
    } catch (e) {
      // Unknown outcome (network/5xx): retain request ID so retry cannot double-fill.
      const status = e?.response?.status;
      if (!wasPending && status === 400) rememberPending(null);
      setOrderMsg(errorText(e) + (pendingBuy.current ? ' Retry the same contract to confirm the order.' : ''));
    } finally { buyBusy.current = false; setBuying(false); }
  };

  const handleMcxSquareoff = async () => {
    setOrderMsg('');
    try {
      const r = await api.post('/mcx/paper/squareoff');
      setOrderMsg(`Squared off ${r.data?.settled ?? 0} MCX position(s).`);
      await loadMcxPaper();
    } catch (e) { setOrderMsg(errorText(e)); }
  };
  useEffect(() => {
    if (!signedIn || !pageVisible) return;
    setMarket(null); setMarketError('');
    sessionRef.current='UNKNOWN';
    let disposed = false, timer, controller;
    async function load() {
      controller = new AbortController();
      try {
        const r = await api.get('/mcx/market', { params: { ...(future ? { future } : {}), ...(expiry ? { expiry } : {}) }, signal: controller.signal, timeout: 35000 });
        if (!disposed) { sessionRef.current=r.data.session_status || 'UNKNOWN'; setMarket({...r.data,future:stampQuote(r.data.future),options:(r.data.options||[]).map(c=>stampQuote(c))}); setMarketError(''); }
      } catch (e) { if (!disposed) { sessionRef.current='UNKNOWN'; setMarket(null); setMarketError(errorText(e)); } }
      finally { if (!disposed) timer = setTimeout(load, mcxPollInterval(true,sessionRef.current==='OPEN',streamRef.current,'market')); }
    }
    load();
    return () => { disposed = true; clearTimeout(timer); controller?.abort(); };
  }, [signedIn, pageVisible, future, expiry]);
  const contract = market?.future?.symbol || '';
  useEffect(() => {
    setMeta(null); setChartError('');
    if (!signedIn || !contract || !pageVisible || tab !== 'trade') return;
    let disposed = false, timer, controller;
    async function load() {
      controller = new AbortController();
      try {
        const r = await api.get('/mcx/candles', { params: { future: contract, interval: frame }, signal: controller.signal, timeout: 60000 });
        if (!disposed) { setMeta(r.data); setChartError(''); }
      } catch (e) { if (!disposed) { setMeta(null); setChartError(errorText(e)); } }
      finally { if (!disposed && marketOpen) timer = setTimeout(load, mcxPollInterval(true,true,false,'candles')); }
    }
    load();
    return () => { disposed = true; clearTimeout(timer); controller?.abort(); };
  }, [signedIn, contract, frame, pageVisible, tab, marketOpen]);
  if (!signedIn) return <div className="rounded-xl border bg-white p-5 text-ink">Sign in to view the MCX research market.</div>;
  const q = market?.future;
  return <section className="max-w-7xl mx-auto space-y-4 text-ink">
    <header className="rounded-2xl border border-slate-200 bg-white p-4 sm:p-6 shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2"><span className="text-xs font-bold text-[#0e7490] bg-[#ecfeff] border border-[#a5f3fc] rounded-full px-3 py-1">CLOUD V6.2.1 · MCX</span><span className="text-xs font-bold text-[#92400e] bg-[#fef3c7] border border-[#fde68a] rounded-full px-3 py-1">Isolated MCX Paper Wallet</span></div>
      </div>
      <h1 className="text-2xl font-bold mt-3 text-ink">Crude Oil (MCX)</h1>
      <p className="mt-1 text-sm text-slate-600">Live MCX CRUDEOIL futures &amp; options (contract master lot sizes). Isolated from your NSE index wallet.</p>
      <div className="grid sm:grid-cols-3 gap-3 mt-4">
        <div className="border border-slate-200 rounded-xl p-3"><div className="text-xs text-slate-500">Futures price</div><div className="text-2xl font-mono font-bold text-ink">{q?.ltp == null ? '—' : '₹' + price(q.ltp)}</div><div className="text-xs mt-1 break-words text-slate-600">{q?.symbol || 'Awaiting contract master'}</div></div>
        <div className="border border-slate-200 rounded-xl p-3"><div className="text-xs text-slate-500">Session (IST)</div><div className="font-bold mt-1 text-ink">{market?.session_status?.replaceAll('_', ' ') || 'UNKNOWN'}</div><div className="text-xs mt-1 text-slate-600">{market?.session_open && `${market.session_open} – ${market.session_close}`}</div><div className="text-xs text-amber-700 font-medium">{market && !market.calendar_holidays_configured ? 'Holiday overrides not configured' : ''}</div></div>
        <div className="border border-slate-200 rounded-xl p-3"><div className="text-xs text-slate-500">Feed source</div><div className="font-bold mt-1 text-ink">{q?.transport === 'websocket' ? 'WebSocket' : q?.transport === 'rest' ? 'REST recovery' : 'Unavailable'}</div><div className="text-xs mt-1 break-words text-slate-600">{stamp(q?.exchange_timestamp)}</div></div>
      </div>
      {marketError && <p role="alert" className="mt-3 bg-amber-50 border border-amber-300 text-amber-900 p-3 rounded-lg text-sm">{marketError}</p>}
      {market && <div className="grid sm:grid-cols-2 gap-3 mt-4">
        <label className="text-xs font-semibold text-slate-700">Exact futures contract<select value={future || q?.symbol || ''} onChange={e => setFuture(e.target.value)} className="mt-1 block w-full rounded-lg border border-slate-200 bg-white p-2 text-sm text-ink">{market.futures.map(c => <option key={c.symbol} value={c.symbol}>{c.symbol} · {c.expiry}</option>)}</select></label>
        <label className="text-xs font-semibold text-slate-700">Independent option expiry<select value={expiry || market.selected_expiry || ''} onChange={e => setExpiry(e.target.value)} className="mt-1 block w-full rounded-lg border border-slate-200 bg-white p-2 text-sm text-ink">{!market.option_expiries.length && <option value="">Unavailable</option>}{market.option_expiries.map(d => <option key={d}>{d}</option>)}</select></label>
      </div>}
    </header>
    <nav className="grid grid-cols-3 gap-2 rounded-xl bg-white border border-slate-200 p-2" aria-label="MCX terminal tabs">{[['trade','Option Buy/Sell'],['chat','Chat'],['history','History']].map(([key,label])=><button key={key} onClick={()=>setTab(key)} aria-pressed={tab===key} className={`rounded-lg px-2 py-3 text-xs sm:text-sm font-semibold ${tab===key?'bg-cyan-700 text-white':'text-ink bg-[#eef1f6]'}`}>{label}</button>)}</nav>
    {tab==='chat' && <McxDebatePanel future={contract} expiry={market?.selected_expiry} marketOpen={marketOpen} resetBlocked={Boolean(pendingRequest || buying)} onWalletProfileChange={loadMcxPaper}/>}
    {tab==='history' && <McxHistory paper={mcxPaper}/>}
    <div hidden={tab!=='trade'} className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
    <div className="lg:col-span-7 bg-white rounded-2xl border border-slate-200 p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="font-bold text-ink">MCX Option Chain · {market?.selected_expiry || '—'}</h2>
          <p className="text-xs text-slate-600 mt-0.5">{market?.warning || 'Centered on the selected futures price.'}</p>
        </div>
        <div className="flex items-center gap-1 rounded-lg bg-[#eef1f6] p-1 text-xs font-semibold">
          {[['ALL','All'],['CE','Calls'],['PE','Puts']].map(([k,lbl]) => (
            <button key={k} type="button" onClick={() => setChainFilter(k)} className={`px-2.5 py-1 rounded-md ${chainFilter === k ? 'bg-cyan-700 text-white' : 'text-ink'}`}>{lbl}</button>
          ))}
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-xs text-left whitespace-nowrap">
          <thead className="bg-[#f1f5f9] text-[#0f172a] border-b border-slate-200">
            <tr>
              {chainFilter !== 'PE' && <><th className="p-2">CE LTP / Ask</th><th className="p-2">OI</th><th className="p-2">Action</th></>}
              <th className="p-2 text-center bg-[#e2e8f0] text-[#0f172a]">STRIKE</th>
              {chainFilter !== 'CE' && <><th className="p-2">Action</th><th className="p-2">PE LTP / Ask</th><th className="p-2">OI</th></>}
            </tr>
          </thead>
          <tbody>
            {groupedStrikes.map(row => {
              const atm = q?.ltp && Math.abs(row.strike - Number(q.ltp)) <= 50;
              const buyBtn = (c) => c ? (
                <button
                  type="button"
                  disabled={buying || (!pendingBuy.current && (!c.ask || c.stale || !market?.manual_execution_enabled || market?.session_status!=='OPEN')) || (pendingBuy.current && pendingBuy.current.symbol !== c.symbol)}
                  onClick={() => handleMcxBuy(c.symbol)}
                  title={`${c.symbol} · Lot ${integer(c.lot_size)} · ${c.transport || 'unavailable'}`}
                  className="px-2 py-0.5 rounded bg-emerald-600 text-white font-semibold disabled:opacity-40"
                >
                  Buy 1
                </button>
              ) : '—';
              return (
                <tr key={row.strike} className={`border-t border-slate-200 ${atm ? 'bg-[#ecfeff]' : 'bg-white'}`}>
                  {chainFilter !== 'PE' && (
                    <>
                      <td className="p-2 font-mono text-[#0f172a]">{row.CE ? `${price(row.CE.ltp)} / ${price(row.CE.ask)}` : '—'}</td>
                      <td className="p-2 font-mono text-[#475569]">{row.CE ? integer(row.CE.oi) : '—'}</td>
                      <td className="p-2">{buyBtn(row.CE)}</td>
                    </>
                  )}
                  <td className="p-2 text-center font-mono font-bold bg-[#f1f5f9] text-[#0f172a]">{price(row.strike)}</td>
                  {chainFilter !== 'CE' && (
                    <>
                      <td className="p-2">{buyBtn(row.PE)}</td>
                      <td className="p-2 font-mono text-[#0f172a]">{row.PE ? `${price(row.PE.ltp)} / ${price(row.PE.ask)}` : '—'}</td>
                      <td className="p-2 font-mono text-[#475569]">{row.PE ? integer(row.PE.oi) : '—'}</td>
                    </>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {!groupedStrikes.length && <p className="text-sm text-slate-600">No current option quotes to display.</p>}
    </div>

    <div className="lg:col-span-5 space-y-4">
    <div className="bg-white rounded-2xl border border-slate-200 p-4 space-y-3 text-ink">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-bold text-ink">CRUDEOIL · {contract || '—'}</h2>
        <div className="flex flex-wrap gap-1">{FRAMES.map(f => <button key={f} onClick={() => setFrame(f)} aria-pressed={frame === f} className={`px-2.5 py-1 rounded-lg text-xs font-semibold ${frame === f ? 'bg-cyan-700 text-white' : 'bg-[#eef1f6] text-ink'}`}>{f}</button>)}</div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="text-slate-600">Candles: {meta?.source || 'unavailable'} · {meta?.last_candle_ist || 'No confirmed latest candle'}</span>
        <div className="flex items-center gap-1.5">
          <button type="button" onClick={() => setShowEma20(v => !v)} className={`px-2 py-0.5 rounded font-semibold ${showEma20 ? 'bg-amber-600 text-white' : 'bg-[#eef1f6] text-[#475569]'}`}>EMA20</button>
          <button type="button" onClick={() => setShowEma50(v => !v)} className={`px-2 py-0.5 rounded font-semibold ${showEma50 ? 'bg-sky-600 text-white' : 'bg-[#eef1f6] text-[#475569]'}`}>EMA50</button>
        </div>
      </div>
      {chartError && <p role="alert" className="text-sm text-amber-800">{chartError}</p>}
      <FutureChart key={`${contract}-${frame}`} rows={meta?.candles || []} showEma20={showEma20} showEma50={showEma50} />
      <div className="rounded-lg bg-[#f4f6fa] p-3 text-sm text-ink">{meta?.analysis ? <><strong>Research trend: {meta.analysis.direction}</strong><div className="text-xs mt-1 text-slate-600">EMA20 {price(meta.analysis.ema20)} · EMA50 {price(meta.analysis.ema50)} · ATR {price(meta.analysis.atr_pct)}% · {meta.analysis.count} completed candles</div></> : <span className="text-slate-600">No validated trend: {meta?.analysis_reason || 'awaiting sufficient completed candles'}</span>}</div>
    </div>
    {mcxPaper && (
      <div className="bg-white rounded-2xl border border-slate-200 p-4 space-y-2 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="font-bold text-sm text-ink">{mcxPaper.wallet_profile?.id === "small_capital_5000" ? "₹5,000 MCX Paper Wallet" : "MCX Paper Wallet"} · Cash ₹{price(mcxPaper.cash_balance)} · Realized ₹{price(mcxPaper.realized_pnl)} · Open ({mcxPaper.positions?.length || 0})</div>
          {!!mcxPaper.positions?.length && <button type="button" onClick={handleMcxSquareoff} className="px-2.5 py-1 rounded bg-rose-600 text-white font-semibold">Square Off MCX</button>}
        </div>
        {mcxPaper.wallet_profile?.id === "small_capital_5000" && <p className="text-slate-600">One lot · ₹1,500 all-in position cap · one open position · ₹700 projected risk per trade. Continuous paper test; virtual cash may become negative.</p>}
        {mcxPaper.positions?.some(p=>p.exit_due) && <p role="alert" className="bg-amber-50 text-amber-900 rounded p-2">Square-off due. Open positions remain unresolved until a fresh executable bid is available. Check feed and contract expiry.</p>}
        {pendingRequest && <button type="button" disabled={buying} onClick={()=>handleMcxBuy(pendingRequest.symbol)} className="p-2 rounded bg-[#fef3c7] text-[#92400e] font-semibold">Check / retry pending order: {pendingRequest.symbol}</button>}
        {orderMsg && <div className="p-2 rounded bg-cyan-50 text-cyan-900 font-medium">{orderMsg}</div>}
        {!!mcxPaper.positions?.length && (
          <div className="overflow-x-auto"><table className="w-full text-left whitespace-nowrap"><thead><tr className="text-slate-600"><th className="p-1.5">Symbol</th><th className="p-1.5">Qty</th><th className="p-1.5">Entry</th><th className="p-1.5">LTP</th><th className="p-1.5">SL/Tgt</th><th className="p-1.5">P&amp;L</th></tr></thead><tbody>{mcxPaper.positions.map(p => <tr key={p.id} className="border-t"><td className="p-1.5 font-medium">{p.symbol}</td><td className="p-1.5">{p.quantity}</td><td className="p-1.5">₹{price(p.entry_price)}</td><td className="p-1.5">₹{price(p.ltp)} {p.quote_stale && <span className="text-amber-700">Stale</span>}</td><td className="p-1.5">{price(p.stop_loss)} / {price(p.target)}</td><td className={`p-1.5 font-bold ${p.unrealized_pnl >= 0 ? 'text-emerald-700' : 'text-rose-700'}`}>₹{price(p.unrealized_pnl)}</td></tr>)}</tbody></table></div>
        )}
      </div>
    )}
    </div>
    </div>
  </section>;
}
