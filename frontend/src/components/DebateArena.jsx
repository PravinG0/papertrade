import { refreshSavedDebate, latestCoversSession } from '../utils/debateRefresh';
import { canConfirmSmallCapital } from '../utils/smallCapitalEntry';
import { usePageVisible, schedulerPollInterval } from '../utils/pollingPolicy';
import React, { useState, useEffect, useCallback, useRef } from 'react';
import { createPortal } from 'react-dom';
import { useAuth } from '../context/AuthContext';
import {
  Brain,
  TrendingUp,
  TrendingDown,
  Scale,
  Target,
  Shield,
  Zap,
  RefreshCw,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Timer,
  Layers,
  History,
  Activity,
  ArrowUpCircle,
  ArrowDownCircle,
  MinusCircle,
  Sparkles,
  ChevronRight,
  ShoppingCart,
  Percent,
  Loader2,
} from 'lucide-react';
import api from '../api';
import {
  runDebate,
  getLatestDebate,
  getDebateHistory,
  executeDebateVerdict,
  startScheduler,
  stopScheduler,
  getSchedulerStatus,
} from '../api';

function ConvictionTugOfWar({ bullScore = 0, bearScore = 0 }) {
  const bull = Number(bullScore) || 0;
  const bear = Number(bearScore) || 0;
  const total = bull + bear;

  const bullPct = total > 0 ? Math.round((bull / total) * 100) : 50;
  const bearPct = total > 0 ? 100 - bullPct : 50;

  const diff = bull - bear;
  let edgeText = 'Neutral Conviction Balance';
  let edgeColor = 'text-amber-400';

  if (diff >= 2) {
    edgeText = `Bull Dominance (+${diff.toFixed(1)} pts)`;
    edgeColor = 'text-emerald-400';
  } else if (diff <= -2) {
    edgeText = `Bear Dominance (+${Math.abs(diff).toFixed(1)} pts)`;
    edgeColor = 'text-rose-400';
  } else if (diff > 0) {
    edgeText = `Slight Bullish Tilt (${bull}/10)`;
    edgeColor = 'text-emerald-300';
  } else if (diff < 0) {
    edgeText = `Slight Bearish Tilt (${bear}/10)`;
    edgeColor = 'text-rose-300';
  }

  return (
    <div className="bg-[#ffffff]/90 backdrop-blur-md border border-slate-800/80 rounded-2xl p-4 sm:p-5 shadow-lg space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <div className="w-8 h-8 rounded-lg bg-indigo-500/10 border border-indigo-500/20 flex items-center justify-center text-indigo-400">
            <Scale size={16} />
          </div>
          <div>
            <h3 className="text-xs sm:text-sm font-bold text-ink tracking-wide">
              Conviction Tug-of-War
            </h3>
            <p className="text-[10px] text-slate-400">
              Adversarial conviction balance between Bull & Bear quantitative models
            </p>
          </div>
        </div>

        <span className={`text-xs font-bold font-mono px-2.5 py-1 rounded-md bg-slate-900 border border-slate-800 ${edgeColor}`}>
          {edgeText}
        </span>
      </div>

      <div className="space-y-2">
        <div className="flex items-center justify-between text-xs font-mono font-bold tabular-nums">
          <div className="flex items-center gap-1.5 text-emerald-400">
            <span>🐂 Bull Agent</span>
            <span className="px-1.5 py-0.5 rounded bg-emerald-950/80 border border-emerald-800/60 text-[11px]">
              {bull.toFixed(1)}/10 ({bullPct}%)
            </span>
          </div>

          <div className="flex items-center gap-1.5 text-rose-400">
            <span className="px-1.5 py-0.5 rounded bg-rose-950/80 border border-rose-800/60 text-[11px]">
              ({bearPct}%) {bear.toFixed(1)}/10
            </span>
            <span>Bear Agent 🐻</span>
          </div>
        </div>

        <div className="relative h-3.5 bg-slate-950 rounded-full overflow-hidden p-0.5 border border-slate-800 flex shadow-inner">
          <div
            className="h-full bg-gradient-to-r from-emerald-600 to-emerald-400 rounded-l-full transition-all duration-700 ease-out"
            style={{ width: `${bullPct}%` }}
          />
          <div className="w-1 h-full bg-white/50 shadow-sm z-10 -ml-0.5" />
          <div
            className="h-full bg-gradient-to-l from-rose-600 to-rose-400 rounded-r-full transition-all duration-700 ease-out"
            style={{ width: `${bearPct}%` }}
          />
        </div>
      </div>
    </div>
  );
}

function MarketMatrixBar({ snapshot, isArchived = false, debateTimestamp = null }) {
  if (!snapshot) return null;

  const dataStatus = String(snapshot.data_status || 'unknown').toLowerCase();
  const todayIst = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' });
  const tsStr = String(debateTimestamp || snapshot.timestamp || '');
  const isHistoricalSession = Boolean(isArchived || (tsStr && !tsStr.startsWith(todayIst)));
  let isOutdatedSnapshot = false;
  if (tsStr && !isHistoricalSession) {
    const parsedMs = Date.parse(tsStr.replace(' IST', '+05:30').replace(' ', 'T'));
    if (Number.isFinite(parsedMs) && Date.now() - parsedMs > 10 * 60 * 1000) {
      isOutdatedSnapshot = true;
    }
  }
  const effectiveStatus = ['live', 'cached'].includes(dataStatus)
    ? (isHistoricalSession ? 'historical_live' : isOutdatedSnapshot ? 'outdated_snapshot' : dataStatus)
    : dataStatus;
  const statusStyles = {
    recorded_test: 'bg-[#fffbeb] text-[#92400e] border-[#f59e0b]',
    live: 'bg-emerald-950 text-emerald-300 border-emerald-700/60',
    historical_live: 'bg-slate-900 text-slate-300 border-slate-700/60',
    outdated_snapshot: 'bg-amber-950 text-amber-300 border-amber-700/60',
    cached: 'bg-cyan-950 text-cyan-300 border-cyan-700/60',
    stale: 'bg-amber-950 text-amber-300 border-amber-700/60',
    simulated: 'bg-purple-950 text-purple-300 border-purple-700/60',
    unavailable: 'bg-rose-950 text-rose-300 border-rose-700/60',
    unknown: 'bg-slate-900 text-slate-300 border-slate-700/60',
  };
  const statusLabel = {
    recorded_test: 'OFF-MARKET TEST · RECORDED DATA',
    live: 'RECORDED LIVE SNAPSHOT',
    historical_live: 'RECORDED LIVE',
    outdated_snapshot: 'RECORDED SNAPSHOT (OUTDATED)',
    cached: 'RECORDED CACHE SNAPSHOT',
    stale: 'STALE DATA',
    simulated: 'SIMULATED',
    unavailable: 'UNAVAILABLE',
    unknown: 'SNAPSHOT',
  }[effectiveStatus] || dataStatus.toUpperCase();

  return (
    <div className="bg-[#f4f6fa]/90 border border-slate-800/90 rounded-xl p-3 text-xs space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 pb-1.5 border-b border-slate-800/70">
        <div className="flex flex-wrap items-center gap-2">
          <span className={`px-2 py-0.5 rounded-md border font-mono text-[10px] font-bold ${statusStyles[effectiveStatus] || statusStyles.unknown}`}>
            {statusLabel}
          </span>
          {snapshot.data_quality?.analysis_only && <span className="rounded border border-[#f59e0b] bg-[#fffbeb] px-2 py-0.5 font-mono text-[10px] font-bold text-[#92400e]">{snapshot.data_quality?.mode === "RECORDED_TEST" ? "OFF-MARKET TEST · ANALYSIS ONLY" : "PARTIAL DATA · ANALYSIS ONLY"}</span>}
          {snapshot.candle_provenance === "mixed_observed_websocket" && <span className="text-amber-700 font-semibold">{snapshot.data_quality?.websocket_paper_eligible ? "Observed WebSocket candles (paper-eligible, not broker-confirmed)" : "Contains observed WebSocket candles (paper analysis)"}</span>}
          <span className={`px-2 py-0.5 rounded-md border font-mono text-[10px] font-bold ${
            isArchived
              ? 'bg-amber-950 text-amber-300 border-amber-700/60'
              : 'bg-slate-900 text-slate-300 border-slate-700/60'
          }`}>
            {isArchived ? 'PREVIOUS DEBATE INDICATORS' : 'LAST DEBATE INDICATORS'}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-[11px] font-mono text-slate-300">
          {snapshot.last_candle_ist && (
            <span>Last candle: <strong className="text-ink">{snapshot.last_candle_ist}</strong></span>
          )}
          {(debateTimestamp || snapshot.timestamp) && (
            <span>Snapshot: <strong className="text-ink">{debateTimestamp || snapshot.timestamp}</strong></span>
          )}
        </div>
      </div>
      <div className="overflow-x-auto">
      <div className="debate-metrics flex items-center justify-between gap-4 min-w-[760px]">
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">{dataStatus === "recorded_test" ? "Recorded close" : "Spot"}</span>
          <span className="font-mono font-bold text-ink text-xs">₹{snapshot.spot_price?.toFixed(2)}</span>
        </div>
        <div className="h-3 w-px bg-slate-800" />
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">EMA 20/50</span>
          <span className="font-mono font-medium text-cyan-300 text-xs">
            {snapshot.ema_20?.toFixed(1)} / {snapshot.ema_50?.toFixed(1)}
          </span>
        </div>
        <div className="h-3 w-px bg-slate-800" />
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">VWAP</span>
          <span className="font-mono font-medium text-indigo-300 text-xs">{snapshot.vwap == null ? 'UNAVAILABLE' : `₹${snapshot.vwap.toFixed(1)}`}</span>
        </div>
        <div className="h-3 w-px bg-slate-800" />
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">RSI (14)</span>
          <span className={`font-mono font-bold text-xs ${snapshot.rsi > 60 ? 'text-emerald-400' : snapshot.rsi < 40 ? 'text-rose-400' : 'text-slate-300'}`}>
            {snapshot.rsi?.toFixed(1)}
          </span>
        </div>
        <div className="h-3 w-px bg-slate-800" />
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">PCR</span>
          <span className={`font-mono font-bold text-xs ${snapshot.pcr >= 1.0 ? 'text-emerald-400' : 'text-rose-400'}`}>
            {snapshot.pcr?.toFixed(2) ?? '—'}
          </span>
        </div>
        <div className="h-3 w-px bg-slate-800" />
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">CPR</span>
          <span className="font-mono text-amber-400 text-[11px] font-bold">
            {snapshot.cpr_width_type === 'NARROW_TRENDING' ? '⚡ NARROW' : snapshot.cpr_width_type === 'WIDE_RANGEBOUND' ? '↔ WIDE' : '—'}
          </span>
        </div>
        <div className="h-3 w-px bg-slate-800" />
        <div className="flex items-center gap-1.5">
          <span className="text-slate-400 uppercase text-[10px] font-semibold">OI Walls</span>
          <span className="font-mono text-slate-300 text-[11px]">
            <span className="text-rose-400">C:{snapshot.call_oi_wall || '—'}</span> | <span className="text-emerald-400">P:{snapshot.put_oi_wall || '—'}</span>
          </span>
        </div>
      </div>
      </div>
    </div>
  );
}

