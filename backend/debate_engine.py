"""
AI Debate Engine for TradeLab.

Orchestrates multi-agent institutional debate:
1. Ingests live quotes, historical candles, and real-time option chain from AngelService.
2. Computes technical derivatives matrix (EMA, VWAP, RSI, CPR, Supertrend, PCR, Max Pain, OI Walls).
3. Executes multi-turn debate sequence: BullAgent -> BearAgent -> JudgeAgent (CRO).
4. Persists debate sessions with full audit trail in memory and local storage.
5. Provides 1-click execution bridge directly into PaperEngine.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from agents import BearAgent, BullAgent, JudgeAgent
from angel_service import angel_service
from config import require_active_index, INDEX_CONFIG, get_index_spec, normalize_index_symbol, settings
from debate_schemas import (
    BearAgentOutput,
    BullAgentOutput,
    DebateSession,
    JudgeAgentOutput,
    MarketSnapshot,
    ist_now_str,
)
from paper_engine import paper_engine
from database import AITradeEvidenceModel, DebateRecordModel, PaperTradeModel, async_session_factory
from sqlalchemy import and_, select
from config import compute_clamped_sl_target
from adaptive_memory import session_price_reference, trend_rejection, parse_time
from analysis_readiness import require_analysis_frames, is_analysis_only, recorded_analysis_frames
from quant_engine import validated_bars, frame_features, market_regime, validate_paper_judge, option_validation, expected_starts, is_nifty_judge_paper_policy
from config import get_session_bounds
from paper_engine import calculate_trade_charges
from adaptive_store import retrieve_memory
from debate_runtime import (
    NIFTY_DEBATE_TIMEOUT_SECONDS as DEBATE_TIMEOUT_SECONDS,
    NIFTY_ROLE_TIMEOUT_SECONDS as ROLE_TIMEOUT_SECONDS,
    bounded, debate_context, measure, parallel_agents,
)

logger = logging.getLogger("debate_engine")
IST = ZoneInfo("Asia/Kolkata")

_HISTORY_FILE = Path(__file__).resolve().parent / "debate_sessions.json"


class FillFreshnessExpired(ValueError):
    """A rejected, unfilled execution attempt may revalidate once from the stream."""


def _linked_debate_query():
    """Atomic fill evidence is authoritative; one read, no snapshot duplication."""
    return select(DebateRecordModel.payload, AITradeEvidenceModel.auto_executed, PaperTradeModel).outerjoin(
        AITradeEvidenceModel, and_(AITradeEvidenceModel.debate_id==DebateRecordModel.id,
                                  AITradeEvidenceModel.user_id==DebateRecordModel.user_id)).outerjoin(
        PaperTradeModel, and_(PaperTradeModel.id==AITradeEvidenceModel.position_id,
                             PaperTradeModel.user_id==DebateRecordModel.user_id))


def _apply_durable_fill(sess, trade, auto_executed):
    if trade is None or trade.user_id!=sess.user_id:
        return
    sess.executed=True
    sess.position_id=trade.id
    sess.auto_executed=bool(auto_executed)
    sess.exec_entry_price=trade.entry_price
    sess.exec_symbol=trade.symbol
    sess.skip_reason=None
    # Never invent order_id; atomic evidence records the position ID instead.
    if sess.execution_attempt:
        sess.execution_attempt={**sess.execution_attempt,"status":"EXECUTED","stage":"DURABLE_FILL_CONFIRMED"}


def _execution_stage(sess, stage, **extra):
    sess.execution_attempt={**(sess.execution_attempt or {}),"stage":stage,
                            "updated_at":datetime.now(IST).isoformat(),**extra}
    logger.info("NIFTY_EXECUTION_STAGE debate=%s stage=%s",sess.id,stage)


def _calc_indicators(candles: list[dict[str, Any]], spot: float) -> dict[str, Any]:
    """Calculate EMA20, EMA50, RSI14, VWAP, ATR14, CPR, and Supertrend from candles."""
    if not candles:
        return {
            "ema_20": round(spot * 0.998, 2),
            "ema_50": round(spot * 0.995, 2),
            "rsi": 52.5,
            "vwap": round(spot, 2),
            "atr": round(spot * 0.006, 2),
            "trend": "BULLISH",
            "cpr_pivot": round(spot, 2),
            "cpr_bc": round(spot * 0.998, 2),
            "cpr_tc": round(spot * 1.002, 2),
            "cpr_width_type": "NARROW_TRENDING",
            "supertrend_direction": "BULLISH",
            "supertrend_value": round(spot * 0.99, 2),
        }

    n = len(candles)
    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    volumes = [float(c.get("volume") or 0.0) for c in candles]
    last_close = spot or closes[-1]

    # EMA calculation
    def calc_ema(span: int) -> float:
        if n < span:
            return sum(closes) / max(1, n)
        alpha = 2.0 / (span + 1.0)
        val = sum(closes[:span]) / span
        for p in closes[span:]:
            val = (p * alpha) + (val * (1.0 - alpha))
        return val

    ema_20 = round(calc_ema(20), 2)
    ema_50 = round(calc_ema(50), 2)

    # RSI 14 (Wilder's smoothing)
    if n < 15:
        rsi = 52.0
    else:
        gains, losses = [], []
        for i in range(1, n):
            d = closes[i] - closes[i - 1]
            gains.append(max(0.0, d))
            losses.append(max(0.0, -d))
        avg_gain = sum(gains[:14]) / 14.0
        avg_loss = sum(losses[:14]) / 14.0
        for i in range(14, len(gains)):
            avg_gain = (avg_gain * 13.0 + gains[i]) / 14.0
            avg_loss = (avg_loss * 13.0 + losses[i]) / 14.0
        if avg_loss == 0.0:
            rsi = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi = round(100.0 - (100.0 / (1.0 + rs)), 2)

    # VWAP: volume weighted typical price
    tot_vol = sum(volumes)
    typ_prices = [(h + l + c) / 3.0 for h, l, c in zip(highs, lows, closes)]
    if tot_vol > 0:
        vwap = round(sum(tp * v for tp, v in zip(typ_prices, volumes)) / tot_vol, 2)
    else:
        vwap = round(sum(typ_prices) / max(1, n), 2)

    # ATR 14
    tr_list = [highs[0] - lows[0]]
    for i in range(1, n):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        tr_list.append(tr)

    if n <= 14:
        atr = round(sum(tr_list) / max(1, n), 2)
    else:
        atr_val = sum(tr_list[:14]) / 14.0
        for i in range(14, n):
            atr_val = (atr_val * 13.0 + tr_list[i]) / 14.0
        atr = round(atr_val, 2)

    trend = "BULLISH" if last_close >= ema_20 else "BEARISH"

    # CPR
    day_high = max(highs[-min(n, 75):])
    day_low = min(lows[-min(n, 75):])
    cpr_pivot = round((day_high + day_low + last_close) / 3.0, 2)
    cpr_bc = round((day_high + day_low) / 2.0, 2)
    cpr_tc = round((cpr_pivot - cpr_bc) + cpr_pivot, 2)
    cpr_width = abs(cpr_tc - cpr_bc)
    cpr_width_pct = (cpr_width / last_close) * 100.0 if last_close > 0 else 0.0
    cpr_regime = "NARROW_TRENDING" if cpr_width_pct < 0.35 else "WIDE_RANGEBOUND"

    # Supertrend
    st_dir = "BULLISH" if last_close >= ema_20 else "BEARISH"
    st_val = round(last_close - (1.5 * atr) if st_dir == "BULLISH" else last_close + (1.5 * atr), 2)

    return {
        "ema_20": ema_20,
        "ema_50": ema_50,
        "rsi": rsi,
        "vwap": vwap,
        "atr": atr,
        "trend": trend,
        "day_high": day_high,
        "day_low": day_low,
        "cpr_pivot": cpr_pivot,
        "cpr_bc": cpr_bc,
        "cpr_tc": cpr_tc,
        "cpr_width_type": cpr_regime,
        "supertrend_direction": st_dir,
        "supertrend_value": st_val,
    }


class DebateEngine:
    """Manages AI Debate sessions, execution, and historical persistence."""

    _instance: Optional[DebateEngine] = None

    def __init__(self) -> None:
        self.bull_agent = BullAgent()
        self.bear_agent = BearAgent()
        self.judge_agent = JudgeAgent()
        self._history: list[DebateSession] = []
        self._lock = asyncio.Lock()
        self._execution_lock = asyncio.Lock()

    @classmethod
    def get_instance(cls) -> DebateEngine:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def load_history(self) -> None:
        """Load past debates from the database (survives restarts / redeploys)."""
        try:
            async with async_session_factory() as session:
                rows=(await session.execute(
                    _linked_debate_query().order_by(DebateRecordModel.created_at.desc()).limit(200))).all()
            loaded: list[DebateSession] = []
            for payload,auto_flag,trade in rows:
                try:
                    item=DebateSession.model_validate(json.loads(payload))
                    _apply_durable_fill(item,trade,auto_flag)
                    loaded.append(item)
                except Exception:
                    continue
            async with self._lock:
                known = {x.id for x in self._history}
                self._history = sorted(
                    self._history + [x for x in loaded if x.id not in known],
                    key=lambda x: x.timestamp,
                    reverse=True,
                )
            logger.info("Loaded %d past AI debates from database", len(loaded))
        except Exception as exc:
            logger.warning("Could not load debate history from DB: %s", exc)

    async def _persist(self, sess: DebateSession, *, strict: bool = False) -> None:
        """Upsert one session into the database."""
        try:
            payload = json.dumps(sess.model_dump(mode="json"))
            async with async_session_factory() as session:
                row = await session.get(DebateRecordModel, sess.id)
                if row is None:
                    row = DebateRecordModel(id=sess.id, symbol=sess.symbol, created_at=sess.timestamp, payload=payload)
                    session.add(row)
                row.payload = payload
                row.user_id = sess.user_id
                row.executed = 1 if sess.executed else 0
                row.order_id = sess.order_id
                row.position_id = sess.position_id
                await session.commit()
        except Exception as exc:
            logger.warning("Could not persist debate %s: %s", sess.id, type(exc).__name__)
            if strict:
                raise RuntimeError("Debate result could not be persisted") from exc

    async def get_history_with_outcomes(self, limit: int = 30, user_id: Optional[int] = None, offset: int = 0) -> list[dict[str, Any]]:
        """Debate history; executed trades carry their live/closed outcome (SL/target/exit P&L)."""
        if user_id is None:
            return []  # sign in to keep a personal debate history
        async with async_session_factory() as session:
            records=(await session.execute(_linked_debate_query()
                .where(DebateRecordModel.user_id==user_id)
                .order_by(DebateRecordModel.created_at.desc(),DebateRecordModel.id.desc())
                .offset(max(0,offset)).limit(max(1,min(limit,100))))).all()
        sessions=[]
        closed: dict[str, PaperTradeModel]={}
        for payload,auto_flag,trade in records:
            try:
                item=DebateSession.model_validate(json.loads(payload))
                if item.user_id==user_id:
                    _apply_durable_fill(item,trade,auto_flag)
                    if trade is not None and trade.user_id==user_id:
                        closed[trade.id]=trade
                    sessions.append(item)
            except (ValueError,TypeError):
                logger.warning("Skipped unreadable debate history entry")
        pos_ids=[x.position_id for x in sessions if x.position_id and x.position_id not in closed]
        if pos_ids:
            try:
                async with async_session_factory() as session:
                    rows = (
                        await session.execute(select(PaperTradeModel).where(PaperTradeModel.id.in_(pos_ids), PaperTradeModel.user_id == user_id))
                    ).scalars().all()
                closed.update({r.id:r for r in rows})
            except Exception as exc:
                logger.warning("Outcome lookup failed: %s", exc)

        out: list[dict[str, Any]] = []
        for x in sessions:
            item = x.model_dump(mode="json")
            outcome = None
            if x.position_id and (x.user_id == user_id):
                live = paper_engine.active_positions.get(x.position_id)
                if live and live.get("user_id") == user_id:
                    outcome = {
                        "status": "OPEN",
                        "entry_price": live.get("entry_price"),
                        "ltp": live.get("current_ltp"),
                        "stop_loss": live.get("stop_loss"),
                        "target": live.get("target"),
                        "pnl": live.get("unrealized_pnl", 0.0),
                        "exit_reason": None,
                    }
                elif x.position_id in closed:
                    t = closed[x.position_id]
                    outcome = {
                        "status": t.status,
                        "entry_price": t.entry_price,
                        "exit_price": t.exit_price,
                        "stop_loss": t.stop_loss,
                        "target": t.target,
                        "pnl": t.realized_pnl if t.status == "CLOSED" else t.pnl,
                        "exit_reason": t.exit_reason,
                        "closed_at": t.closed_at,
                    }
            item["outcome"] = outcome
            out.append(item)
        return out

    async def _recorded_snapshot(self, sym: str, now: datetime) -> MarketSnapshot:
        """Off-hours test using only recorded cache; never request live quotes."""
        from quant_engine import complete_session_reference
        from market_indicators import prior_session_cpr, supertrend
        raw = await bounded(lambda: angel_service.analysis_market_frames(sym), 8, name="historical_readiness_sec")
        selected, frames, quality, end = recorded_analysis_frames(raw, now, get_session_bounds)
        candles = selected['5m']
        spot = float(candles[-1]['close'])
        tech = _calc_indicators(candles[-200:], spot)
        opening, ref, kind = complete_session_reference(candles, end, get_session_bounds)
        tech.update(prior_session_cpr(candles, end) or dict(cpr_pivot=None,cpr_bc=None,cpr_tc=None,cpr_width_type='UNAVAILABLE'))
        tech.update(supertrend(candles) or dict(supertrend_direction='UNAVAILABLE',supertrend_value=None))
        step = get_index_spec(sym)['strike_step']
        return MarketSnapshot(symbol=sym, spot_price=spot, ema_20=tech['ema_20'], ema_50=tech['ema_50'],
            rsi=tech['rsi'], atr=tech['atr'], vwap=ref, session_reference=kind, day_open=opening,
            volume=None, vix=None, pcr=None, ce_oi_change=None, pe_oi_change=None, atm_strike=round(spot/step)*step,
            cpr_pivot=tech['cpr_pivot'], cpr_bc=tech['cpr_bc'], cpr_tc=tech['cpr_tc'], cpr_width_type=tech['cpr_width_type'],
            supertrend_direction=tech['supertrend_direction'], supertrend_value=tech['supertrend_value'],
            higher_tf_trend=frames.get('1h',{}).get('direction','UNKNOWN'), advance_decline_ratio=None,
            heavyweights_alignment='UNAVAILABLE', fii_sentiment='UNAVAILABLE', global_sentiment='UNAVAILABLE',
            timestamp=end.strftime('%Y-%m-%d %H:%M:%S IST'), data_status='recorded_test', data_quality=quality,
            last_candle_ist=datetime.fromtimestamp(candles[-1]['time'],IST).strftime('%Y-%m-%d %H:%M IST'),
            candle_count=len(candles), timeframes=frames, market_regime=market_regime(frames), spot_fresh=False,
            session_active=False, candle_provenance='mixed_observed_websocket' if any('websocket' in r.get('provenance','') for rows in selected.values() for r in rows) else 'broker_history')

    async def build_snapshot(self, symbol: str = "NIFTY", *, websocket_only=False) -> MarketSnapshot:
        """Construct full point-in-time MarketSnapshot from Angel One live feed."""
        sym = normalize_index_symbol(symbol)
        spec = get_index_spec(sym)
        step = spec.get("strike_step", 50)

        now = datetime.now(IST)
        bounds = get_session_bounds(now)
        if websocket_only and not (bounds and bounds[0] <= now.time() < bounds[1]):
            raise ValueError("Live session closed during execution revalidation.")
        if settings.CLOUD_PRODUCTION and not (bounds and bounds[0] <= now.time() < bounds[1]):
            return await self._recorded_snapshot(sym, now)

        # 1. Spot price
        require_live = angel_service.is_configured() or not settings.ALLOW_SIMULATED_TRADING
        cache_frames = None
        quality = {}
        if websocket_only or (require_live and settings.CLOUD_PRODUCTION):
            cache_frames = await bounded(lambda: angel_service.analysis_market_frames(sym), 8, name="historical_readiness_sec")
        quote_kwargs = {"websocket_only": True} if websocket_only else {}
        spots = await bounded(lambda: angel_service.get_spot_indices(**quote_kwargs), 6, name="spot_quote_sec")
        selected = next((s for s in spots if s.get("symbol") == sym), {})
        if require_live and selected.get("source") != "live":
            raise ValueError(f"Live spot price unavailable for {sym}; debate skipped.")
        spot = float(selected.get("ltp") or 0)
        if not 0 < spot < float("inf"):
            raise ValueError(f"Invalid spot price for {sym}.")

        # ATM Strike
        atm_strike = float(round(spot / step) * step)

        # 2. Candlestick feed (5-minute interval, 15d allows aggregating 15m and 1h without extra broker calls)
        if cache_frames is not None:
            candle_meta = angel_service._cache_meta(cache_frames['5m'])
        else:
            candle_meta = await angel_service.get_candles_with_meta(sym, interval="5m", range_period="15d")
        candles = candle_meta.get("candles") or []
        candle_source = str(candle_meta.get("source") or "unavailable")
        last_candle_ist = candle_meta.get("last_candle_ist")
        candle_reason = candle_meta.get("reason")

        if not candles or candle_source == "unavailable":
            raise ValueError(candle_reason or f"Historical candle data for {sym} is unavailable; debate skipped.")
        if require_live and candle_source in ("stale", "simulated"):
            raise ValueError(
                candle_reason
                or f"Historical candle data for {sym} is {candle_source}; debate skipped to avoid stale or simulated data."
            )
        if len(candles) < 50:
            raise ValueError(
                f"Insufficient historical candles for {sym} ({len(candles)} received, minimum 50 required for EMA50/RSI/ATR/VWAP)."
            )
        now = datetime.now(IST)
        # Pin the data cutoff across all timeframes. Ignore still-forming candles.
        frames = {}
        frame_rows = {}
        if cache_frames is not None:
            frame_rows=cache_frames
            selected_frames, frames, quality = require_analysis_frames(frame_rows, now, get_session_bounds,research_only_ws=(sym=="NIFTY" and not angel_service._allows_nifty_paper_ws(sym)), paper_ws=angel_service._allows_nifty_paper_ws(sym))
            candles=selected_frames['5m']
        elif require_live:
            from completed_cache import aggregate_candles
            candles = validated_bars(candles, now, '5m', get_session_bounds)
            frames['5m'] = frame_features(candles)
            frame_rows['5m'] = candles

            # Aggregate 15m from genuine completed 5m bars (15d => ~250 bars) to cut historical API load;
            # fetch 1h natively with 60d (~290 bars) so validated_bars(minimum=50, 85% of 200) is satisfied.
            agg_15m = aggregate_candles(candle_meta.get('candles') or [], 15, get_session_bounds)
            if len(agg_15m) >= 170:
                try:
                    frame_rows['15m'] = validated_bars(agg_15m, now, '15m', get_session_bounds)
                    frames['15m'] = frame_features(frame_rows['15m'])
                except ValueError:
                    pass
            if '15m' not in frames:
                meta_15m = await angel_service.get_candles_with_meta(sym, interval='15m', range_period='15d')
                if meta_15m.get('source') not in ('live', 'cached'):
                    raise ValueError(f"Required 15m historical candles unavailable for {sym}: {meta_15m.get('reason') or meta_15m.get('error_code') or 'unavailable'}")
                frame_rows['15m'] = meta_15m.get('candles') or []
                frames['15m'] = frame_features(validated_bars(frame_rows['15m'], now, '15m', get_session_bounds))

            for frame, span in (('1h', '60d'), ('1d', '1y'), ('1m', '5d')):
                meta = await angel_service.get_candles_with_meta(sym, interval=frame, range_period=span)
                if meta.get('source') not in ('live', 'cached'):
                    raise ValueError(f"Required {frame} historical candles unavailable for {sym}: {meta.get('reason') or meta.get('error_code') or 'unavailable'}")
                frame_rows[frame] = meta.get('candles') or []
                frames[frame] = frame_features(validated_bars(frame_rows[frame], now, frame, get_session_bounds))
        opening, session_vwap, reference = session_price_reference(candles, now)
        # Use the broker's actual day-open if the opening candle was unavailable.
        if opening is None and selected.get("open") and float(selected["open"]) != spot:
            opening = float(selected["open"])
        today_candles = [
            c for c in candles
            if c.get("time") is not None and datetime.fromtimestamp(float(c["time"]), IST).date() == now.date()
        ]
        session_high = max((float(c["high"]) for c in today_candles), default=None)
        session_low = min((float(c["low"]) for c in today_candles), default=None)
        tech = _calc_indicators(candles[-200:], spot)
        if session_high is not None:
            tech["day_high"] = session_high
        if session_low is not None:
            tech["day_low"] = session_low
        from market_indicators import prior_session_cpr, supertrend
        tech.update(prior_session_cpr(candles, now) or dict(cpr_pivot=None, cpr_bc=None, cpr_tc=None, cpr_width_type="UNAVAILABLE"))
        tech.update(supertrend(candles) or dict(supertrend_direction="UNAVAILABLE", supertrend_value=None))

        # 3. Option chain feed
        pcr = None
        max_pain = atm_strike
        call_wall = atm_strike + step
        put_wall = atm_strike - step
        ce_oi_change = 0.0
        pe_oi_change = 0.0
        option_expiry = None
        chain_data = None
        chain_spot = None

        try:
            chain_data = await bounded(lambda: angel_service.get_option_chain(sym, strikes_count=12, **quote_kwargs), 12, name="option_chain_sec")
            if require_live and (not chain_data or chain_data.get("data_source") != "live"):
                raise ValueError("Live option chain unavailable; debate skipped.")
            if chain_data:
                option_expiry = (chain_data.get("expiry") or {}).get("date")
                chain_spot = chain_data.get("spot_price")
                atm_strike = float(chain_data.get("atm_strike") or atm_strike)
                pcr = float(chain_data["pcr"]) if chain_data.get("pcr") is not None else None
                max_pain = float(chain_data.get("max_pain") or atm_strike)
                call_wall = float(chain_data.get("call_oi_wall") or (atm_strike + (2 * step)))
                put_wall = float(chain_data.get("put_oi_wall") or (atm_strike - (2 * step)))

                chain_rows = chain_data.get("chain", [])
                tot_ce_chg = sum(r.get("ce", {}).get("oi_change", 0) for r in chain_rows)
                tot_pe_chg = sum(r.get("pe", {}).get("oi_change", 0) for r in chain_rows)
                if tot_ce_chg != 0 or tot_pe_chg != 0:
                    ce_oi_change = float(tot_ce_chg)
                    pe_oi_change = float(tot_pe_chg)
        except Exception as exc:
            if require_live:
                raise ValueError("Live option chain unavailable; debate skipped.") from exc
            logger.debug("Option chain metrics extraction skipped: %s", exc)

        # 4. Macro sentiment
        fii = "UNAVAILABLE"
        glob = "UNAVAILABLE"

        # Refresh spot after potentially slow historical retrieval. Require an exchange timestamp.
        if require_live:
            refreshed = await bounded(lambda: angel_service.get_spot_indices(**quote_kwargs), 5, name="spot_refresh_sec")
            selected = next((s for s in refreshed if s.get('symbol') == sym), {})
            spot = float(selected.get('ltp') or 0)
            if selected.get('source') != 'live' or not 0 < spot < float('inf'):
                raise ValueError('Live spot quote unavailable after candle retrieval.')
        spot_stamp = parse_time(selected.get('exchange_timestamp'))
        observed_at = datetime.now(IST)
        spot_fresh = bool(spot_stamp and 0 <= (observed_at-spot_stamp).total_seconds() <= 30 and selected.get('source')=='live')
        if require_live:
            # A slow request crossing a bar boundary cannot claim current analysis.
            validation_at=observed_at-timedelta(seconds=2) if cache_frames is not None else observed_at
            if cache_frames is not None:
                # Re-read after network I/O so crossing a candle boundary does not
                # validate an obsolete cache snapshot. Never perform REST here.
                frame_rows = await bounded(lambda: angel_service.analysis_market_frames(sym), 3, name="historical_recheck_sec")
                observed_at = datetime.now(IST)
                spot_fresh = bool(spot_stamp and 0 <= (observed_at-spot_stamp).total_seconds() <= 30 and selected.get('source')=='live')
                selected_frames, frames, quality = require_analysis_frames(frame_rows, observed_at, get_session_bounds,research_only_ws=(sym=="NIFTY" and not angel_service._allows_nifty_paper_ws(sym)), paper_ws=angel_service._allows_nifty_paper_ws(sym))
                candles = selected_frames['5m']
                tech = _calc_indicators(candles[-200:], spot)
                today_candles = [c for c in candles if datetime.fromtimestamp(float(c['time']), IST).date() == observed_at.date()]
                if today_candles:
                    tech['day_high'] = max(float(c['high']) for c in today_candles)
                    tech['day_low'] = min(float(c['low']) for c in today_candles)
                tech.update(supertrend(candles) or dict(supertrend_direction='UNAVAILABLE',supertrend_value=None))
            else:
                candles = validated_bars(candles, validation_at, '5m', get_session_bounds)
                for frame, rows in frame_rows.items():
                    try:
                        frames[frame] = frame_features(validated_bars(rows, validation_at, frame, get_session_bounds))
                    except ValueError as exc:
                        frames[frame] = {'direction':'UNKNOWN','reason':str(exc)}
            last_candle_ist = datetime.fromtimestamp(candles[-1]['time'], IST).strftime('%Y-%m-%d %H:%M IST')
            if chain_spot and abs(spot-float(chain_spot)) > step:
                raise ValueError('Spot moved materially during option-chain collection; retry.')
            # A session reference must cover every completed candle since session open.
            from quant_engine import complete_session_reference
            opening, session_vwap, reference = complete_session_reference(candles, observed_at, get_session_bounds)
            from market_indicators import prior_session_cpr
            tech.update(prior_session_cpr(candles, observed_at) or dict(cpr_pivot=None,cpr_bc=None,cpr_tc=None,cpr_width_type='UNAVAILABLE'))
        bounds = get_session_bounds(observed_at)
        session_active = bool(bounds and bounds[0] <= observed_at.time() < bounds[1])
        if cache_frames is not None and (not spot_fresh or not session_active):
            raise ValueError("Fresh spot and active NSE session required before Gemini analysis.")
        from small_capital import affordable_contracts
        candidates = affordable_contracts(chain_data, observed_at, lambda b,s: calculate_trade_charges(b,s,underlying=sym)["total_charges"], settings.BROKER_QUOTE_MAX_AGE_SECONDS, settings.QUANT_MAX_SPREAD_PCT) if sym=="NIFTY" and spot_fresh and session_active else []
        return MarketSnapshot(
            affordable_contracts=candidates,
            symbol=sym,
            spot_price=round(spot, 2),
            ema_20=tech["ema_20"],
            ema_50=tech["ema_50"],
            vwap=round(session_vwap, 2) if session_vwap is not None else (None if quality.get("analysis_only") else tech["vwap"]),
            session_reference=reference,
            rsi=tech["rsi"],
            atr=tech["atr"],
            vix=float(angel_service.vix) if angel_service.vix is not None else None,
            pcr=round(pcr, 2) if pcr is not None else None,
            ce_oi_change=round(ce_oi_change, 0),
            pe_oi_change=round(pe_oi_change, 0),
            higher_tf_trend=frames.get("1h", {}).get("direction", "UNKNOWN"),
            timestamp=ist_now_str(),
            atm_strike=atm_strike,
            day_high=None if quality.get("analysis_only") and reference == "UNKNOWN" else tech.get("day_high", spot + tech["atr"]),
            day_low=None if quality.get("analysis_only") and reference == "UNKNOWN" else tech.get("day_low", spot - tech["atr"]),
            day_open=opening,
            max_pain=max_pain,
            call_oi_wall=call_wall,
            put_oi_wall=put_wall,
            cpr_pivot=tech["cpr_pivot"],
            cpr_bc=tech["cpr_bc"],
            cpr_tc=tech["cpr_tc"],
            cpr_width_type=tech["cpr_width_type"],
            supertrend_direction=tech["supertrend_direction"],
            supertrend_value=tech["supertrend_value"],
            advance_decline_ratio=None,
            heavyweights_alignment="UNAVAILABLE",
            fii_sentiment=fii,
            global_sentiment=glob,
            data_status=candle_source,
            candle_provenance=("mixed_observed_websocket" if any("websocket" in row.get("provenance", "") for rows in (selected_frames if cache_frames is not None else frame_rows).values() for row in rows) else "broker_history" if require_live else "unknown"),
            last_candle_ist=last_candle_ist,
            candle_count=len(candles),
            data_quality=quality, timeframes=frames, market_regime=market_regime(frames), spot_fresh=spot_fresh, session_active=session_active,
            spot_exchange_timestamp=selected.get("exchange_timestamp"), option_expiry=option_expiry,
        )

    async def run_debate(self, symbol: str = "NIFTY", user_id: Optional[int] = None, progress_cb: Any = None) -> DebateSession:
        """Execute full three-agent debate sequence: Bull -> Bear -> Judge."""
        import time as _t
        t0 = _t.monotonic()
        sym = require_active_index(symbol)
        logger.info("Starting AI Debate round for %s", sym)

        def _stage(name: str, extra: Optional[dict[str, Any]] = None) -> None:
            if progress_cb:
                try:
                    progress_cb(name, extra or {})
                except Exception:
                    pass

        # 1. Ingest and validate market snapshot BEFORE consuming Gemini quota
        _stage("FETCHING_MARKET_DATA")
        snapshot = await bounded(lambda: self.build_snapshot(sym), 25, name="snapshot_sec")
        snap_sec = _t.monotonic() - t0
        _stage("VALIDATING_MARKET_DATA", {"snapshot_sec": round(snap_sec, 2)})

        _stage("RESERVING_QUOTA")
        t_q = _t.monotonic()
        from gemini_gateway import check_debate_quota
        async def _load_mem():
            try:
                return await bounded(lambda: retrieve_memory(user_id, snapshot.model_dump()), 8, name="memory_sec")
            except Exception as exc:
                logger.warning("Memory lookup unavailable: %s", type(exc).__name__)
                return "### EPISODIC TRADING MEMORY (LESSONS FROM RECENT LOSSES & WINS)\nHistorical memory unavailable; do not invent prior results."
        _, memory = await asyncio.gather(
            bounded(lambda: check_debate_quota(("bull", "bear", "judge")), 10, name="quota_preflight_sec"),
            _load_mem(),
        )
        quota_sec = _t.monotonic() - t_q
        _stage("LOADING_MEMORY", {"quota_sec": round(quota_sec, 2)})
        # 2. Run Bull Agent & Bear Agent in parallel for low latency
        _stage("BULL_ANALYZING")
        t_bb = _t.monotonic()
        bull_output, bear_output = await parallel_agents(
            lambda: self.bull_agent.analyze(snapshot, memory=memory),
            lambda: self.bear_agent.analyze(snapshot, memory=memory),
            role_timeout=ROLE_TIMEOUT_SECONDS,
        )
        bb_sec = _t.monotonic() - t_bb

        # 3. Run Judge Agent evaluation with cross-examination
        _stage("JUDGE_EVALUATING", {"bull_bear_sec": round(bb_sec, 2)})
        t_j = _t.monotonic()
        judge_output = await bounded(lambda: self.judge_agent.evaluate(snapshot, bull_output, bear_output, memory=memory), ROLE_TIMEOUT_SECONDS, name="judge_sec")
        j_sec = _t.monotonic() - t_j
        _stage("VALIDATING_VERDICT", {"judge_sec": round(j_sec, 2)})
        validation_started = _t.monotonic()
        logger.info(
            "Debate stage timings for %s: snapshot=%.2fs, quota=%.2fs, bull_bear=%.2fs, judge=%.2fs, total=%.2fs",
            sym, snap_sec, quota_sec, bb_sec, j_sec, _t.monotonic() - t0,
        )
        original_verdict = judge_output.verdict
        original_proposal = judge_output.model_dump(mode="json")
        original_proposal["available_at"] = datetime.now(IST).isoformat()
        quantitative = validate_paper_judge(snapshot.model_dump(), original_verdict, judge_output.confidence, settings.QUANT_MIN_CONFIDENCE)
        if any(agent.analysis_source != 'gemini' for agent in (bull_output, bear_output, judge_output)):
            quantitative['eligible'] = False
            quantitative['reasons'].append('All three agents must complete Gemini analysis.')
        from small_capital import core_ready, selected_candidate, validate_candidate
        preview_quote = None
        if sym == 'NIFTY':
            candidate = selected_candidate(snapshot.model_dump(), original_proposal)
            all_gemini = all(agent.analysis_source == 'gemini' for agent in (bull_output, bear_output, judge_output))
            if candidate and all_gemini and core_ready(snapshot.model_dump(),datetime.now(IST),get_session_bounds):
                try:
                    preview_quote = await bounded(lambda: angel_service.get_option_quote(sym, candidate['strike'],candidate['option_type'],expiry=candidate['expiry']),6,name="small_capital_quote_sec")
                except (ValueError,TypeError,KeyError,OverflowError,asyncio.TimeoutError):
                    pass
            quantitative['small_capital'] = validate_candidate(snapshot.model_dump(),original_proposal,preview_quote,
                datetime.now(IST),get_session_bounds,lambda b,s:calculate_trade_charges(b,s,underlying=sym)['total_charges'],
                all_gemini,settings.BROKER_QUOTE_MAX_AGE_SECONDS,settings.QUANT_MAX_SPREAD_PCT)
        if quantitative['eligible']:
            try:
                snapshot_at = parse_time(snapshot.timestamp)
                if not snapshot_at or not 0 <= (datetime.now(IST)-snapshot_at).total_seconds() <= settings.QUANT_MAX_VERDICT_AGE_SECONDS:
                    raise ValueError('Market snapshot expired during AI analysis.')
                if not snapshot.option_expiry:
                    raise ValueError('Missing option expiry.')
                opt_type = original_verdict[-2:]
                strike = float(judge_output.recommended_strike)
                step = get_index_spec(sym)['strike_step']
                if strike <= 0 or strike % step != 0:
                    raise ValueError('Judge strike is not a valid strike increment.')
                if preview_quote is None:
                    preview_quote = await bounded(lambda: angel_service.get_option_quote(sym, strike, opt_type, expiry=snapshot.option_expiry), 6, name="option_validation_quote_sec")
                if not preview_quote:
                    raise ValueError('Exact option quote unavailable.')
                if preview_quote.get('expiry') != snapshot.option_expiry:
                    raise ValueError('Exact expiry mismatch.')
                entry = float(preview_quote['ask'])
                # Judge percentages are preserved, then clamped using the real contract units.
                if not 0 < judge_output.stop_loss < judge_output.entry_price < judge_output.target:
                    raise ValueError('Judge risk geometry invalid.')
                sl, target = compute_clamped_sl_target(sym, entry,
                    entry * judge_output.stop_loss / judge_output.entry_price,
                    entry * judge_output.target / judge_output.entry_price,
                    quantity=int(preview_quote['lot_size']))
                opt_check = option_validation(preview_quote, entry, sl, target, int(preview_quote['lot_size']),
                    datetime.now(IST), lambda buy,sell: calculate_trade_charges(buy,sell,underlying=sym)['total_charges'],
                    settings.QUANT_MIN_NET_RR, settings.QUANT_MAX_SPREAD_PCT)
                from quant_engine import estimate_option_greeks
                opt_check['greeks_estimate'] = estimate_option_greeks(snapshot.spot_price, strike, opt_type,
                    snapshot.option_expiry, preview_quote, datetime.now(IST))
                opt_check['one_lot_preview'] = {'entry':entry,'stop':sl,'target':target,'quantity':preview_quote['lot_size'],
                    'symbol':preview_quote['symbol'],'expiry':snapshot.option_expiry,'exchange_timestamp':preview_quote.get('exchange_timestamp')}
                quantitative['option'] = opt_check
                if not opt_check['eligible']:
                    quantitative['eligible'] = False
                    quantitative['reasons'].extend(opt_check['reasons'])
            except (ValueError, TypeError, KeyError, OverflowError, asyncio.TimeoutError) as exc:
                quantitative['eligible'] = False
                quantitative['reasons'].append('Option validation: ' + str(exc))
        if original_verdict in ('BUY CE','BUY PE') and not quantitative['eligible']:
            reason = 'Quantitative filter: ' + ' '.join(quantitative['reasons'])
            judge_output = judge_output.model_copy(update={
                'verdict':'NO_TRADE', 'recommended_strike':0., 'selected_strike':None,
                'entry_price':0., 'stop_loss':0., 'target':0., 'risk_reward_ratio':'N/A',
                'risk_warning':reason, 'reasoning':reason+' Original AI reasoning: '+judge_output.reasoning})
        if sym != "NIFTY" and judge_output.verdict in ("BUY CE", "BUY PE"):
            rejection = trend_rejection(snapshot.model_dump(), judge_output.verdict[-2:], settings.AUTO_TREND_THRESHOLD_PCT)
            # A genuine counter-trend verdict becomes NO_TRADE. Unknown data is
            # flagged here and fails closed at automatic execution.
            if rejection and snapshot.day_open and snapshot.session_reference != "UNKNOWN":
                quantitative["eligible"] = False
                quantitative["reasons"].append(rejection)
                judge_output = judge_output.model_copy(update={
                    "verdict": "NO_TRADE", "recommended_strike": 0.0, "selected_strike": None,
                    "entry_price": 0.0, "stop_loss": 0.0, "target": 0.0,
                    "risk_reward_ratio": "N/A", "risk_warning": rejection,
                    "reasoning": rejection + " Original AI reasoning: " + judge_output.reasoning,
                })

        # 4. Construct Debate Session
        import uuid
        debate_id = f"deb-{uuid.uuid4().hex}"
        session = DebateSession(
            id=debate_id,
            timestamp=ist_now_str(),
            symbol=sym,
            spot_price=snapshot.spot_price,
            market_snapshot=snapshot,
            bull=bull_output,
            bear=bear_output,
            judge=judge_output,
            executed=False,
            episodic_memory=memory,
            original_judge_verdict=original_verdict, original_judge_proposal=original_proposal, quantitative_validation=quantitative,
            order_id=None,
            user_id=user_id,
        )

        _stage("SAVING_RESULT", {"verdict_validation_sec": round(_t.monotonic() - validation_started, 2)})
        await bounded(lambda: self._persist(session, strict=True), 20, name="persistence_sec")
        async with self._lock:
            self._history.insert(0, session)
            del self._history[200:]
        try:
            from shadow_engine import record_debate_opportunity
            await bounded(lambda: record_debate_opportunity(user_id, session), 3, name="shadow_capture_sec")
        except Exception as exc:
            logger.debug("Shadow opportunity capture skipped: %s", type(exc).__name__)

        logger.info("Debate session #%s saved with verdict %s; sources=%s/%s/%s", debate_id, judge_output.verdict, bull_output.analysis_source, bear_output.analysis_source, judge_output.analysis_source)
        return session

    async def get_latest_saved_debate(
        self, symbol: Optional[str] = None, user_id: Optional[int] = None
    ) -> Optional[DebateSession]:
        """Read the latest saved account session, independent of process cache."""
        if user_id is None:
            return None
        stmt=_linked_debate_query().where(DebateRecordModel.user_id==user_id)
        if symbol:
            stmt=stmt.where(DebateRecordModel.symbol==normalize_index_symbol(symbol))
        stmt=stmt.order_by(DebateRecordModel.created_at.desc(),DebateRecordModel.id.desc()).limit(1)
        async with async_session_factory() as session:
            row=(await session.execute(stmt)).one_or_none()
        if row is None: return None
        payload,auto_flag,trade=row
        result=DebateSession.model_validate(json.loads(payload))
        if result.user_id!=user_id: return None
        _apply_durable_fill(result,trade,auto_flag)
        return result

    def get_latest_debate(
        self, symbol: Optional[str] = None, user_id: Optional[int] = None
    ) -> Optional[DebateSession]:
        """Most recent debate belonging to this account (guests have none), optionally by symbol."""
        if user_id is None:
            return None
        mine = [x for x in self._history if x.user_id == user_id]
        if not mine:
            return None
        if not symbol:
            return mine[0]
        sym = normalize_index_symbol(symbol)
        for s in mine:
            if s.symbol == sym:
                return s
        return None

    def get_debate_history(self, limit: int = 30) -> list[DebateSession]:
        """Return chronological list of recent debate sessions."""
        return self._history[:limit]

    async def execute_verdict(
        self,
        debate_id: str,
        lots: int = 1,
        override_payload: Optional[dict[str, Any]] = None,
        user_id: Optional[int] = None,
        auto: bool = False,
    ) -> dict[str, Any]:
        """Serialize execution to prevent duplicate fills of the same verdict."""
        async with self._execution_lock:
            return await self._execute_verdict_locked(debate_id, lots, override_payload, user_id, auto)

    async def _execute_verdict_locked(self, debate_id, lots, override_payload, user_id, auto):
        try:
            return await self._execute_verdict_attempt_locked(debate_id, lots, override_payload, user_id, auto)
        except FillFreshnessExpired as first:
            # The failed transaction made no fill. No waiting, no extra broker
            # REST and no repeated retries: rebuild from observed WS/cache only.
            logger.warning("AUTO_FILL_WS_REVALIDATION debate=%s %s", debate_id, first)
            try:
                return await self._execute_verdict_attempt_locked(debate_id, lots, override_payload, user_id, auto, websocket_only=True)
            except Exception as retry:
                raise ValueError(f"{first}; one WebSocket-only revalidation failed: {retry}") from retry

    async def _execute_verdict_attempt_locked(self, debate_id, lots, override_payload, user_id, auto, *, websocket_only=False):
        from replay_engine import replay_engine
        if replay_engine.is_replaying:
            raise ValueError("AI trade execution is unavailable during historical replay.")
        session: Optional[DebateSession] = None
        if debate_id == "latest":
            session = self.get_latest_debate(user_id=user_id)
        else:
            for x in self._history:
                if x.id == debate_id:
                    session = x
                    break
        if not session or session.user_id != user_id:
            raise ValueError(f"Debate session #{debate_id} not found.")
        if user_id is None:
            raise ValueError("AI execution requires a signed-in account.")
        if session.executed:
            raise ValueError("This debate verdict was already executed.")

        if is_analysis_only(session.market_snapshot):
            raise ValueError("Partial-data debate is analysis only; run a new full-data debate before executing.")
        judge = session.judge
        from config import automatic_execution_verified
        if auto and not (settings.V6_AUTO_EXECUTION_ENABLED and automatic_execution_verified()):
            raise ValueError("V6 automatic execution is paused until broker and database acceptance tests pass.")
        if auto and not angel_service.is_configured():
            raise ValueError("Automatic trading requires a configured live market feed.")
        if auto and any(agent.analysis_source != "gemini" for agent in (session.bull, session.bear, judge)):
            raise ValueError("Automatic execution requires successful Gemini analysis from all three agents.")
        if auto:
            if override_payload:
                raise ValueError('Automatic trades cannot override the validated AI contract or risk limits.')
            stamp = parse_time(session.market_snapshot.timestamp)
            if not stamp or not 0 <= (datetime.now(IST)-stamp).total_seconds() <= settings.QUANT_MAX_VERDICT_AGE_SECONDS:
                raise ValueError('AI verdict expired; run a new debate.')
            if not session.quantitative_validation or not session.quantitative_validation.get('eligible'):
                raise ValueError('Automatic execution requires a new quantitative-validated debate.')
            if session.symbol=='NIFTY' and not is_nifty_judge_paper_policy(session.symbol,session.quantitative_validation):
                raise ValueError('Automatic execution requires a new NIFTY paper Judge-policy validated debate.')
        verdict = judge.verdict
        if verdict == "NO_TRADE":
            raise ValueError("Judge verdict was NO_TRADE. Capital preservation active.")

        underlying = session.symbol
        spec = get_index_spec(underlying)
        step = spec.get("strike_step", 50)

        opt_type = "CE" if "CE" in verdict else ("PE" if "PE" in verdict else "CE")
        strike = float(judge.recommended_strike or session.market_snapshot.atm_strike)
        strike = float(round(strike / step) * step)

        judge_entry = float(judge.entry_price or 0.0)
        judge_sl = float(judge.stop_loss or 0.0)
        judge_tgt = float(judge.target or 0.0)

        if override_payload:
            lots = int(override_payload.get("lots") or lots)
            if override_payload.get("strike"):
                strike = float(override_payload["strike"])
            if override_payload.get("option_type"):
                opt_type = str(override_payload["option_type"]).upper()

        trace=bool(auto and underlying=="NIFTY")
        def progress(stage):
            if trace: _execution_stage(session,stage)
        # Rebuild live context at execution, not only at debate creation.
        evidence_snapshot = session.market_snapshot
        if auto:
            if trace:
                _execution_stage(session,"REVALIDATING_WEBSOCKET_SNAPSHOT" if websocket_only else "BUILDING_EXECUTION_SNAPSHOT",
                                 status="RUNNING",attempt=2 if websocket_only else 1)
            evidence_snapshot = await self.build_snapshot(underlying, **({"websocket_only": True} if websocket_only else {}))
            if getattr(evidence_snapshot, "data_status", "unknown") not in ("live", "cached"):
                raise ValueError(
                    f"Automatic execution blocked: market candle feed for {underlying} is {evidence_snapshot.data_status}."
                )
            current_quant = validate_paper_judge(evidence_snapshot.model_dump(), verdict, judge.confidence, settings.QUANT_MIN_CONFIDENCE)
            if not current_quant['eligible']:
                raise ValueError('Execution revalidation: ' + ' '.join(current_quant['reasons']))
            if not session.market_snapshot.option_expiry or evidence_snapshot.option_expiry != session.market_snapshot.option_expiry:
                raise ValueError('Option expiry changed or unavailable; run a new debate.')
            if underlying != "NIFTY":
                rejection = trend_rejection(evidence_snapshot.model_dump(), opt_type, settings.AUTO_TREND_THRESHOLD_PCT)
                if rejection:
                    raise ValueError(rejection)

        if lots <= 0 or opt_type not in ("CE", "PE"):
            raise ValueError("Invalid quantity or option type")
        # ── Live price for the exact contract ────────────────────────────
        progress("EXACT_OPTION_QUOTE")
        quote = await angel_service.get_option_quote(underlying, strike, opt_type, expiry=session.market_snapshot.option_expiry, **({"websocket_only": True} if websocket_only else {}))
        sim_result = None
        if quote:
            if auto and quote.get("expiry") != session.market_snapshot.option_expiry:
                raise ValueError("Exact expiry mismatch during execution.")
            lot_size_q = int(quote["lot_size"])
            from order_integrity import simulate_executable_fill
            sim_result = simulate_executable_fill(
                quote, "BUY", max(1, lots) * lot_size_q,
                now=datetime.now(IST),
                max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS,
                allow_partial=False,
            )
            if sim_result["status"] != "FILLED":
                raise ValueError(f"Executable option quote unavailable ({sim_result['status']}: {sim_result.get('reject_reason')}).")
            entry_price = sim_result["executable_price"] if auto else quote["ltp"]
            if not entry_price or not 0 < float(entry_price) < float("inf"):
                raise ValueError("Valid executable option ask required.")
            order_symbol = quote["symbol"]
        elif angel_service.is_configured() or not settings.ALLOW_SIMULATED_TRADING:
            raise ValueError(f"Live price for {underlying} {int(strike)} {opt_type} is unavailable; trade not executed.")
        else:
            entry_price = judge_entry if judge_entry > 0 else 120.0
            order_symbol = f"{underlying}{int(strike)}{opt_type}"

        # Keep the Judge's risk shape (% distance) but anchor it to the real entry price
        if judge_entry > 0 and 0 < judge_sl < judge_entry:
            sl_pct = (judge_entry - judge_sl) / judge_entry
        else:
            sl_pct = 0.20
        if judge_entry > 0 and judge_tgt > judge_entry:
            tgt_pct = (judge_tgt - judge_entry) / judge_entry
        else:
            tgt_pct = 0.30
        stop_loss = round(entry_price * (1 - sl_pct), 2)
        target = round(entry_price * (1 + tgt_pct), 2)
        if override_payload:
            if override_payload.get("stop_loss"):
                stop_loss = float(override_payload["stop_loss"])
            if override_payload.get("target"):
                target = float(override_payload["target"])
        lot_size = int(quote["lot_size"] if quote else spec["lot_size"])
        stop_loss, target = compute_clamped_sl_target(
            underlying, entry_price, stop_loss, target, quantity=lots * lot_size)

        if auto:
            opt_check = option_validation(quote or {}, entry_price, stop_loss, target, lots*lot_size,
                datetime.now(IST), lambda buy,sell: calculate_trade_charges(buy,sell,underlying=underlying)['total_charges'],
                settings.QUANT_MIN_NET_RR, settings.QUANT_MAX_SPREAD_PCT)
            opt_check["quote_exchange_timestamp"] = quote.get("exchange_timestamp") if quote else None
            opt_check["receipt_timestamp"] = quote.get("receipt_timestamp") if quote else None
            opt_check["quote_transport"] = quote.get("quote_transport") if quote else None
            opt_check["expiry"] = quote.get("expiry") if quote else session.market_snapshot.option_expiry
            opt_check["bid"] = quote.get("bid") if quote else None
            opt_check["ask"] = quote.get("ask") if quote else None
            opt_check["bid_qty"] = quote.get("bid_qty") if quote else None
            opt_check["ask_qty"] = quote.get("ask_qty") if quote else None
            opt_check["depth_supplied"] = bool(quote and quote.get("depth_top"))
            opt_check["depth_top"] = quote.get("depth_top") if quote else None
            opt_check["decision_price"] = sim_result["base_side_price"] if sim_result else entry_price
            opt_check["base_side_price"] = sim_result["base_side_price"] if sim_result else None
            opt_check["slippage_per_unit"] = sim_result["slippage_per_unit"] if sim_result else None
            opt_check["levels_used"] = sim_result["levels_used"] if sim_result else None
            opt_check["fill_simulation_status"] = sim_result["status"] if sim_result else None
            opt_check["validated_at"] = datetime.now(IST).isoformat()
            session.execution_validation = opt_check
            if not opt_check['eligible']:
                await self._persist(session)
                raise ValueError('Option validation: ' + ' '.join(opt_check['reasons']))
            if (datetime.now(IST)-stamp).total_seconds() > settings.QUANT_MAX_VERDICT_AGE_SECONDS:
                raise ValueError('AI verdict expired during execution validation.')
        order_req = {
            "symbol": order_symbol,
            "underlying": underlying,
            "strike": strike,
            "option_type": opt_type,
            "lots": max(1, lots),
            "lot_size": lot_size,
            "side": "BUY",
            "order_type": "MARKET",
            "price": entry_price,
            "current_ltp": entry_price,
            "stop_loss": stop_loss,
            "target": target,
        }

        execution_snapshot=evidence_snapshot.model_dump(mode="json")
        if auto:
            execution_snapshot.update(quant_version="quant-v1", execution_validation=session.execution_validation)
            if is_nifty_judge_paper_policy(underlying,session.quantitative_validation):
                execution_snapshot["quant_policy"]=session.quantitative_validation["policy"]
                execution_snapshot["all_agents_gemini"]=all(agent.analysis_source=="gemini" for agent in (session.bull,session.bear,judge))
        progress("ENTERING_PAPER_WALLET")
        order_res = await paper_engine.place_order(order_req, user_id=user_id, ai_evidence={
            "debate_id": session.id, "auto_executed": auto,
            "snapshot": execution_snapshot, "confidence": judge.confidence,
            "verdict_timestamp": session.market_snapshot.timestamp if auto else None,
            "progress":progress if trace else None,
        })
        if order_res.get("status") != "EXECUTED" or not order_res.get("position_id"):
            reason = order_res.get("reject_reason") or order_res.get("message") or "Order did not open a position."
            if auto and underlying == "NIFTY" and order_res.get("reject_code") == "FILL_FRESHNESS_EXPIRED":
                raise FillFreshnessExpired(reason)
            raise ValueError(reason)

        session.executed = True
        session.auto_executed = auto
        session.user_id = user_id
        session.order_id = order_res.get("order_id")
        session.position_id = order_res.get("position_id")
        session.exec_entry_price = entry_price
        session.exec_symbol = order_symbol
        session.skip_reason = None
        if trace: _execution_stage(session,"SAVING_DEBATE_LINK",status="EXECUTED")
        await self._persist(session)

        return {
            "status": "success",
            "debate_id": session.id,
            "verdict": verdict,
            "entry_price": entry_price,
            "stop_loss": stop_loss,
            "target": target,
            "symbol": order_symbol,
            "order": order_res,
        }

    async def reconcile_execution_outcome(self, sess: DebateSession, reason: str) -> str:
        """A cancelled attempt is never retried here; check exact durable fill."""
        if not sess.executed:
            async with paper_engine._lock:
                async with async_session_factory() as db:
                    row=(await db.execute(select(AITradeEvidenceModel.auto_executed,PaperTradeModel).join(
                        PaperTradeModel,and_(PaperTradeModel.id==AITradeEvidenceModel.position_id,
                                             PaperTradeModel.user_id==AITradeEvidenceModel.user_id))
                        .where(AITradeEvidenceModel.debate_id==sess.id,AITradeEvidenceModel.user_id==sess.user_id))).one_or_none()
                if row:
                    auto_flag,trade=row
                    _apply_durable_fill(sess,trade,auto_flag)
                    if trade.status=="ACTIVE" and trade.id not in paper_engine.active_positions:
                        paper_engine.active_positions[trade.id]=trade.to_dict()
        if sess.executed:
            sess.skip_reason=None
            _execution_stage(sess,"DURABLE_FILL_CONFIRMED",status="EXECUTED",recovery_reason=reason)
            await self._persist(sess)
            return "EXECUTED"
        stage=(sess.execution_attempt or {}).get("stage")
        if stage in ("COMMITTING_FILL","COMMITTED_FILL","SAVING_DEBATE_LINK"):
            sess.skip_reason=None
            _execution_stage(sess,stage,status="OUTCOME_UNCONFIRMED",failure_reason=reason)
            await self._persist(sess)
            return "OUTCOME_UNCONFIRMED"
        await self.mark_skipped(sess,reason)
        return "NOT_EXECUTED"

    async def mark_skipped(self, session: DebateSession, reason: str) -> None:
        if session.executed:
            session.skip_reason=None
        else:
            session.skip_reason=reason
            if session.execution_attempt:
                session.execution_attempt={**session.execution_attempt,"status":"NOT_EXECUTED","failure_reason":reason}
        await self._persist(session)

    async def _persist_job_meta(self, job: dict[str, Any]) -> None:
        """Best-effort, bounded persistence of lightweight job metadata in app_kv for restart recovery."""
        try:
            from mcx_storage import edit
            meta = {
                "job_id": job["job_id"],
                "user_id": job.get("user_id"),
                "symbol": job.get("symbol"),
                "source": job.get("source"),
                "request_id": job.get("request_id"),
                "status": job.get("status"),
                "stage": job.get("stage"),
                "elapsed_sec": job.get("elapsed_sec", 0.0),
                "timings": dict(job.get("timings") or {}),
                "error": job.get("error"),
                "session_id": getattr(job.get("session"), "id", None),
                "owner": job.get("owner"),
                "updated_at": time.time(),
            }
            async def _save():
                async with edit("debate-jobs-v1", dict) as store:
                    store[job["job_id"]] = meta
                    if len(store) > 30:
                        oldest = sorted(store.keys(), key=lambda k: float((store[k] or {}).get("updated_at") or 0.0))
                        for k in oldest[: len(store) - 30]:
                            store.pop(k, None)
            await asyncio.wait_for(_save(), timeout=2.0)
        except Exception:
            pass

    async def start_debate_job(self, symbol: str = "NIFTY", user_id: Optional[int] = None, *, source: str = "manual", request_id: Optional[str] = None) -> dict[str, Any]:
        """Start an asynchronous debate job with duplicate-request protection and stage tracking."""
        import time as _t
        import uuid as _u
        sym = require_active_index(symbol)
        if not hasattr(self, "_jobs"):
            self._jobs: dict[str, dict[str, Any]] = {}
        if not hasattr(self, "_owner_id"):
            self._owner_id = _u.uuid4().hex[:12]
        # Deduplicate active in-flight job or idempotent request_id for same user + symbol
        for existing in self._jobs.values():
            if existing.get("user_id") == user_id and existing.get("symbol") == sym:
                if existing.get("status") in ("QUEUED", "RUNNING") or (request_id and existing.get("request_id") == request_id):
                    return {k: v for k, v in existing.items() if k != "task"}

        job_id = f"job-{_u.uuid4().hex[:12]}"
        job: dict[str, Any] = {
            "job_id": job_id,
            "user_id": user_id,
            "symbol": sym,
            "source": source,
            "request_id": request_id,
            "owner": self._owner_id,
            "status": "QUEUED",
            "stage": "QUEUED",
            "started_at": _t.monotonic(),
            "elapsed_sec": 0.0,
            "timings": {},
            "error": None,
            "session": None,
        }
        self._jobs[job_id] = job
        # Never evict an active job: eviction would defeat duplicate protection.
        for oldest in list(self._jobs):
            if len(self._jobs) <= 50:
                break
            if self._jobs[oldest]["status"] in ("COMPLETED", "FAILED"):
                self._jobs.pop(oldest, None)

        def on_progress(stage: str, extra: dict[str, Any]) -> None:
            job["status"] = "RUNNING"
            job["stage"] = stage
            job["elapsed_sec"] = round(_t.monotonic() - job["started_at"], 2)
            job["timings"].update(extra)

        async def _runner() -> None:
            asyncio.create_task(self._persist_job_meta(job))
            try:
                job["status"] = "RUNNING"
                with debate_context(job["timings"], timeout=DEBATE_TIMEOUT_SECONDS):
                    session = await asyncio.wait_for(
                        self.run_debate(sym, user_id=user_id, progress_cb=on_progress),
                        timeout=DEBATE_TIMEOUT_SECONDS,
                    )
                job["elapsed_sec"] = round(_t.monotonic() - job["started_at"], 2)
                job["stage"] = "COMPLETED"
                job["status"] = "COMPLETED"
                job["session"] = session
                job["timings"]["total_sec"] = job["elapsed_sec"]
            except asyncio.TimeoutError as exc:
                job["elapsed_sec"] = round(_t.monotonic() - job["started_at"], 2)
                job["failed_stage"] = job["stage"]
                job["stage"] = "FAILED"
                job["status"] = "FAILED"
                job["error"] = f"AI Debate timed out after {job['elapsed_sec']}s (last stage: {job['failed_stage']})." + (f" {exc}" if str(exc) else "")
                self._last_trace = {k: v for k, v in job.items() if k not in ("task", "session", "user_id")}
            except asyncio.CancelledError:
                job.update(failed_stage=job["stage"], stage="FAILED", status="FAILED", error="Debate cancelled")
                raise
            except Exception as exc:
                job["failed_stage"] = job["stage"]
                job["elapsed_sec"] = round(_t.monotonic() - job["started_at"], 2)
                job["stage"] = "FAILED"
                job["status"] = "FAILED"
                # Expected validation errors contain useful candle/quota diagnostics.
                # Unexpected exceptions can contain DSNs/provider credentials; never expose them.
                from api_quota import QuotaExceeded
                job["error"] = (str(exc)[:500] or type(exc).__name__) if isinstance(exc, (ValueError, QuotaExceeded)) else f"{type(exc).__name__}: debate failed; inspect server logs"
                self._last_trace = {k: v for k, v in job.items() if k not in ("task", "session", "user_id")}
            else:
                self._last_trace = {k: v for k, v in job.items() if k not in ("task", "session", "user_id")}
            finally:
                await self._persist_job_meta(job)

        job["task"] = asyncio.create_task(_runner())
        return {k: v for k, v in job.items() if k != "task"}

    async def wait_debate_job(self, job_id: str, user_id: Optional[int] = None) -> DebateSession:
        """Attach to the shared job; cancellation of a waiter must not cancel another caller."""
        job = getattr(self, "_jobs", {}).get(job_id)
        if not job or job.get("user_id") != user_id:
            raise ValueError("Debate job not found")
        await asyncio.shield(job["task"])
        if job["status"] != "COMPLETED" or job["session"] is None:
            raise ValueError(job.get("error") or "AI Debate failed")
        return job["session"]

    def last_trace(self) -> Optional[dict[str, Any]]:
        return getattr(self, "_last_trace", None)

    def get_active_or_recent_job(self, symbol: str = "NIFTY", user_id: Optional[int] = None, request_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        sym = require_active_index(symbol)
        for job in reversed(list(getattr(self, "_jobs", {}).values())):
            if job.get("user_id") != user_id or job.get("symbol") != sym:
                continue
            if job.get("status") in ("QUEUED", "RUNNING") or (request_id and job.get("request_id") == request_id):
                out = {k: v for k, v in job.items() if k != "task"}
                if out.get("status") in ("QUEUED", "RUNNING"):
                    out["elapsed_sec"] = round(time.monotonic() - job["started_at"], 2)
                return out
        return None

    async def get_debate_job_with_recovery(self, job_id: str, user_id: Optional[int] = None) -> Optional[dict[str, Any]]:
        live = self.get_debate_job(job_id, user_id=user_id)
        if live is not None:
            return live
        try:
            from mcx_storage import read
            store = await asyncio.wait_for(read("debate-jobs-v1", dict), timeout=2.0)
            meta = store.get(job_id)
            if not isinstance(meta, dict) or meta.get("user_id") != user_id:
                return None
            out = dict(meta)
            owner_id = getattr(self, "_owner_id", None)
            if out.get("status") == "COMPLETED" and out.get("session_id"):
                sid = out["session_id"]
                sess = next((s for s in self._sessions if s.id == sid), None)
                out["session"] = sess
                return out
            if out.get("status") in ("QUEUED", "RUNNING") and out.get("owner") != owner_id:
                out["status"] = "FAILED"
                out["stage"] = "FAILED"
                out["error"] = "Debate interrupted by server restart; please retry."
            return out
        except Exception:
            return None

    def get_debate_job(self, job_id: str, user_id: Optional[int] = None) -> Optional[dict[str, Any]]:
        if not hasattr(self, "_jobs"):
            return None
        job = self._jobs.get(job_id)
        if not job or job.get("user_id") != user_id:
            return None
        out = {k: v for k, v in job.items() if k != "task"}
        if out.get("status") in ("QUEUED", "RUNNING"):
            import time as _t
            out["elapsed_sec"] = round(_t.monotonic() - job["started_at"], 2)
        return out


debate_engine = DebateEngine.get_instance()
