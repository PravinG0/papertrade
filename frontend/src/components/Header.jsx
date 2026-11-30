import React, { useState } from 'react';
import {
  TrendingUp,
  TrendingDown,
  RotateCcw,
  Radio,
  PlayCircle,
  Wallet,
  Activity,
  Layers,
  Calendar,
  Sparkles,
  Calculator,
  Keyboard,
  Volume2,
  VolumeX,
  User,
  LogIn,
  LogOut,
  ChevronDown,
} from 'lucide-react';
import sound from '../utils/audio';
import { useAuth } from '../context/AuthContext';

export default function Header({
  indices = {},
  portfolio = {},
  replayState = {},
  feedInfo = { source: 'live', marketOpen: true },
  activeTab = 'terminal',
  setActiveTab = () => {},
  onOpenReplay = () => {},
  onOpenCalculator = () => {},
  onOpenShortcuts = () => {},
  onOpenAuth = () => {},
  onOpenReport = () => {},
}) {
  const { user, isAuthenticated, logout } = useAuth();
  const [showUserDropdown, setShowUserDropdown] = useState(false);
  const [isMuted, setIsMuted] = useState(sound.isMuted());
  const toggleSound = () => setIsMuted(sound.toggleMute());
  const isReplay = replayState?.is_active || false;
  const walletReady = Boolean(portfolio?.loaded || portfolio?.capital != null || portfolio?.cash_balance != null);
  const initialCapital = Number(portfolio?.initial_capital ?? 1000000);
  const cash = walletReady ? Number(portfolio?.cash_balance ?? portfolio?.available_margin ?? portfolio?.capital ?? initialCapital) : null;
  const margin = walletReady ? Number(portfolio?.used_margin ?? portfolio?.margin_used ?? 0) : null;
  const unrealizedPnl = walletReady ? Number(portfolio?.unrealized_pnl ?? 0) : null;
  const capital = walletReady ? Number(portfolio?.net_liquidation_value ?? (cash + margin + unrealizedPnl)) : null;
  const netPnl = walletReady ? Number(portfolio?.account_net_pnl ?? (capital - initialCapital)) : null;
  const tradePnl = walletReady ? Number(portfolio?.current_cycle_trade_pnl ?? (Number(portfolio?.realized_pnl ?? 0) + unrealizedPnl)) : null;
  const marginDiscrepancy = walletReady ? Number(portfolio?.margin_discrepancy ?? 0) : 0;
  const balanceDifference = walletReady ? Number(portfolio?.historical_balance_difference ?? (netPnl - tradePnl)) : 0;
  const money = (value) => `₹${Math.abs(value).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const signedMoney = (value) => `${value < 0 ? '−' : '+'}${money(value)}`;

  const renderTicker = (symbol, label, defaultLtp) => {
    const item = indices[symbol] || {
      ltp: null,
      change: 0,
      change_pct: 0,
    };
    const ltp = item.ltp;
    const change = item.change ?? 0;
    const changePct = item.change_pct ?? (item.percent_change ?? 0);
    const isUp = change >= 0;

    return (
      <div className="flex items-center gap-2 px-3 py-1 bg-slate-900/80 rounded-lg border border-slate-800/80 text-xs">
        <span className="font-semibold text-slate-300 tracking-wide">{label}</span>
        <span className="font-mono font-bold text-slate-100 num-tabular">
          {ltp == null ? '—' : `₹${Number(ltp).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
        </span>
        <span
          className={`flex items-center gap-0.5 text-[11px] font-mono font-medium px-1.5 py-0.2 rounded ${
            isUp ? 'bg-emerald-950/80 text-emerald-400 border border-emerald-800/50' : 'bg-rose-950/80 text-rose-400 border border-rose-800/50'
          }`}
        >
          {isUp ? <TrendingUp size={11} /> : <TrendingDown size={11} />}
          <span>{isUp ? '+' : ''}{Number(change).toFixed(2)}</span>
          <span>({isUp ? '+' : ''}{Number(changePct).toFixed(2)}%)</span>
        </span>
      </div>
    );
  };

  return (
    <header className="app-header bg-[#f4f6fa] border-b border-slate-800 sticky top-0 z-40 select-none">
      {/* Top Main Bar */}
      <div className="header-top px-3 sm:px-4 py-2 sm:py-2.5 flex flex-wrap items-center justify-between gap-2 sm:gap-3">
        {/* Brand & Mode */}
        <div className="header-brand flex items-center gap-4">
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded-lg bg-gradient-to-tr from-cyan-600 via-blue-600 to-indigo-600 flex items-center justify-center shadow-lg shadow-cyan-900/30">
              <Sparkles className="w-4 h-4 text-ink" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="font-black text-sm tracking-wider text-ink uppercase font-sans">
                  The TradeLab
                </span>
                <span className="text-[10px] uppercase font-bold tracking-widest px-1.5 py-0.5 rounded bg-cyan-950 text-cyan-400 border border-cyan-800/60">
                  Paper Sim
                </span>
              </div>
              <p className="hidden sm:block text-[10px] text-slate-400 tracking-tight font-medium">
                Institutional Paper Trading Engine
              </p>
            </div>
          </div>

          {/* Mode Pill */}
          <div className="flex items-center">
            {isReplay ? (
              <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-amber-950/70 border border-amber-500/50 text-amber-300 text-xs font-semibold animate-pulse">
                <PlayCircle size={14} className="text-amber-400" />
                <span>REPLAY MODE ({replayState.current_date || 'Historical'})</span>
              </div>
            ) : !feedInfo.marketOpen || feedInfo.source === 'live' ? (
              <div
                className={`flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-[11px] sm:text-xs font-semibold ${
                  feedInfo.marketOpen
                    ? (feedInfo.broker?.connected ? 'bg-emerald-950/60 border-emerald-500/40 text-emerald-300' : 'bg-cyan-950/60 border-cyan-500/40 text-cyan-300')
                    : 'bg-slate-900 border-slate-600/60 text-slate-300'
                }`}
                title={
                  `Feed: ${feedInfo.broker?.connected ? 'WebSocket' : 'REST'} · Connected: ${feedInfo.broker?.connected ? 'Yes' : 'No'} · Reconnects: ${feedInfo.broker?.reconnects ?? 0} · Age: ${feedInfo.broker?.last_tick_age_seconds ?? '—'}s · Exchange: ${feedInfo.broker?.last_exchange_timestamp || '—'}`
                }
              >
                <span className="relative flex h-2 w-2">
                  {feedInfo.marketOpen && (
                    <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75"></span>
                  )}
                  <span
                    className={`relative inline-flex rounded-full h-2 w-2 ${
                      feedInfo.marketOpen ? 'bg-emerald-500' : 'bg-slate-500'
                    }`}
                  ></span>
                </span>
                <span>
                  {!feedInfo.marketOpen
                    ? 'MARKET CLOSED'
                    : feedInfo.broker?.connected
                    ? `LIVE · WS (${feedInfo.broker?.last_tick_age_seconds ?? 0}s)`
                    : 'LIVE · REST'}
                </span>
              </div>
            ) : (
              <div
                className="flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-amber-950/70 border border-amber-500/60 text-amber-300 text-[11px] sm:text-xs font-semibold"
                title={`Source: ${feedInfo.source || 'unavailable'} · Stream: ${feedInfo.broker?.connected ? 'connected' : 'disconnected'} · Reconnects: ${feedInfo.broker?.reconnects ?? 0}`}
              >
                <span>⚠</span>
                <span>
                  {feedInfo.source === 'simulated'
                    ? 'SIMULATED'
                    : feedInfo.source === 'stale'
                    ? 'STALE'
                    : feedInfo.broker?.connected === false && feedInfo.source === 'unavailable'
                    ? 'DISCONNECTED · UNAVAILABLE'
                    : 'DELAYED / UNAVAILABLE'}
                </span>
              </div>
            )}
          </div>
        </div>

        {/* Center Live Indices Ribbon */}
        <div className="header-tickers-desktop hidden lg:flex items-center gap-2.5">
          {renderTicker('NIFTY', 'NIFTY 50', 24980)}
        </div>

        {/* Right Wallet & Actions */}
        <div className="header-actions flex items-center gap-2 sm:gap-3">
          {/* Virtual Wallet */}
          <div className="header-wallet flex items-center gap-2 sm:gap-3 px-2 sm:px-3 py-1 sm:py-1.5 bg-slate-900/90 rounded-xl border border-slate-800 shadow-inner">
            <div className="flex items-center gap-1.5 text-slate-400 text-xs">
              <Wallet size={13} className="text-cyan-400 shrink-0" />
              <div className="flex flex-col">
                <span className="text-[8px] sm:text-[9px] uppercase tracking-wider text-slate-400 font-semibold" title="Cash + used margin + unrealized P&L">Capital / Equity</span>
                <span className="font-mono font-bold text-ink text-[11px] sm:text-xs num-tabular">
                  {capital == null ? '—' : `${capital < 0 ? '−' : ''}${money(capital)}`}
                </span>
              </div>
            </div>

            <div className="h-5 sm:h-6 w-px bg-slate-800" />

            <div className="flex flex-col text-right">
              <span className="text-[8px] sm:text-[9px] uppercase tracking-wider text-slate-400 font-semibold" title="Account equity minus starting capital">Account P&L</span>
              <span
                className={`font-mono font-bold text-[11px] sm:text-xs num-tabular ${
                  netPnl == null ? 'text-slate-400' : netPnl >= 0 ? 'text-emerald-400' : 'text-rose-400'
                }`}
              >
                {netPnl == null ? '—' : signedMoney(netPnl)}
              </span>
            </div>
          </div>

          <div className="header-wallet-details flex flex-col text-[10px] leading-tight text-slate-400" title="Available cash is separate from equity; margin is reserved for open trades.">
            <span>Available cash <b className="text-ink">{cash == null ? '—' : `${cash < 0 ? '−' : ''}${money(cash)}`}</b></span>
            <span>Margin used <b className="text-ink">{margin == null ? '—' : money(margin)}</b></span>
            <span>Trade P&amp;L <b className={tradePnl == null ? 'text-slate-400' : tradePnl >= 0 ? 'text-emerald-600' : 'text-rose-600'}>{tradePnl == null ? '—' : signedMoney(tradePnl)}</b></span>
            {Math.abs(marginDiscrepancy) >= 0.01 && <span className="text-amber-700 font-semibold" title="Stored reserve differs from active trade premiums. The displayed margin is derived from active positions; historical cash is not automatically repaired.">Stored margin mismatch: {signedMoney(marginDiscrepancy)}</span>}
            {Math.abs(balanceDifference) >= 0.01 && <span className="text-amber-700 font-semibold" title="Stored wallet and trade ledger differ. This may be due to older resets or accounting discrepancies. No balance has been changed.">Unreconciled balance: {signedMoney(balanceDifference)}</span>}
          </div>

          {/* AI Daily Trading Report Button */}
          <button
            onClick={onOpenReport}
            className="px-2.5 py-1.5 rounded-lg bg-gradient-to-r from-purple-900/60 to-indigo-900/60 hover:from-purple-800 hover:to-indigo-800 text-purple-200 hover:text-white transition-all border border-purple-700/50 flex items-center gap-1.5 text-xs font-semibold shadow-sm"
            title="AI Daily Trading Report & Performance Audit"
          >
            <Sparkles size={13} className="text-amber-300" />
            <span className="hidden sm:inline">Daily Report</span>
          </button>

          {/* Shortcuts Guide Button */}
          <button
            onClick={onOpenShortcuts}
            className="hidden sm:flex p-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-ink transition-colors border border-slate-700 items-center justify-center text-xs"
            title="Keyboard Shortcuts (?)"
          >
            <Keyboard size={14} />
          </button>

          {/* Sound Mute/Unmute Toggle Button */}
          <button
            onClick={toggleSound}
            className="hidden sm:flex p-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-ink transition-colors border border-slate-700 items-center justify-center text-xs"
            title={isMuted ? "Unmute Audio Feedback" : "Mute Audio Feedback"}
          >
            {isMuted ? <VolumeX size={14} className="text-slate-500" /> : <Volume2 size={14} className="text-cyan-400" />}
          </button>


          {/* User Auth Profile / Sign In */}
          {isAuthenticated && user ? (
            <div className="relative">
              <button
                onClick={() => setShowUserDropdown(!showUserDropdown)}
                className="flex items-center gap-2 px-2.5 py-1.5 rounded-xl bg-slate-900 border border-slate-700/80 hover:border-cyan-500/50 text-xs transition-all shadow-inner"
                title={`Logged in as ${user.username}`}
              >
                {user.avatar_url ? (
                  <img
                    src={user.avatar_url}
                    alt={user.username}
                    referrerPolicy="no-referrer"
                    className="w-5 h-5 rounded-full object-cover ring-1 ring-cyan-500/50 shrink-0"
                    onError={(e) => {
                      e.currentTarget.style.display = 'none';
                      const fallback = e.currentTarget.parentElement?.querySelector('.avatar-fallback');
                      if (fallback) fallback.classList.remove('hidden');
                    }}
                  />
                ) : null}
                <div
                  className={`avatar-fallback w-5 h-5 rounded-full bg-gradient-to-tr from-cyan-600 to-blue-600 text-white font-bold flex items-center justify-center text-[10px] shadow-sm shrink-0 ${
                    user.avatar_url ? 'hidden' : ''
                  }`}
                >
                  {user.username ? user.username[0].toUpperCase() : 'U'}
                </div>
                <span className="font-semibold text-slate-200 tracking-wide max-w-[90px] truncate hidden sm:inline">
                  {user.username}
                </span>
                <ChevronDown size={13} className="text-slate-400" />
              </button>

              {showUserDropdown && (
                <div
                  className="absolute right-0 mt-2 w-52 bg-[#ffffff] border border-slate-800 rounded-xl shadow-2xl shadow-black/80 py-1.5 z-50 text-xs"
                  onClick={() => setShowUserDropdown(false)}
                >
                  <div className="px-3 py-2 border-b border-slate-800 flex items-center gap-2.5">
                    {user.avatar_url ? (
                      <img
                        src={user.avatar_url}
                        alt={user.username}
                        referrerPolicy="no-referrer"
                        className="w-8 h-8 rounded-full object-cover ring-1 ring-cyan-500/50 shrink-0"
                        onError={(e) => {
                          e.currentTarget.style.display = 'none';
                        }}
                      />
                    ) : (
                      <div className="w-8 h-8 rounded-full bg-gradient-to-tr from-cyan-600 to-blue-600 text-white font-bold flex items-center justify-center text-xs shrink-0">
                        {user.username ? user.username[0].toUpperCase() : 'U'}
                      </div>
                    )}
                    <div className="min-w-0 flex-1">
                      <p className="text-[10px] text-slate-400 font-medium uppercase tracking-wider">Signed in as</p>
                      <p className="font-semibold text-ink truncate">{user.username}</p>
                      <p className="text-[10px] text-cyan-400 truncate">{user.email}</p>
                    </div>
                  </div>
                  <button
                    onClick={() => {
                      logout();
                      setShowUserDropdown(false);
                    }}
                    className="w-full text-left px-3 py-2 text-rose-400 hover:bg-slate-900 flex items-center gap-2 transition-colors font-medium"
                  >
                    <LogOut size={13} />
                    <span>Sign Out</span>
                  </button>
                </div>
              )}
            </div>
          ) : (
            <button
              onClick={() => onOpenAuth('login')}
              className="px-3 py-1.5 rounded-xl bg-gradient-to-r from-cyan-600 to-blue-600 hover:from-cyan-500 hover:to-blue-500 text-white transition-all shadow-md shadow-cyan-950/60 flex items-center gap-1.5 text-xs font-bold tracking-wide"
              title="Sign in or register to persist trading journal"
            >
              <LogIn size={13} />
              <span>Sign In</span>
            </button>
          )}
        </div>
      </div>

      {/* Mobile Live Indices Ribbon (< lg screens) */}
      <div className="header-tickers-mobile flex lg:hidden items-center gap-2 px-3 py-1 bg-[#eef1f6] border-t border-slate-800/60 overflow-x-auto scrollbar-none text-xs">
        {renderTicker('NIFTY', 'NIFTY 50', 24980)}
      </div>

      {/* Sub-bar: Navigation Tabs & Mobile Ticker */}
      <div className="header-nav px-3 sm:px-4 py-1.5 bg-slate-950/90 border-t border-slate-800/80 flex items-center justify-between gap-2 overflow-x-auto scrollbar-none">
        <div className="hidden md:flex items-center gap-1 text-xs shrink-0">
          <button
            onClick={() => setActiveTab('terminal')}
            className={`px-3 py-1.5 rounded-lg font-semibold flex items-center gap-1.5 transition-all ${
              activeTab === 'terminal'
                ? 'bg-cyan-600 text-white shadow-lg shadow-cyan-900/40'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-900'
            }`}
          >
            <Activity size={14} />
            <span>NIFTY 50</span>
          </button>


          <button
            onClick={() => setActiveTab('pnl')}
            className={`px-3 py-1.5 rounded-lg font-semibold flex items-center gap-1.5 transition-all ${
              activeTab === 'pnl'
                ? 'bg-cyan-600 text-white shadow-lg shadow-cyan-900/40'
                : 'text-slate-400 hover:text-slate-200 hover:bg-slate-900'
            }`}
          >
            <Calendar size={14} />
            <span>P&L Journal</span>
          </button>

          <button onClick={() => setActiveTab('mcx')} className={`px-3 py-1.5 rounded-lg font-semibold ${activeTab === 'mcx' ? 'bg-cyan-600 text-white' : 'text-slate-400 hover:text-slate-200 hover:bg-slate-900'}`}>MCX Crude Oil</button>

        </div>

        {/* Mobile / Compact Mode Replay Toggle */}
        <div className="flex items-center gap-2">
          {!isReplay ? (
            <button
              onClick={onOpenReplay}
              className="px-2.5 py-1 rounded bg-amber-950/70 hover:bg-amber-900/80 border border-amber-600/50 text-amber-300 text-xs font-semibold flex items-center gap-1.5 transition-colors"
            >
              <PlayCircle size={13} />
              <span>Historical Replay</span>
            </button>
          ) : (
            <span className="text-[11px] font-mono text-amber-400 bg-amber-950/50 px-2 py-0.5 rounded border border-amber-800">
              Replay Active: {replayState.current_time || '09:15:00'}
            </span>
          )}
        </div>
      </div>
    </header>
  );
}