/** Shows what happened to a debate's trade: skipped, open, target hit, stop-loss hit ... */
function OutcomeBadge({ sess }) {
  const o = sess.outcome;
  if (!sess.executed) {
    return sess.skip_reason ? (
      <span className="text-[10px] text-amber-400 font-medium">⏭ Not traded: {sess.skip_reason}</span>
    ) : null;
  }
  const tag = sess.auto_executed ? 'auto' : 'manual';
  if (!o) {
    return <span className="text-[10px] text-cyan-400 font-medium">⚡ Trade executed ({tag})</span>;
  }
  const pnl = Number(o.pnl || 0);
  const isOpen = o.status === 'OPEN' || o.status === 'ACTIVE';
  const reason = isOpen
    ? 'OPEN'
    : o.exit_reason === 'TARGET_HIT'
    ? '🎯 TARGET HIT'
    : o.exit_reason === 'STOP_LOSS_HIT'
    ? '🛑 STOP-LOSS HIT'
    : (o.exit_reason || 'CLOSED').replace(/_/g, ' ');
  const fmt = (v) => (v === null || v === undefined ? '-' : Number(v).toFixed(2));
  return (
    <div className="mt-1 pt-1.5 border-t border-slate-800 space-y-1">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[10px] font-bold text-slate-200 truncate">{sess.exec_symbol || 'Trade'}</span>
        <span className="text-[10px] font-bold text-slate-300">{reason}</span>
      </div>
      <div className="flex items-center justify-between text-[10px] font-mono text-slate-400">
        <span>
          {fmt(o.entry_price)} → {isOpen ? fmt(o.ltp) : fmt(o.exit_price)}
        </span>
        <span className={`font-bold ${pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
          {pnl >= 0 ? '+' : ''}₹{pnl.toFixed(0)}
        </span>
      </div>
      <div className="text-[9px] text-slate-500 font-mono">
        SL {fmt(o.stop_loss)} · TGT {fmt(o.target)} · {tag}
      </div>
    </div>
  );
}

export default function DebateArena({
  selectedIndex = 'NIFTY',
  onSelectIndex = () => {},
  autoExecutionAllowed = false,
  onExecuteTrade = null,
  onTradeChanged = () => {},
  onOpenHistory = () => {},
  onOpenChat = () => {},
  historyVisible = false,
  chatVisible = true,
  marketOpen = false,
  mainWalletCapital = null,
}) {
  const { isAuthenticated } = useAuth();
  const mainSmallWallet = Number(mainWalletCapital) === 5000;
  const pageVisible = usePageVisible();
  const viewVisible = pageVisible && (chatVisible || historyVisible);
  const historyVisibleRef = useRef(historyVisible && pageVisible);
  historyVisibleRef.current = historyVisible && pageVisible;
  const chatVisibleRef = useRef(chatVisible && pageVisible);
  chatVisibleRef.current = chatVisible && pageVisible;
  const schedulerBusyRef = useRef(false);
  const [currentSymbol, setCurrentSymbol] = useState(selectedIndex || 'NIFTY');
  const [latestDebate, setDebate] = useState(null);
  const [archivedDebate, setArchivedDebate] = useState(null);
  const debate = archivedDebate || latestDebate;
  const [loading, setLoading] = useState(false);
  const [jobStage, setJobStage] = useState('');
  const [jobDetails, setJobDetails] = useState(null);
  const [history, setHistory] = useState([]);
  const [moreHistory,setMoreHistory] = useState(false);
  const historyOffset = useRef(0);
  const [historyError, setHistoryError] = useState(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [executing, setExecuting] = useState(false);
  const [errorMsg, setErrorMsg] = useState(null);

  // Auto-Debate Scheduler State
  const [schedulerRunning, setSchedulerRunning] = useState(false);
  const [schedulerInterval, setSchedulerInterval] = useState(5);
  const [autoExecute, setAutoExecute] = useState(false);
  const [nextRunTime, setNextRunTime] = useState(null);
  const [runCount, setRunCount] = useState(0);
  const [countdownText, setCountdownText] = useState('');
  const [schedulerLoading, setSchedulerLoading] = useState(false);

  const lastSessionRef = useRef({ chat: null, history: null });
  const latestBusyRef = useRef(false);
  const manualDebateBusyRef = useRef(false);
  const latestRequestRef = useRef(0);
  const historyBusyRef = useRef(false);
  const lastDebateTriggerRef = useRef(0);
  const symbolRef = useRef(currentSymbol);
  symbolRef.current = currentSymbol;
  const [marketHoursOnly, setMarketHoursOnly] = useState(true);
  const [schedulerInfo, setSchedulerInfo] = useState({});
  const [retryCooldownSec, setRetryCooldownSec] = useState(0);
  const [shadowSummary, setShadowSummary] = useState(null);
  const [walletLoadState, setWalletLoadState] = useState("idle");
  const [riskConfig, setRiskConfig] = useState(null);
  const [riskSaving, setRiskSaving] = useState(false);
  const [smallEntryPending, setSmallEntryPending] = useState(false);
  const smallEntryPendingRef = useRef(false);
  const [smallEntryNotice, setSmallEntryNotice] = useState(null);
  const [smallEntryEntered, setSmallEntryEntered] = useState({});
  const [smallEntryNow, setSmallEntryNow] = useState(() => Date.now());

  useEffect(() => {
    if (mainSmallWallet || !debate?.quantitative_validation?.small_capital?.eligible || archivedDebate) return;
    setSmallEntryNow(Date.now());
    const timer = setInterval(() => setSmallEntryNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [debate?.id, debate?.quantitative_validation?.small_capital?.eligible, archivedDebate, mainSmallWallet]);


  const loadShadowAndRisk = useCallback(async () => {
    setWalletLoadState('loading');
    const [summary, risk] = await Promise.allSettled([api.get('/shadow/summary'), api.get('/risk/settings')]);
    if (summary.status === 'fulfilled') {
      setShadowSummary(summary.value.data || null);
      setWalletLoadState(summary.value.data?.small_capital ? 'ready' : 'unavailable');
    } else {
      setWalletLoadState('unavailable');
    }
    if (risk.status === 'fulfilled') setRiskConfig(risk.value.data || null);
  }, []);

  useEffect(() => {
    if (isAuthenticated && chatVisible && pageVisible) loadShadowAndRisk();
  }, [isAuthenticated, chatVisible, pageVisible, debate?.id, loadShadowAndRisk]);

  const handleSaveRisk = async (patch) => {
    if (!isAuthenticated) return;
    setRiskSaving(true);
    try {
      const res = await api.put('/risk/settings', patch);
      setRiskConfig(res.data || null);
    } finally {
      setRiskSaving(false);
    }
  };

  useEffect(() => {
    if (retryCooldownSec <= 0) return undefined;
    const timer = setTimeout(() => setRetryCooldownSec((prev) => Math.max(0, prev - 1)), 1000);
    return () => clearTimeout(timer);
  }, [retryCooldownSec]);

  // Sync internal symbol if parent prop changes
  useEffect(() => {
    if (selectedIndex && selectedIndex !== currentSymbol) {
      setArchivedDebate(null);
      setCurrentSymbol(selectedIndex);
    }
  }, [selectedIndex]);

  // Load latest debate on mount or symbol change
  const fetchLatest = useCallback(async (sym, background = false, expectedId = null, completedAt = null) => {
    if (sym !== symbolRef.current || manualDebateBusyRef.current || (background && latestBusyRef.current)) return false;
    latestBusyRef.current = true;
    const request = ++latestRequestRef.current;
    try {
      setLoading(true);
      setErrorMsg(null);
      const res = await getLatestDebate(sym);
      if (request === latestRequestRef.current && sym === symbolRef.current) {
        if (expectedId && !latestCoversSession(res.data, expectedId, completedAt)) return false;
        setDebate(res.data || null);
        return true;
      }
      return false;
    } catch (err) {
      console.warn('Could not refresh latest debate:', err);
      return false;
    } finally {
      if (request === latestRequestRef.current) {
        latestBusyRef.current = false;
        setLoading(false);
        setJobStage('');
      }
    }
  }, []);

  const fetchHistoryList = useCallback(async (append = false, expectedId = null) => {
    if (historyBusyRef.current) return false;
    historyBusyRef.current = true;
    setHistoryLoading(true);
    try {
      const next = append === true;
      const offset = next ? historyOffset.current : 0;
      const res = await getDebateHistory(25, offset);
      setHistoryError(null);
      if (Array.isArray(res.data)) {
        if (expectedId && !res.data.some(item => item.id === expectedId)) return false;
        historyOffset.current = offset + res.data.length;
        setMoreHistory(res.data.length === 25);
        setHistory(prev => next ? [...prev, ...res.data.filter(item => !prev.some(old => old.id === item.id))] : res.data);
        return true;
      }
      return false;
    } catch (err) {
      setHistoryError('Unable to load debate history. Please retry.');
      console.warn('Failed to fetch debate history:', err);
      return false;
    } finally { historyBusyRef.current = false; setHistoryLoading(false); }
  }, []);

  useEffect(() => {
    if (!pageVisible || !chatVisible) return;
    setDebate(prev => prev?.symbol === currentSymbol ? prev : null);
    fetchLatest(currentSymbol);
  }, [currentSymbol, fetchLatest, isAuthenticated, pageVisible, chatVisible]);

  // Sync scheduler status from backend
  const checkSchedulerStatus = useCallback(async () => {
    if (schedulerBusyRef.current) return null;
    schedulerBusyRef.current = true;
    try {
      const res = await getSchedulerStatus();
      if (res.data) {
        const s = res.data;
        const isRun = Boolean(s.is_running);
        setSchedulerRunning(isRun);
        if (s.interval_minutes) setSchedulerInterval(s.interval_minutes);
        if (s.auto_execute !== undefined) setAutoExecute(Boolean(s.auto_execute));
        setNextRunTime(s.next_run || null);
        setRunCount(s.run_count || 0);
        if (s.market_hours_only !== undefined) setMarketHoursOnly(Boolean(s.market_hours_only));
        setSchedulerInfo({
          status_text: s.status_text,
          last_error: s.last_error,
          is_debating: s.is_debating,
          market_open: s.market_open,
          debate_job: s.debate_job,
        });

        // Refresh the debate view + history whenever the scheduler produced a NEW session
        // (also covers the very first run, which the old run-count check skipped)
        await refreshSavedDebate(s.last_session_id, lastSessionRef.current, {
          chat: chatVisibleRef.current && (!s.symbol || s.symbol === symbolRef.current)
            ? () => fetchLatest(symbolRef.current, true, s.last_session_id, s.last_run) : null,
          history: historyVisibleRef.current ? () => fetchHistoryList(false, s.last_session_id) : null,
        });
        return s;
      }
    } catch (err) {
      console.warn('Could not fetch scheduler status:', err);
    } finally { schedulerBusyRef.current = false; }
    return null;
  }, [fetchLatest, fetchHistoryList]);

  // Query on entering the relevant view, then check at a modest rate only
  // while visible. This detects scheduler changes from another device.
  useEffect(() => {
    if (viewVisible) checkSchedulerStatus();
  }, [viewVisible, checkSchedulerStatus, isAuthenticated]);

  useEffect(() => {
    const interval = schedulerPollInterval(viewVisible, schedulerRunning, marketOpen, marketHoursOnly);
    if (!interval) return;
    const timer = setInterval(checkSchedulerStatus, interval);
    return () => clearInterval(timer);
  }, [viewVisible, schedulerRunning, marketOpen, marketHoursOnly, checkSchedulerStatus]);

  // History is fetched when opened or on a new session, not every 10 seconds.
  useEffect(() => {
    if (historyVisible && pageVisible) fetchHistoryList();
  }, [historyVisible, pageVisible, fetchHistoryList, isAuthenticated]);

  // 1-second Countdown Ticker
  useEffect(() => {
    if (!viewVisible || !schedulerRunning || !nextRunTime) {
      setCountdownText('--:--');
      return;
    }

    const updateTicker = () => {
      const targetMs = new Date(nextRunTime).getTime();
      const nowMs = Date.now();
      const diffSec = Math.floor((targetMs - nowMs) / 1000);

      if (diffSec <= 0) {
        setCountdownText(schedulerInfo.is_debating ? 'Debating...' : 'Starting...');
        return;
      }

      const mins = Math.floor(diffSec / 60);
      const secs = diffSec % 60;
      setCountdownText(`${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`);
    };

    updateTicker();
    const ticker = setInterval(updateTicker, 1000);
    return () => clearInterval(ticker);
  }, [viewVisible, schedulerRunning, nextRunTime, schedulerInfo.is_debating]);

  // Toggle Auto-Debate ON/OFF
  const handleToggleScheduler = async () => {
    setSchedulerLoading(true);
    setErrorMsg(null);
    try {
      if (schedulerRunning) {
        const res = await stopScheduler();
        if (res.data?.scheduler) {
          setSchedulerRunning(false);
          setNextRunTime(null);
        }
      } else {
        const res = await startScheduler({
          interval_minutes: Number(schedulerInterval),
          symbol: currentSymbol,
          auto_execute: Boolean(autoExecute),
          market_hours_only: marketHoursOnly,
        });
        if (res.data?.scheduler) {
          const s = res.data.scheduler;
          setSchedulerRunning(true);
          setNextRunTime(s.next_run);
          setRunCount(s.run_count || 0);
          lastSessionRef.current = { chat: null, history: null };
        }
      }
    } catch (err) {
      const msg = err?.response?.data?.detail || err.message || 'Failed to toggle scheduler';
      setErrorMsg(msg);
    } finally {
      setSchedulerLoading(false);
    }
  };

  // Change interval
  const handleIntervalChange = async (newVal) => {
    const val = Number(newVal);
    setSchedulerInterval(val);
    if (schedulerRunning) {
      setSchedulerLoading(true);
      try {
        const res = await startScheduler({
          interval_minutes: val,
          symbol: currentSymbol,
          auto_execute: Boolean(autoExecute),
          market_hours_only: marketHoursOnly,
        });
        if (res.data?.scheduler) {
          setNextRunTime(res.data.scheduler.next_run);
        }
      } catch (err) {
        console.warn('Failed to update scheduler interval:', err);
      } finally {
        setSchedulerLoading(false);
      }
    }
  };

  // Toggle auto execution of trades
  const handleAutoExecuteToggle = async () => {
    const nextVal = !autoExecute;
    setAutoExecute(nextVal);
    if (schedulerRunning) {
      setSchedulerLoading(true);
      try {
        const res = await startScheduler({
          interval_minutes: Number(schedulerInterval),
          symbol: currentSymbol,
          auto_execute: nextVal,
          market_hours_only: marketHoursOnly,
        });
        if (res.data?.scheduler) {
          setNextRunTime(res.data.scheduler.next_run);
        }
      } catch (err) {
        console.warn('Failed to update scheduler auto-execute mode:', err);
      } finally {
        setSchedulerLoading(false);
      }
    }
  };

  const abortControllerRef = useRef(null);

  // Trigger Live AI Debate (with rapid-click cooldown guard)
  const handleTriggerDebate = async () => {
    if (loading) return;
    const now = Date.now();
    const elapsedMs = now - lastDebateTriggerRef.current;
    if (elapsedMs < 4000) {
      const waitSec = Math.ceil((4000 - elapsedMs) / 1000);
      setRetryCooldownSec(waitSec);
      return;
    }
    lastDebateTriggerRef.current = now;
    setRetryCooldownSec(4);
    setArchivedDebate(null);
    const request = ++latestRequestRef.current;
    abortControllerRef.current?.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;
    manualDebateBusyRef.current = true;
    const symbol = currentSymbol;
    setLoading(true);
    setJobStage('Connecting to debate server...');
    setJobDetails(null);
    setErrorMsg(null);
    try {
      const res = await runDebate(symbol, (job) => {
        if (request === latestRequestRef.current && job) {
          const label = job.status_message || (job.stage ? job.stage.replaceAll('_', ' ') : 'Agents deliberating...');
          setJobStage(`${label}${job.elapsed_sec ? ` (${Math.round(job.elapsed_sec)}s total)` : ''}`);
          setJobDetails({ ...job, session: undefined });
        }
      }, { signal: controller.signal });
      if (res.data) {
        if (request === latestRequestRef.current && symbol === symbolRef.current) setDebate(res.data);
        if (historyVisibleRef.current) await fetchHistoryList();
      }
    } catch (err) {
      if (err?.name === 'AbortError' || err?.code === 'ERR_CANCELED') return;
      const msg = err?.response?.data?.detail || err.message || 'Failed to trigger debate';
      if (request === latestRequestRef.current) setErrorMsg(msg);
    } finally {
      manualDebateBusyRef.current = false;
      latestBusyRef.current = false;
      if (request === latestRequestRef.current) {
        setLoading(false);
        setJobStage('');
      }
    }
  };

  useEffect(() => () => {
    latestRequestRef.current += 1;
    abortControllerRef.current?.abort();
  }, []);

  // 1-Click Judge Trade Execution
  const handleExecuteJudge = async () => {
    if (!debate || archivedDebate || debate.symbol !== currentSymbol) return;
    setExecuting(true);
    setErrorMsg(null);
    try {
      const res = await executeDebateVerdict(debate.id, { lots: 1 });
      if (res.data?.status === 'success') {
        setDebate((prev) =>
          prev
            ? { ...prev, executed: true, position_id: res.data.order?.position_id, exec_symbol: res.data.symbol }
            : prev
        );
        onTradeChanged(
          `Judge trade executed: ${res.data.symbol} @ ${res.data.entry_price} (SL ${res.data.stop_loss} / TGT ${res.data.target})`
        );
        if (historyVisibleRef.current) await fetchHistoryList();
      }
    } catch (err) {
      const msg = err?.response?.data?.detail || err.message || 'Trade execution failed';
      setErrorMsg(msg);
    } finally {
      setExecuting(false);
    }
  };

  // Backing quick trade for Bull or Bear
  const handleBackThesis = async (optionType, strikeVal) => {
    if (!onExecuteTrade || archivedDebate || debate?.symbol !== currentSymbol) return;
    const strikeNum = Number(strikeVal) || (currentSymbol === 'BANKNIFTY' ? 52000 : 24500);
    const entryP = optionType === 'CE' ? 125 : 120;
    const slP = entryP - 25;
    const tgtP = entryP + 38;

    try {
      await onExecuteTrade({
        symbol: `${currentSymbol}${Math.round(strikeNum)}${optionType}`,
        underlying: currentSymbol,
        strike: strikeNum,
        option_type: optionType,
        lots: 1,
        side: 'BUY',
        order_type: 'MARKET',
        price: 0,
        stop_loss_pct: 20,
        target_pct: 30,
      });
    } catch (err) {
      console.error('Quick trade failed:', err);
    }
  };

  const bull = debate?.bull || {};
  const bear = debate?.bear || {};
  const judge = debate?.judge || {};
  const snapshot = debate?.market_snapshot;
  const enteredCurrentSmallTrade = Boolean(smallEntryEntered[debate?.id] ||
    shadowSummary?.small_capital_recent_trades?.some(t => t.debate_id === debate?.id));
  const smallEntryContext = {
    debate, latestDebateId: latestDebate?.id, archived: Boolean(archivedDebate),
    authenticated: isAuthenticated, marketOpen, currentSymbol, alreadyEntered: enteredCurrentSmallTrade,
  };
  const smallEntryEligible = !mainSmallWallet && canConfirmSmallCapital({ ...smallEntryContext, now: smallEntryNow });

  const handleConfirmSmallCapital = async () => {
    if (mainSmallWallet || smallEntryPendingRef.current || !canConfirmSmallCapital(smallEntryContext)) return;
    if (!window.confirm('Confirm a simulated entry in the isolated ₹5,000 PAPER wallet? No real-money order and no effect on your main wallet. The server will recheck the current quote and risk limits.')) return;
    if (!canConfirmSmallCapital(smallEntryContext)) return;
    const id = debate.id;
    smallEntryPendingRef.current = true;
    setSmallEntryPending(true);
    setSmallEntryNotice(null);
    try {
      const response = await api.post(`/shadow/small-capital/${encodeURIComponent(id)}/confirm`);
      if (response.data?.paper_only !== true || !response.data?.trade) {
        setSmallEntryNotice({ id, ok: false, text: 'Unable to verify simulated entry. Refresh the isolated wallet before retrying.' });
      } else {
        setSmallEntryEntered(previous => ({ ...previous, [id]: true }));
        setSmallEntryNotice({ id, ok: true, text: `Paper entry recorded: ${response.data.trade.symbol || 'option contract'} in the isolated wallet.` });
        if (response.data.small_capital) setShadowSummary(previous => ({ ...(previous || {}), small_capital: response.data.small_capital,
          small_capital_recent_trades: [response.data.trade, ...(previous?.small_capital_recent_trades || []).filter(t => t.id !== response.data.trade.id)] }));
      }
    } catch (error) {
      const detail = error?.response?.data?.detail;
      setSmallEntryNotice({ id, ok: false, text: typeof detail === 'string' ? detail : 'Simulated entry not confirmed. Refresh wallet or run a fresh debate before retrying.' });
    } finally {
      await loadShadowAndRisk();
      smallEntryPendingRef.current = false;
      setSmallEntryPending(false);
    }
  };

  const displayedSymbol = debate?.symbol || currentSymbol;
  const isBank = displayedSymbol === 'BANKNIFTY';
  const lotSize = isBank ? 30 : displayedSymbol === 'SENSEX' ? 20 : 65;

  const judgeVerdict = String(judge.verdict || 'NO_TRADE').trim().toUpperCase();
  const isBuyCE = judgeVerdict === 'BUY CE';
  const isBuyPE = judgeVerdict === 'BUY PE';
  const isNoTrade = !isBuyCE && !isBuyPE;
  const hasFallbackAgent = [bull, bear, judge].some((a) => a?.analysis_source === 'fallback');
  const sourceBadge = (src) => {
    if (src === 'gemini') return <span className="px-1.5 py-0.5 rounded bg-purple-950/70 border border-purple-700/60 text-purple-200 text-[9px] font-mono uppercase">Gemini AI</span>;
    if (src === 'fallback') return <span className="px-1.5 py-0.5 rounded bg-amber-950/70 border border-amber-600/60 text-amber-200 text-[9px] font-mono uppercase">Fallback</span>;
    return null;
  };

  return (
    <div className="debate-arena space-y-4 max-w-7xl mx-auto pb-12">
      {/* ── AUTO-DEBATE SCHEDULER CONTROL BAR ── */}
      <div className="bg-[#ffffff]/90 backdrop-blur-md border border-slate-800 rounded-2xl p-3.5 sm:p-4 shadow-xl">
        <div className="flex flex-col lg:flex-row items-start lg:items-center justify-between gap-3 sm:gap-4">
          {/* Left: Auto-Debate Toggle, Active Badge & Interval Selector */}
          <div className="flex flex-wrap items-center gap-2.5 sm:gap-3">
            <button
              onClick={handleToggleScheduler}
              disabled={schedulerLoading}
              className={`flex items-center gap-2 px-4 py-2 rounded-xl font-bold text-xs transition-all duration-200 shadow-md ${
                schedulerRunning
                  ? 'bg-emerald-600 hover:bg-emerald-500 text-white shadow-emerald-950/50 ring-1 ring-emerald-400/40'
                  : 'bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700/80'
              }`}
            >
              <span
                className={`w-2 h-2 rounded-full ${
                  schedulerRunning ? 'bg-emerald-300 animate-pulse' : 'bg-slate-500'
                }`}
              />
              <span>
                {schedulerLoading
                  ? 'Updating...'
                  : schedulerRunning
                  ? 'Auto-Debate: ON'
                  : 'Auto-Debate: OFF'}
              </span>
            </button>

            {/* Active / Standby Status Badge */}
            <div
              className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-semibold ${
                schedulerRunning
                  ? 'bg-emerald-500/10 text-emerald-400 border border-emerald-500/30'
                  : 'bg-slate-900 text-slate-500 border border-slate-800'
              }`}
            >
              <Activity size={13} className={schedulerRunning ? 'animate-pulse' : ''} />
              <span>{schedulerRunning ? 'Active Schedule' : 'Standby'}</span>
            </div>

            {/* Interval Selector */}
            <div className="flex items-center gap-1.5 bg-slate-950 border border-slate-800 rounded-xl px-2.5 py-1 text-xs">
              <Clock size={13} className="text-cyan-400" />
              <span className="text-[11px] text-slate-400 font-medium">Interval:</span>
              <select
                value={schedulerInterval}
                onChange={(e) => handleIntervalChange(e.target.value)}
                disabled={schedulerLoading}
                className="bg-transparent text-ink font-mono font-bold text-xs focus:outline-none cursor-pointer"
              >
                <option value={3} className="bg-slate-900 text-ink">3m</option>
                <option value={5} className="bg-slate-900 text-ink">5m</option>
                <option value={10} className="bg-slate-900 text-ink">10m</option>
                <option value={15} className="bg-slate-900 text-ink">15m</option>
              </select>
            </div>
          </div>

          {/* Right: Countdown, Auto-Execute toggle & Stats Pill */}
          <div className="flex flex-wrap items-center gap-2.5 sm:gap-3">
            {/* Next Run Countdown Display */}
            {schedulerRunning && (
              <div className="flex items-center gap-2 px-3 py-1.5 rounded-xl bg-cyan-950/40 border border-cyan-800/60 font-mono text-xs">
                <Timer size={14} className="text-cyan-400" />
                <span className="text-slate-300">Next run in:</span>
                <span className="font-bold text-cyan-300 tracking-wider">
                  {countdownText || '--:--'}
                </span>
              </div>
            )}

            {/* Auto-Execute Toggle */}
            <label
              className={`flex items-center gap-2 select-none bg-slate-950 border border-slate-800 rounded-xl px-3 py-1.5 transition-colors ${autoExecutionAllowed ? 'cursor-pointer hover:border-slate-700' : 'opacity-70 cursor-not-allowed'}`}
              title={autoExecutionAllowed ? (currentSymbol === 'NIFTY' ? 'Automatically execute eligible NIFTY paper Judge trades after live data, AI completeness and monetary risk checks' : 'Automatically execute Judge trades when confidence >= 70%') : 'Disabled in production pending live verification'}
            >
              <input
                type="checkbox"
                checked={autoExecutionAllowed && autoExecute}
                onChange={handleAutoExecuteToggle}
                disabled={schedulerLoading || !autoExecutionAllowed}
                className="w-3.5 h-3.5 rounded text-amber-500 focus:ring-0 focus:ring-offset-0 bg-slate-900 border-slate-700 cursor-pointer accent-amber-500 disabled:cursor-not-allowed"
              />
              <span className="text-xs text-slate-300 font-medium whitespace-nowrap">
                Auto-Execute Judge Trades
              </span>
              <span className="px-2 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 text-[10px] font-bold font-mono">
                {autoExecutionAllowed ? (currentSymbol === 'NIFTY' ? 'Safety checks' : 'Confidence ≥ 70%') : 'Disabled'}
              </span>
            </label>

            {/* Market-hours-only toggle */}
            <label className="flex items-center gap-2 cursor-pointer select-none bg-slate-950 border border-slate-800 hover:border-slate-700 rounded-xl px-3 py-1.5 transition-colors">
              <input
                type="checkbox"
                checked={marketHoursOnly}
                onChange={() => {
                  const v = !marketHoursOnly;
                  setMarketHoursOnly(v);
                  if (schedulerRunning) {
                    startScheduler({
                      interval_minutes: Number(schedulerInterval),
                      symbol: currentSymbol,
                      auto_execute: Boolean(autoExecute),
                      market_hours_only: v,
                    })
                      .then((r) => r.data?.scheduler && setNextRunTime(r.data.scheduler.next_run))
                      .catch(() => {});
                  }
                }}
                className="w-3.5 h-3.5 rounded focus:ring-0 focus:ring-offset-0 bg-slate-900 border-slate-700 cursor-pointer accent-cyan-500"
              />
              <span className="text-xs text-slate-300 font-medium whitespace-nowrap">Market hours only (uncheck for recorded-data tests)</span>
            </label>

            {/* Stats Pill */}
            <div className="flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-slate-900 border border-slate-800 text-xs font-mono">
              <Zap size={13} className="text-purple-400" />
              <span className="text-slate-400" title="Successful all-Gemini scheduler runs in this backend process; excludes manual and fallback saved records. Resets on process restart.">Full AI scheduler runs:</span>
              <span className="font-bold text-ink">{runCount}</span>
            </div>
          </div>
        </div>

        {schedulerRunning && (
          <div className="mt-3 pt-3 border-t border-slate-800/80 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px]">
            <span className="text-slate-300">
              <span className="text-slate-500">Status: </span>
              {schedulerInfo.status_text || '—'}
            </span>
            {!schedulerInfo.market_open && marketHoursOnly && (
              <span className="text-amber-400">Market closed (09:15–15:30 IST, Mon–Fri) - debates resume at open</span>
            )}
            {schedulerInfo.last_error && (
              <span className="text-rose-400">Last error: {schedulerInfo.last_error}</span>
            )}
          </div>
        )}
      </div>

      {/* Top Studio Control Bar */}
      <div className="bg-[#ffffff]/90 backdrop-blur-md border border-slate-800 rounded-2xl p-4 sm:p-5 shadow-xl flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div className="w-11 h-11 rounded-xl bg-gradient-to-tr from-purple-600 via-indigo-600 to-cyan-500 flex items-center justify-center shadow-lg shadow-purple-900/40 text-white">
            <Brain size={24} />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base sm:text-lg font-black text-ink uppercase tracking-wider">
                AI Debate Studio
              </h2>
              <span className="text-[10px] font-mono font-bold px-2 py-0.5 rounded bg-purple-950/80 text-purple-300 border border-purple-800/60">
                GEMINI 3-AGENT SYSTEM
              </span>
            </div>
            <p className="text-xs text-slate-400">
              Adversarial quantitative deliberation: Bull vs Bear judged by Institutional CRO
            </p>
          </div>
        </div>

        {/* Index Selector & Run Button */}
        <div className="flex flex-wrap items-center gap-2.5 w-full md:w-auto">
          {/* Symbol Toggle */}
          <div className="flex items-center bg-slate-950 border border-slate-800 rounded-xl p-1 text-xs">
            <button
              onClick={() => {
                setArchivedDebate(null);
                setCurrentSymbol('NIFTY');
                onSelectIndex('NIFTY');
              }}
              className={`px-3 py-1.5 rounded-lg font-bold font-mono transition-all ${
                currentSymbol === 'NIFTY'
                  ? 'bg-cyan-600 text-white shadow-md'
                  : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              NIFTY 50
            </button>
          </div>

          {/* History Button */}
          <button
            onClick={onOpenHistory}
            className="flex items-center gap-1.5 px-3 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 border border-slate-800 text-slate-300 hover:text-ink text-xs font-semibold transition-colors"
            title="Debate history"
          >
            <History size={14} className="text-cyan-400" />
            <span>History ({history.length})</span>
          </button>

          {/* Run AI Debate Button */}
          <button
            onClick={handleTriggerDebate}
            disabled={loading || retryCooldownSec > 0}
            className="debate-run-button flex-1 sm:flex-none flex items-center justify-center gap-2 px-5 py-2.5 rounded-xl font-bold text-xs bg-gradient-to-r from-purple-600 hover:from-purple-500 to-indigo-600 hover:to-indigo-500 text-white shadow-lg shadow-purple-900/30 transition-all"
          >
            <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
            <span>
              {loading
                ? 'Agents Deliberating...'
                : retryCooldownSec > 0
                ? `Wait ${retryCooldownSec}s`
                : 'Run AI Debate'}
            </span>
          </button>
        </div>
      </div>

      {/* Visible even before the first debate; use existing wallet summary request. */}
      {isAuthenticated && mainSmallWallet && (
        <section aria-label="Main paper wallet safeguards" className="rounded-2xl border border-[#dbe3ee] bg-white p-4 text-sm text-slate-700">
          <h3 className="font-bold text-ink">₹5,000 Main Paper Wallet</h3>
          <p>Paper only · ₹1,500 maximum position cost including estimated charges · 3 entries/day · ₹700 daily emergency risk budget · one open position maximum.</p>
        </section>
      )}
      {isAuthenticated && !mainSmallWallet && (
        <section aria-label="Isolated paper wallet" className="rounded-2xl border border-[#dbe3ee] bg-white p-4 sm:p-5 shadow-sm space-y-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="rounded-xl bg-cyan-50 p-2 text-cyan-700"><Shield size={20} /></span>
              <div>
                <h3 className="font-bold text-ink text-base">₹5,000 Paper Wallet</h3>
                <p className="text-xs text-slate-600">NIFTY practice only · Separate from the main wallet</p>
              </div>
            </div>
            <span className="rounded-full bg-cyan-50 px-2.5 py-1 text-[11px] font-bold text-cyan-800">Manual confirmation only</span>
          </div>
          {walletLoadState === 'loading' && shadowSummary?.small_capital && <p role="status" className="text-xs text-slate-600">Refreshing wallet · showing last known values</p>}
          {walletLoadState === 'unavailable' && (
            <p role="status" className="rounded-lg bg-amber-50 p-2 text-xs text-amber-900">Wallet status unavailable. Displayed balances, if any, are last known. <button type="button" onClick={loadShadowAndRisk} className="font-bold underline">Refresh wallet</button></p>
          )}
          {shadowSummary?.small_capital ? (() => {
            const w = shadowSummary.small_capital;
            const money = value => value == null || !Number.isFinite(Number(value)) ? '—' : `₹${Number(value).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
            const metrics = [
              ['Available cash', money(w.available_cash), 'text-ink'],
              ['Starting capital', money(w.initial_capital), 'text-ink'],
              ['Ending capital', money(w.ending_capital), 'text-ink'],
              ['Net P&L', money(w.net_pnl), Number(w.net_pnl) < 0 ? 'text-rose-700' : Number(w.net_pnl) > 0 ? 'text-emerald-700' : 'text-ink'],
            ];
            return <>
              <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">
                {metrics.map(([label,value,color]) => <div key={label} className="rounded-xl bg-[#f8fafc] border border-[#dbe3ee] p-3 min-w-0">
                  <p className="text-xs text-slate-600">{label}</p>
                  <p className={`mt-1 font-bold font-mono text-sm sm:text-base break-words ${color}`}>{value}</p>
                </div>)}
              </div>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-700">
                <span>Open <strong>{w.open_count ?? '—'}</strong></span>
                <span>Closed <strong>{w.closed_count ?? '—'}</strong></span>
                <span>Win rate <strong>{w.win_rate == null ? '—' : w.win_rate + '%'}</strong></span>
              </div>
              <details className="border-t border-[#dbe3ee] pt-3 text-xs text-slate-700">
                <summary className="cursor-pointer font-semibold text-ink">Recent paper decisions &amp; trades</summary>
                <div className="mt-2 space-y-2">
                  {!(shadowSummary.small_capital_recent_decisions || []).length && <p>No recorded decisions.</p>}
                  {(shadowSummary.small_capital_recent_decisions || []).slice(0,5).map((d,i) => <div key={d.debate_id || i} className="rounded-lg border border-[#dbe3ee] p-2">
                    <strong className={d.eligible ? 'text-emerald-700' : 'text-amber-800'}>{d.eligible ? 'Eligible' : 'Not eligible'}</strong> · {d.timestamp || '—'}
                    {(d.reasons || []).map((r,j) => <p key={j}>{r}</p>)}
                    {(d.warnings || []).map((r,j) => <p key={j} className="text-amber-800">Warning: {r}</p>)}
                  </div>)}
                  {!(shadowSummary.small_capital_recent_trades || []).length && <p>No paper trades yet.</p>}
                  {(shadowSummary.small_capital_recent_trades || []).slice(0,5).map((t,i) => <div key={t.id || i} className="rounded-lg border border-[#dbe3ee] p-2">{t.symbol || 'Paper trade'} · {t.status || '—'} · Net P&amp;L {money(t.net_pnl ?? t.realized_pnl)}</div>)}
                </div>
              </details>
            </>;
          })() : walletLoadState !== 'unavailable' && <p role="status" className="text-xs text-slate-600">Loading paper wallet…</p>}
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 border-t border-[#dbe3ee] pt-3 text-xs text-slate-700">
            <div><strong className="text-ink">₹1,500</strong> max position cost</div>
            <div><strong className="text-ink">3</strong> trades/day maximum</div>
            <div><strong className="text-ink">₹700</strong> daily emergency risk limit</div>
          </div>
          <p className="text-[11px] text-slate-600">Risk limits are planned safeguards, not guaranteed loss caps. Paper only; no real orders.</p>
        </section>
      )}

      {loading && jobStage && (
        <div role="status" className="status-progress-readable border rounded-xl p-3 text-xs font-mono flex items-center gap-2">
          <Loader2 size={14} className="animate-spin text-cyan-700 shrink-0" />
          <span>Running AI Debate: <strong>{jobStage}</strong></span>
        </div>
      )}

      {(jobDetails || schedulerInfo.debate_job) && (
        <details className="rounded-xl border border-slate-800 bg-white p-3 text-xs text-ink">
          <summary className="cursor-pointer font-semibold">Debate execution timings</summary>
          {[['Manual attempt', jobDetails], ['Scheduled attempt', schedulerInfo.debate_job]].filter(([,j]) => j).map(([label,j]) => (
            <div key={label} className="mt-2 border-t border-slate-800 pt-2">
              <p className="font-semibold">{label} · {j.status} · {Number(j.elapsed_sec || 0).toFixed(1)}s elapsed</p>
              <p className="text-slate-400">{j.job_id} · {j.failed_stage || j.stage}</p>
              <div className="mt-2 grid grid-cols-2 sm:grid-cols-4 gap-2">
                {Object.entries(j.timings || {}).filter(([,v]) => Number.isFinite(v)).map(([key,v]) => <div key={key} className="rounded border border-slate-800 p-2"><span className="block text-slate-400">{key.replace(/_sec$/, '').replaceAll('_', ' ')}</span><strong>{v.toFixed(2)}s</strong></div>)}
              </div>
              <p className="mt-2 text-slate-400">Parallel agent and nested operation durations overlap; do not add all timings together.</p>
            </div>
          ))}
        </details>
      )}

      {/* Error Message with Controlled Retry */}
      {errorMsg && (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-3 p-3 bg-rose-950/50 border border-rose-800/80 rounded-xl text-xs text-rose-200">
          <div className="flex items-start gap-2 min-w-0 flex-1">
            <AlertTriangle size={15} className="text-rose-400 flex-shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-bold text-rose-300">Market data / AI Debate unavailable</div>
              <div className="break-words">{errorMsg}</div>
            </div>
          </div>
          <button
            type="button"
            onClick={handleTriggerDebate}
            disabled={loading || retryCooldownSec > 0}
            className="px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 text-white font-semibold text-xs disabled:opacity-50 flex-shrink-0"
          >
            {retryCooldownSec > 0 ? `Retry (${retryCooldownSec}s)` : 'Retry'}
          </button>
        </div>
      )}

      {/* History Drawer / Panel */}
      {historyVisible && document.getElementById('terminal-debate-history') && createPortal(
        <div className="bg-[#ffffff]/95 border border-slate-800 rounded-2xl p-4 shadow-xl space-y-3">
          <div className="flex items-center justify-between border-b border-slate-800 pb-2">
            <h3 className="text-xs font-bold text-slate-300 uppercase tracking-wider flex items-center gap-1.5">
              <History size={14} className="text-cyan-400" />
              <span>Debate Audit Trail · {history.length}{moreHistory ? "+" : ""} saved records shown</span>
            </h3>
            <button
              onClick={fetchHistoryList}
              className="text-xs text-slate-400 hover:text-ink"
            >
              Refresh
            </button>
          </div>

          {historyError && <p role="alert" className="text-sm text-rose-600">{historyError}</p>}
          {historyLoading && history.length === 0 ? <p className="text-sm text-slate-500">Loading debates…</p> : history.length === 0 ? (
            <p className="text-xs text-slate-500 py-3 text-center">
              {isAuthenticated
                ? 'No past debates recorded yet.'
                : 'Sign in to keep a personal debate history. Debates you run while signed out are not saved.'}
            </p>
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5 max-h-[32rem] overflow-y-auto pr-1">
              {history.map((sess) => {
                const sv = String(sess.judge?.verdict || 'NO_TRADE').trim().toUpperCase();
                const isCE = sv === 'BUY CE';
                const isPE = sv === 'BUY PE';
                return (
                  <button
                    type="button"
                    key={sess.id}
                    onClick={() => {
                      setArchivedDebate(sess);
                      onOpenChat();
                    }}
                    className="p-3 bg-slate-950/80 hover:bg-slate-900 border border-slate-800 hover:border-cyan-500/50 rounded-xl cursor-pointer transition-all space-y-1.5 text-xs text-left w-full"
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-mono font-bold text-slate-200">{sess.symbol}</span>
                      <span
                        className={`font-mono font-bold text-[10px] px-1.5 py-0.2 rounded ${
                          isCE
                            ? 'bg-emerald-950 text-emerald-400 border border-emerald-800'
                            : isPE
                            ? 'bg-rose-950 text-rose-400 border border-rose-800'
                            : 'bg-amber-950 text-amber-400 border border-amber-800'
                        }`}
                      >
                        {sess.judge?.verdict || 'NO_TRADE'}
                      </span>
                    </div>
                    <div className="flex items-center justify-between text-[11px] text-slate-400">
                      <span>Spot: ₹{sess.spot_price?.toFixed(1)}</span>
                      <span>{sess.timestamp}</span>
                    </div>
                    <OutcomeBadge sess={sess} />
                  </button>
                );
              })}
            </div>
          )}
          {moreHistory && <button type="button" disabled={historyLoading} onClick={() => fetchHistoryList(true)} className="mt-2 text-xs font-semibold text-cyan-700 disabled:opacity-50">{historyLoading ? 'Loading…' : 'Load older debates'}</button>}
        </div>, document.getElementById('terminal-debate-history'))}

      {archivedDebate && <div className="flex items-center justify-between gap-3 p-3 rounded-xl border border-amber-200 bg-amber-50 text-amber-900 text-xs"><span>Viewing archived debate · {archivedDebate.symbol} · {archivedDebate.timestamp} (read-only)</span><button className="font-bold underline" onClick={() => { setArchivedDebate(null); fetchLatest(currentSymbol); }}>Return to latest</button></div>}
      {/* Main Debate Display */}
      {loading && !debate ? (
        <div className="flex flex-col items-center justify-center py-24 space-y-3 bg-[#ffffff]/60 rounded-2xl border border-slate-800/80">
          <div className="w-10 h-10 border-2 border-purple-500 border-t-transparent rounded-full animate-spin" />
          <p className="text-xs text-slate-300 font-semibold tracking-wide">
            Ingesting live ticks & launching multi-agent debate...
          </p>
        </div>
      ) : !debate ? (
        <div className="bg-[#ffffff]/90 backdrop-blur-md border border-slate-800 rounded-2xl p-12 text-center shadow-xl space-y-4">
          <div className="w-16 h-16 rounded-2xl bg-purple-600/10 border border-purple-500/20 flex items-center justify-center text-purple-400 mx-auto">
            <Brain size={32} />
          </div>
          <div>
            <h3 className="text-base font-bold text-ink">No Active AI Debate Session</h3>
            <p className="text-xs text-slate-400 mt-1 max-w-md mx-auto">
              Click <span className="text-purple-400 font-semibold">"Run AI Debate"</span> to initiate an adversarial evaluation between Bull, Bear, and Judge agents using live Angel One SmartAPI exchange candles.
            </p>
          </div>
        </div>
      ) : (
        <>
          {/* Market Matrix Strip */}
          <MarketMatrixBar
            snapshot={snapshot}
            isArchived={Boolean(archivedDebate)}
            debateTimestamp={debate?.timestamp}
          />

          {snapshot?.data_quality?.analysis_only && (
            <div role="status" className="rounded-xl border border-amber-600 bg-amber-50 p-3 text-sm text-amber-900">
              <strong>{snapshot.data_quality?.mode === "RECORDED_TEST" ? "Off-market test — trade execution blocked" : "Partial market data — trade execution blocked"}</strong>
              {snapshot.data_quality?.recorded_as_of && <p>Recorded data as of {new Date(snapshot.data_quality.recorded_as_of).toLocaleString("en-IN", {timeZone:"Asia/Kolkata"})} IST. Not a live price.</p>}
              <p>All three agents can analyse available evidence. Unavailable indicators are not estimated; strict eligibility still applies.</p>
              <ul className="mt-2 list-disc pl-5">{(snapshot.data_quality.warnings || []).map((warning,i) => <li key={i}>{warning}</li>)}</ul>
            </div>
          )}
              {!mainSmallWallet && debate.quantitative_validation?.small_capital && (() => {
                const result = debate.quantitative_validation.small_capital;
                return <div className="rounded-2xl bg-white border border-[#dbe3ee] p-4 sm:p-5 shadow-sm text-sm text-slate-700 space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="text-base font-bold text-ink">Judge decision &amp; paper risk check</h3>
                    <span className={`px-2 py-1 rounded-full text-xs font-bold ${result.eligible ? 'bg-emerald-50 text-emerald-700' : 'bg-amber-50 text-amber-800'}`}>{result.eligible ? 'Snapshot checks passed' : 'No paper entry'}</span>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div className="rounded-xl border border-[#dbe3ee] bg-[#f8fafc] p-3"><p className="text-xs text-slate-600">AI opportunity</p><p className="font-bold text-ink">{result.judge_verdict || '—'} · {result.confidence ?? '—'}/10</p></div>
                    <div className="rounded-xl border border-[#dbe3ee] bg-[#f8fafc] p-3"><p className="text-xs text-slate-600">Paper entry</p><p className="font-bold text-ink">{enteredCurrentSmallTrade ? 'Recorded' : smallEntryEligible ? 'Awaiting confirmation' : result.eligible ? 'Fresh live debate required' : 'Blocked'}</p></div>
                  </div>
                  {result.contract && <p>{result.contract.symbol || result.contract.strike} {result.contract.option_type} · Total ₹{result.estimated_total_cost ?? '—'} · Planned net risk ₹{result.net_risk ?? '—'} · Planned net reward ₹{result.net_reward ?? '—'}</p>}
                  {(result.reasons || []).map((r,i) => <p key={i} className="text-amber-800">{r}</p>)}
                  {(result.warnings || []).map((r,i) => <p key={i} className="text-slate-600">Warning: {r}</p>)}
                  <p>Research direction: <strong>{result.research_direction || "—"}</strong></p>
                  {result.reasoning && <p className="whitespace-pre-line">{result.reasoning}</p>}
                  <p>No real orders or primary wallet changes.</p>
                  {smallEntryEligible && (
                    <button type="button" onClick={handleConfirmSmallCapital} disabled={smallEntryPending}
                      className="rounded bg-cyan-700 text-white px-3 py-2 font-semibold disabled:opacity-50">
                      {smallEntryPending ? 'Confirming paper entry…' : 'Confirm isolated paper entry'}
                    </button>
                  )}
                  {enteredCurrentSmallTrade && <p className="text-emerald-800">Already entered in the isolated paper wallet.</p>}
                  {result.eligible && !smallEntryEligible && !enteredCurrentSmallTrade && <p className="text-slate-600">Run a fresh live debate while signed in and the market is open to confirm this paper opportunity.</p>}
                  {smallEntryNotice?.id === debate.id && <p role="status" className={smallEntryNotice.ok ? 'text-emerald-800 font-bold' : 'text-rose-800 font-semibold'}>{smallEntryNotice.text}</p>}
                </div>;
              })()}
              {Array.isArray(snapshot?.affordable_contracts) && (
                <div className="rounded-2xl bg-white border border-[#dbe3ee] p-4 sm:p-5 shadow-sm text-xs text-slate-700 space-y-2">
                  <h3 className="font-bold text-ink text-base">Affordable option candidates</h3><p>One lot, including estimated charges. Quotes are from this debate snapshot, not a live order preview.</p>
                  {snapshot.affordable_contracts.length === 0 && <p>No validated affordable candidates in this snapshot.</p>}
                  <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
                    {snapshot.affordable_contracts.map((c,i) => <div key={c.symbol || i} className="rounded-xl border border-[#dbe3ee] bg-[#f8fafc] p-3 min-w-0">
                      <div className="flex flex-wrap justify-between gap-1"><strong className="text-ink break-all">{c.symbol || c.strike}</strong><span className={c.option_type === 'CE' ? 'text-emerald-700 font-bold' : 'text-rose-700 font-bold'}>{c.option_type}</span></div>
                      <p className="mt-1 text-slate-600">Expiry {c.expiry || '—'} · Lot {c.lot_size ?? '—'}</p>
                      <p className="mt-1 font-bold text-ink">Estimated cost ₹{c.estimated_total_cost ?? '—'}</p>
                    </div>)}
                  </div>
                </div>
              )}
              <p className="text-xs text-slate-600">Rule-based validation is not a probability or guarantee of profit. Old debates remain unchanged.</p>
          {debate.quantitative_validation && (
            <details open className="min-w-0 rounded-xl border border-slate-200 bg-white p-3 sm:p-4 text-ink shadow-sm">
              <summary className="cursor-pointer text-sm font-bold text-ink">Main wallet validation · {debate.quantitative_validation.eligible ? 'Direction & option checks passed' : 'NO TRADE / blocked'}</summary>
              <div className="mt-3 flex flex-wrap gap-2 text-xs text-slate-600">
                <span>AI proposal: <strong className="text-ink">{debate.original_judge_verdict || judge.verdict}</strong></span>
                <span>· Final decision: <strong className="text-ink">{judge.verdict}</strong></span>
                <span>· Regime: <strong className="text-ink">{snapshot.market_regime || 'UNKNOWN'}</strong></span>
                <span>· {snapshot.spot_fresh ? 'Fresh exchange spot' : 'Spot freshness unverified'}</span>
              </div>
              <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-5">
                {['1d','1h','15m','5m','1m'].map(frame => {
                  const f = snapshot.timeframes?.[frame];
                  return <div key={frame} className="min-w-0 rounded-lg border border-slate-200 p-2 text-xs" title={f?.reason || 'Completed candle analysis'}>
                    <div className="font-semibold text-slate-600">{frame}</div>
                    <div className={'mt-1 break-words font-bold ' + (f?.direction === 'BULLISH' ? 'text-emerald-700' : f?.direction === 'BEARISH' ? 'text-rose-700' : 'text-slate-600')}>{f?.direction || 'UNKNOWN'}</div>
                    <div className="mt-1 text-slate-400">{f?.count ?? 0} bars</div>
                  </div>;
                })}
              </div>
              {!!debate.quantitative_validation.reasons?.length && <ul className="mt-3 space-y-1 text-xs font-medium text-amber-800">{debate.quantitative_validation.reasons.map((r,i) => <li key={i}>• {r}</li>)}</ul>}
              {debate.quantitative_validation.option && <div className="mt-3 text-xs text-slate-600">One-lot preview · Spread {debate.quantitative_validation.option.metrics?.spread_pct ?? 'N/A'}% · Net reward/risk {debate.quantitative_validation.option.metrics?.net_rr ?? 'N/A'} · Model delta {debate.quantitative_validation.option.greeks_estimate?.delta ?? 'N/A'}</div>}
              {debate.execution_validation && <div className="mt-2 text-xs text-slate-600">Execution recheck · {debate.execution_validation.eligible ? 'Passed' : 'Blocked'} · Net reward/risk {debate.execution_validation.metrics?.net_rr ?? 'N/A'}</div>}
            </details>
          )}
          {isAuthenticated && riskConfig && (
            <details className="min-w-0 rounded-xl border border-slate-200 bg-white p-3 sm:p-4 text-ink shadow-sm">
              <summary className="cursor-pointer select-none text-sm font-bold text-ink">
                Main wallet risk settings · {riskConfig.no_count_limit ? 'No daily count limit (risk limits active)' : `Max ${riskConfig.max_daily_trades} auto trades/day`}
              </summary>
              <div className="mt-3 grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
                <label className="space-y-1">
                  <span className="block text-slate-300 font-semibold">Max Daily Trades</span>
                  <input type="number" min="0" max="50" disabled={riskSaving || riskConfig.no_count_limit}
                    value={riskConfig.max_daily_trades}
                    onChange={(e) => handleSaveRisk({ max_daily_trades: Number(e.target.value) })}
                    className="w-full rounded border border-slate-200 px-2 py-1 text-ink bg-white" />
                </label>
                <label className="space-y-1">
                  <span className="block text-slate-300 font-semibold">Max Daily Loss (₹)</span>
                  <input type="number" min="500" step="250" disabled={riskSaving}
                    value={riskConfig.max_daily_loss_inr}
                    onChange={(e) => handleSaveRisk({ max_daily_loss_inr: Number(e.target.value) })}
                    className="w-full rounded border border-slate-200 px-2 py-1 text-ink bg-white" />
                </label>
                <label className="space-y-1">
                  <span className="block text-slate-300 font-semibold">Max Concurrent Pos</span>
                  <input type="number" min="1" max="10" disabled={riskSaving}
                    value={riskConfig.max_concurrent_positions}
                    onChange={(e) => handleSaveRisk({ max_concurrent_positions: Number(e.target.value) })}
                    className="w-full rounded border border-slate-200 px-2 py-1 text-ink bg-white" />
                </label>
                <label className="flex items-center gap-2 pt-4 cursor-pointer">
                  <input type="checkbox" disabled={riskSaving}
                    checked={Boolean(riskConfig.no_count_limit)}
                    onChange={(e) => handleSaveRisk({ no_count_limit: e.target.checked })} />
                  <span className="text-ink font-semibold">Experiment: No Count Limit</span>
                </label>
              </div>
            </details>
          )}
          {isAuthenticated && shadowSummary && (
            <details className="min-w-0 rounded-xl border border-slate-200 bg-white p-3 sm:p-4 text-ink shadow-sm">
              <summary className="cursor-pointer select-none text-sm font-bold text-ink">
                Shadow Research · Champion vs Challenger ({shadowSummary.opportunities_total} opportunities)
              </summary>
              <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                {['champion', 'challenger'].map((k) => {
                  const s = shadowSummary[k] || {};
                  return (
                    <div key={k} className="rounded-lg border border-slate-200 p-3 space-y-1">
                      <div className="font-bold uppercase text-ink">{k === 'champion' ? 'Champion (Original AI)' : 'Challenger (V6 Quant)'}</div>
                      <div className="text-slate-300">Closed: <strong className="text-ink">{s.closed_count ?? 0}</strong> · Open: <strong className="text-ink">{s.open_count ?? 0}</strong> · Win Rate: <strong className="text-ink">{s.win_rate ?? 0}%</strong></div>
                      <div className="text-slate-300">Net P&L: <strong className={Number(s.net_pnl) >= 0 ? 'text-emerald-700' : 'text-rose-700'}>₹{Number(s.net_pnl || 0).toFixed(2)}</strong> · PF: <strong className="text-ink">{s.profit_factor ?? 0}</strong> · Max DD: <strong className="text-ink">₹{Number(s.max_drawdown || 0).toFixed(2)}</strong></div>
                    </div>
                  );
                })}
              </div>
              <div className="mt-2 flex items-center justify-between text-xs text-slate-400">
                <span>Accepted: {shadowSummary.accepted_count} · Rejected: {shadowSummary.rejected_count} (isolated from primary wallet)</span>
                <button type="button" onClick={async () => { const r = await api.post('/shadow/settle'); setShadowSummary(r.data); }} className="px-2.5 py-1 rounded bg-cyan-600 text-white font-semibold">Settle Open</button>
              </div>
            </details>
          )}
          {debate.episodic_memory && (
            <details className="min-w-0 rounded-xl border border-slate-200 bg-white p-3 sm:p-4 text-ink shadow-sm">
              <summary className="cursor-pointer select-none text-sm font-bold text-ink">Adaptive learning memory · Context for all three agents</summary>
              <p className="mt-2 text-xs text-slate-300">Historical paper-trade evidence, not a prediction. Report explanations may be wrong. This is the saved context supplied to Gemini prompts; numerical fallback agents do not use the report text.</p>
              <pre className="mt-3 max-h-72 overflow-y-auto whitespace-pre-wrap break-words text-xs leading-relaxed font-sans text-ink">{debate.episodic_memory}</pre>
            </details>
          )}
          {(debate.skip_reason || judge.risk_warning) && (
            <div role="status" className="min-w-0 break-words rounded-xl border border-amber-300 bg-amber-50 p-3 text-xs text-amber-900">
              <strong>Risk / execution notice: </strong>{debate.skip_reason || judge.risk_warning}
            </div>
          )}
          {hasFallbackAgent && (
            <div role="status" className="min-w-0 break-words rounded-xl border border-amber-400 bg-amber-50 p-3 text-xs text-amber-900">
              <strong>Gemini unavailable notice: </strong>One or more agents used deterministic quantitative fallback analysis. Automatic execution is blocked when Gemini is unavailable.
            </div>
          )}


          {/* Conviction Tug-of-War Bar */}
          <ConvictionTugOfWar
            bullScore={bull.confidence || 0}
            bearScore={bear.confidence || 0}
          />

          {/* Three-Column Arena Grid */}
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            {/* ── BULL AGENT CARD ── */}
            <div className="bg-[#ffffff]/90 backdrop-blur-md border border-slate-800/80 hover:border-emerald-500/40 rounded-2xl overflow-hidden shadow-xl transition-all duration-300 flex flex-col justify-between">
              <div>
                <div className="h-1.5 bg-gradient-to-r from-emerald-500 to-teal-400" />
                <div className="p-4 sm:p-5 space-y-3.5">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                      <span className="text-2xl">🐂</span>
                      <div>
                        <div className="flex items-center gap-1.5">
                          <h3 className="font-bold text-ink text-sm sm:text-base">Bull Agent</h3>
                          {sourceBadge(bull.analysis_source)}
                        </div>
                        <p className="text-[11px] text-emerald-400 font-medium">CE Call Option Strategist</p>
                      </div>
                    </div>
                    <div className="px-2.5 py-1 rounded-lg bg-emerald-950/80 border border-emerald-800/60 font-mono font-bold text-emerald-300 text-xs">
                      {bull.confidence || 0}/10
                    </div>
                  </div>

                  {/* Thesis Box */}
                  <div className="p-3 rounded-xl bg-slate-950 border border-slate-800/90 text-xs text-slate-200 italic leading-relaxed border-l-2 border-l-emerald-500">
                    "{bull.thesis || 'Bullish accumulation pattern supported by moving average demand.'}"
                  </div>

                  {/* Recommended Contract & Back Thesis */}
                  <div className="flex items-center justify-between p-2.5 rounded-xl bg-slate-950 border border-slate-800">
                    <div>
                      <span className="text-[10px] text-slate-400 uppercase font-semibold">Advocated Strike</span>
                      <div className="font-mono font-bold text-emerald-400 text-xs">
                        {bull.strike ? `${Math.round(bull.strike)} CE` : 'ATM CE'}
                      </div>
                    </div>
                    {onExecuteTrade && !archivedDebate && (
                      <button
                        onClick={() => handleBackThesis('CE', bull.strike)}
                        className="flex items-center gap-1 px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white font-bold text-xs transition-colors"
                      >
                        <ShoppingCart size={12} />
                        <span>Trade CE</span>
                      </button>
                    )}
                  </div>

                  {/* Arguments List */}
                  <div className="space-y-1.5">
                    <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
                      Bullish Arguments
                    </span>
                    <ul className="space-y-1.5">
                      {(bull.arguments || []).map((arg, idx) => (
                        <li
                          key={idx}
                          className="flex items-start gap-2 p-2 rounded-lg bg-slate-950/60 border border-slate-800/60 text-xs text-slate-300 leading-relaxed"
                        >
                          <CheckCircle2 size={13} className="text-emerald-400 mt-0.5 flex-shrink-0" />
                          <span>{arg}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              </div>

              {/* Bull Key Levels Footer */}
              {bull.key_levels && (
                <div className="p-3 bg-slate-950/90 border-t border-slate-800 text-[11px] grid grid-cols-2 gap-2 text-slate-400">
                  <div>Sup 1: <span className="font-mono text-slate-200">₹{bull.key_levels.support_1}</span></div>
                  <div>Breakout: <span className="font-mono text-emerald-400">₹{bull.key_levels.breakout_target}</span></div>
                </div>
              )}
            </div>

            {/* ── BEAR AGENT CARD ── */}
            <div className="bg-[#ffffff]/90 backdrop-blur-md border border-slate-800/80 hover:border-rose-500/40 rounded-2xl overflow-hidden shadow-xl transition-all duration-300 flex flex-col justify-between">
              <div>
                <div className="h-1.5 bg-gradient-to-r from-rose-500 to-pink-500" />
                <div className="p-4 sm:p-5 space-y-3.5">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                      <span className="text-2xl">🐻</span>
                      <div>
                        <div className="flex items-center gap-1.5">
                          <h3 className="font-bold text-ink text-sm sm:text-base">Bear Agent</h3>
                          {sourceBadge(bear.analysis_source)}
                        </div>
                        <p className="text-[11px] text-rose-400 font-medium">PE Put Option Strategist</p>
                      </div>
                    </div>
                    <div className="px-2.5 py-1 rounded-lg bg-rose-950/80 border border-rose-800/60 font-mono font-bold text-rose-300 text-xs">
                      {bear.confidence || 0}/10
                    </div>
                  </div>

                  {/* Thesis Box */}
                  <div className="p-3 rounded-xl bg-slate-950 border border-slate-800/90 text-xs text-slate-200 italic leading-relaxed border-l-2 border-l-rose-500">
                    "{bear.thesis || 'Overhead resistance ceiling indicates high probability downward rejection.'}"
                  </div>

                  {/* Recommended Contract & Back Thesis */}
                  <div className="flex items-center justify-between p-2.5 rounded-xl bg-slate-950 border border-slate-800">
                    <div>
                      <span className="text-[10px] text-slate-400 uppercase font-semibold">Advocated Strike</span>
                      <div className="font-mono font-bold text-rose-400 text-xs">
                        {bear.strike ? `${Math.round(bear.strike)} PE` : 'ATM PE'}
                      </div>
                    </div>
                    {onExecuteTrade && !archivedDebate && (
                      <button
                        onClick={() => handleBackThesis('PE', bear.strike)}
                        className="flex items-center gap-1 px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 text-white font-bold text-xs transition-colors"
                      >
                        <ShoppingCart size={12} />
                        <span>Trade PE</span>
                      </button>
                    )}
                  </div>

                  {/* Arguments List */}
                  <div className="space-y-1.5">
                    <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
                      Bearish Arguments
                    </span>
                    <ul className="space-y-1.5">
                      {(bear.arguments || []).map((arg, idx) => (
                        <li
                          key={idx}
                          className="flex items-start gap-2 p-2 rounded-lg bg-slate-950/60 border border-slate-800/60 text-xs text-slate-300 leading-relaxed"
                        >
                          <CheckCircle2 size={13} className="text-rose-400 mt-0.5 flex-shrink-0" />
                          <span>{arg}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              </div>

              {/* Bear Key Levels Footer */}
              {bear.key_levels && (
                <div className="p-3 bg-slate-950/90 border-t border-slate-800 text-[11px] grid grid-cols-2 gap-2 text-slate-400">
                  <div>Res 1: <span className="font-mono text-slate-200">₹{bear.key_levels.resistance_1}</span></div>
                  <div>Breakdown: <span className="font-mono text-rose-400">₹{bear.key_levels.breakdown_target}</span></div>
                </div>
              )}
            </div>

            {/* ── JUDGE / CRO CARD (PROMINENT) ── */}
            <div className="bg-[#ffffff]/90 backdrop-blur-md border-2 border-amber-500/50 hover:border-amber-400 rounded-2xl overflow-hidden shadow-2xl transition-all duration-300 flex flex-col justify-between">
              <div>
                <div className="h-2 bg-gradient-to-r from-amber-500 via-yellow-400 to-amber-600" />
                <div className="p-4 sm:p-5 space-y-3.5">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                      <span className="text-2xl">⚖️</span>
                      <div>
                        <div className="flex items-center gap-1.5">
                          <h3 className="font-black text-ink text-base">Judge &amp; Main Wallet Risk Manager</h3>
                          {sourceBadge(judge.analysis_source)}
                        </div>
                        <p className="text-[11px] text-amber-400 font-medium">Main wallet final verdict</p>
                      </div>
                    </div>
                    <div className="p-2 rounded-lg bg-amber-950/60 border border-amber-800/50">
                      <Scale size={18} className="text-amber-400" />
                    </div>
                  </div>

                  {/* Prominent Action Badge */}
                  <div className="p-3 rounded-xl bg-slate-950 border border-slate-800 flex flex-col items-center justify-center text-center">
                    {isBuyCE ? (
                      <div className="flex items-center gap-2 text-emerald-400 font-mono font-black text-lg">
                        <ArrowUpCircle size={22} />
                        <span>BUY CALL (CE)</span>
                      </div>
                    ) : isBuyPE ? (
                      <div className="flex items-center gap-2 text-rose-400 font-mono font-black text-lg">
                        <ArrowDownCircle size={22} />
                        <span>BUY PUT (PE)</span>
                      </div>
                    ) : (
                      <div className="flex items-center gap-2 text-amber-400 font-mono font-black text-lg">
                        <MinusCircle size={22} />
                        <span>NO TRADE</span>
                      </div>
                    )}

                    {!isNoTrade && judge.recommended_strike > 0 && (
                      <div className="mt-1 text-xs text-slate-300 font-mono font-bold">
                        Strike: <span className="text-ink px-2 py-0.5 rounded bg-slate-800 border border-slate-700">{Math.round(judge.recommended_strike)} {isBuyCE ? 'CE' : 'PE'}</span>
                      </div>
                    )}
                  </div>

                  {/* Trade Parameters Table */}
                  {!isNoTrade && (
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between text-[11px] font-semibold text-slate-400">
                        <span>INSTITUTIONAL RISK BOUNDS</span>
                        <span className="text-emerald-400 font-mono">Lot: {lotSize} (Gross SL ₹700 ex-fees/gaps)</span>
                      </div>

                      <div className="grid grid-cols-2 gap-1.5 text-xs font-mono">
                        <div className="p-2 rounded-lg bg-slate-950 border border-slate-800 flex flex-col">
                          <span className="text-[10px] text-slate-400 uppercase font-sans">Entry LTP</span>
                          <span className="font-bold text-blue-300">₹{judge.entry_price?.toFixed(2) || '—'}</span>
                        </div>
                        <div className="p-2 rounded-lg bg-slate-950 border border-slate-800 flex flex-col">
                          <span className="text-[10px] text-slate-400 uppercase font-sans">Stop Loss</span>
                          <span className="font-bold text-rose-400">₹{judge.stop_loss?.toFixed(2) || '—'}</span>
                        </div>
                        <div className="p-2 rounded-lg bg-slate-950 border border-slate-800 flex flex-col">
                          <span className="text-[10px] text-slate-400 uppercase font-sans">Target</span>
                          <span className="font-bold text-emerald-400">₹{judge.target?.toFixed(2) || '—'}</span>
                        </div>
                        <div className="p-2 rounded-lg bg-slate-950 border border-slate-800 flex flex-col">
                          <span className="text-[10px] text-slate-400 uppercase font-sans">Risk : Reward</span>
                          <span className="font-bold text-amber-400">{judge.risk_reward_ratio || '1:1.5'}</span>
                        </div>
                      </div>

                      {/* 1-Click Execution Button */}
                      <button
                        onClick={handleExecuteJudge}
                        disabled={executing || debate.executed || Boolean(archivedDebate) || debate.symbol !== currentSymbol || Boolean(snapshot?.data_quality?.analysis_only)}
                        className={`w-full mt-2 py-3 px-4 rounded-xl font-black text-xs flex items-center justify-center gap-2 shadow-lg transition-all ${
                          (debate.executed || archivedDebate)
                            ? 'bg-slate-800 text-slate-400 cursor-not-allowed border border-slate-700'
                            : 'bg-gradient-to-r from-amber-500 hover:from-amber-400 to-yellow-500 hover:to-yellow-400 text-slate-950 shadow-amber-900/40 hover:scale-[1.01]'
                        }`}
                      >
                        <Zap size={15} />
                        <span>
                          {archivedDebate ? 'Archived verdict (read-only)' : debate.executed
                            ? '✓ Judge Trade Executed'
                            : executing
                            ? 'Placing Order...'
                            : `⚡ Execute Judge Trade (1 Lot ${currentSymbol})`}
                        </span>
                      </button>
                    </div>
                  )}

                  {/* Verdict Rationale */}
                  <div className="space-y-1">
                    <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
                      CRO Decision Rationale
                    </span>
                    <blockquote className="border-l-2 border-amber-500 pl-3 py-1.5 text-xs text-slate-300 leading-relaxed italic bg-slate-950/70 rounded-r-lg">
                      {judge.reasoning || judge.winning_argument_summary || 'Evaluating market condition for trade approval.'}
                    </blockquote>
                  </div>

                  {/* Risk Alert */}
                  {judge.key_risks && judge.key_risks.length > 0 && (
                    <div className="flex items-start gap-2 p-2.5 rounded-xl bg-amber-950/30 border border-amber-600/30 text-xs text-amber-200">
                      <AlertTriangle size={15} className="text-amber-400 mt-0.5 flex-shrink-0" />
                      <div>
                        <span className="font-bold block text-[10px] uppercase text-amber-400">Desk Warnings:</span>
                        <span>{judge.key_risks.join(' • ')}</span>
                      </div>
                    </div>
                  )}
                </div>
              </div>

              {/* Debate Footer Metadata */}
              <div className="p-3 bg-slate-950/90 border-t border-slate-800 flex items-center justify-between text-[11px] text-slate-400 font-mono">
                <span className="flex items-center gap-1">
                  <Clock size={12} className="text-cyan-400" />
                  {debate.timestamp || 'Just now'}
                </span>
                <span>Session #{debate.id?.slice(-6) || 'LIVE'}</span>
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
