"""
TradeLab Paper Trading Backend - FastAPI Application.

Serves complete TradeLab API:
- Spot indices & live/historical candlestick charts
- Full Option Chain with Black-Scholes Greeks, PCR, and Max Pain
- Paper Trading Execution Engine (Wallet, Orders, Positions, SL/Target)
- Analytics (Strike-wise OI, PCR, P&L Calendar Heatmap)
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager
from typing import Any, Optional

# Ensure backend directory and its subdirectories are on sys.path
_backend_dir = str(Path(__file__).resolve().parent)
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import TimeoutError as DatabasePoolTimeout

from angel_service import angel_service
from auth import auth_router, decode_access_token, get_current_user, get_optional_user
from config import ACTIVE_INDEX_SYMBOLS, require_active_index, INDEX_CONFIG, get_session_bounds, normalize_index_symbol, settings, is_trading_day
from database import DailyReportModel, PaperTradeModel, UserModel, async_session_factory, engine, init_db
from debate_engine import debate_engine
from agents import daily_report_agent, report_agent
from greeks import BlackScholesEngine
from keep_alive import keep_alive_manager
from paper_engine import paper_engine
from replay_engine import replay_engine
from scheduler import get_scheduler
from scrip_master import scrip_master
from mcx_market import configured_mcx_bounds, historical_mcx_bounds, select_contracts, quote_view
from mcx_pause import pause_active
from quant_engine import validated_bars, frame_features

logger = logging.getLogger("tradelab_main")
logging.basicConfig(level=logging.INFO)

# Background MTM periodic task
_mtm_task: Optional[asyncio.Task] = None


class ConnectionManager:
    """Manages real-time WebSocket connections for live terminal tick broadcasting."""

    def __init__(self) -> None:
        self.active_connections: dict[WebSocket, Optional[int]] = {}
        self.market_selections = {}
        self.send_locks = {}

    async def connect(self, websocket: WebSocket, user_id: Optional[int]) -> None:
        await websocket.accept()
        self.active_connections[websocket] = user_id
        self.send_locks[websocket] = asyncio.Lock()
        logger.info("WebSocket terminal client connected. Total clients: %d", len(self.active_connections))

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.pop(websocket, None)
            self.market_selections.pop(websocket,None)
            self.send_locks.pop(websocket,None)
            logger.info("WebSocket terminal client disconnected. Remaining: %d", len(self.active_connections))

    async def broadcast(self, message: dict[str, Any]) -> None:
        async def deliver(connection):
            try:
                await self.send(connection,message)
            except Exception:
                self.disconnect(connection)
                try: await asyncio.wait_for(connection.close(code=1011),timeout=1)
                except Exception: pass
        await asyncio.gather(*(deliver(c) for c, owner in list(self.active_connections.items())
            if message.get('type')!='ORDER_UPDATE' or owner is not None and owner==message.get('user_id')))

    async def send(self, connection, message):
        lock=self.send_locks.get(connection)
        if lock is None: return
        async with lock:
            await asyncio.wait_for(connection.send_json(message),timeout=2)


ws_manager = ConnectionManager()


async def _market_push_loop():
    from market_push import snapshot
    while True:
        await asyncio.sleep(1)
        now=datetime.now(ZoneInfo('Asia/Kolkata'))
        async def send(connection,wanted):
            try:
                rows=[] if replay_engine.is_replaying else snapshot(angel_service.stream,wanted,now,get_session_bounds,configured_mcx_bounds,settings.BROKER_QUOTE_MAX_AGE_SECONDS)
                await ws_manager.send(connection,{'type':'MARKET_QUOTES','quotes':rows})
            except Exception:
                ws_manager.disconnect(connection)
                try: await asyncio.wait_for(connection.close(code=1011),timeout=1)
                except Exception: pass
        if ws_manager.market_selections:
            await asyncio.gather(*(send(c,w) for c,w in list(ws_manager.market_selections.items())))



async def _on_paper_trading_change(user_id: Optional[int] = None) -> None:
    """Callback triggered whenever paper_engine creates, fills, updates, or exits trades."""
    if user_id is not None and user_id in ws_manager.active_connections.values():
        try:
            # Invalidate account data instead of loading and broadcasting complete history.
            # Clients refresh through their authenticated REST endpoint and coalesce events.
            await ws_manager.broadcast({
                "type": "ORDER_UPDATE",
                "user_id": user_id,
                "refresh": True,
            })
        except Exception as exc:
            logger.debug("Failed to broadcast trading state update: %s", exc)


paper_engine.register_change_callback(_on_paper_trading_change)

_last_eod_report_date: Optional[str] = None


async def _generate_eod_reports(date_str: str) -> None:
    """Generate separate reports only for accounts with trades that day."""
    async with async_session_factory() as session:
        rows = await session.execute(select(PaperTradeModel.user_id).where(
            (PaperTradeModel.created_at.startswith(date_str) | PaperTradeModel.closed_at.startswith(date_str))).distinct())
        owners = rows.scalars().all()
    for uid in owners:
        try:
            await report_agent.get_or_generate_report(date_str=date_str, user_id=uid, force_refresh=True)
        except Exception:
            logger.exception("Automatic report failed for account %s", uid)



async def _periodic_mtm_loop() -> None:
    """Periodically update paper positions MTM (with REAL Angel One option prices) and square-off."""
    global _last_eod_report_date
    while True:
        try:
            await asyncio.sleep(0.5)
            # Automatic End-of-Day Daily Trading Report generation at 15:30 IST
            now_dt = datetime.now(tz=ZoneInfo("Asia/Kolkata"))
            today_str = now_dt.strftime("%Y-%m-%d")
            time_str = now_dt.strftime("%H:%M:%S")
            bounds = get_session_bounds(now_dt)
            if bounds and now_dt.time() >= bounds[1] and _last_eod_report_date != today_str:
                _last_eod_report_date = today_str
                logger.info("Market closed at %s. Triggering automatic Daily Trading Report for %s.", time_str, today_str)
                asyncio.create_task(_generate_eod_reports(today_str))

            if replay_engine.is_replaying and _is_market_open() and not settings.ALLOW_OFFHOURS_TRADING:
                logger.info("Market opened: stopping Historical Replay so live prices resume.")
                await replay_engine.stop_replay()

            has_work = bool(paper_engine.active_positions or paper_engine.active_orders)
            if not has_work and not ws_manager.active_connections:
                await asyncio.sleep(1.5)
                continue

            # Always fetch latest spots for WebSocket streaming and MTM
            spots = []

            # Only update live prices if replay mode is not active and positions exist
            if not replay_engine.is_replaying and has_work:
                quotes_dict: dict[str, float] = {}
                live_feed = angel_service.is_configured()

                if live_feed:
                    if _is_market_open():
                        await angel_service.ensure_contracts()
                        # Routine MTM is WebSocket-only. Missing quotes mark the position stale;
                        # durable exit intents and explicit execution still use fresh executable recovery.
                        quotes_dict.update(await angel_service.executable_prices(list(paper_engine.active_positions.values()), websocket_only=True))
                        quotes_dict.update(await angel_service.executable_prices(list(paper_engine.active_orders.values()), entering=True))
                elif settings.ALLOW_SIMULATED_TRADING:
                    spots = await angel_service.get_spot_indices()
                    # Offline / dev mode only: theoretical Black-Scholes prices
                    for s in spots:
                        sym = s["symbol"]
                        spot_p = float(s["ltp"])
                        quotes_dict[sym] = spot_p
                        spec = INDEX_CONFIG.get(sym, INDEX_CONFIG["NIFTY"])
                        step = spec["strike_step"]
                        atm = int(round(spot_p / step) * step)
                        for offset in range(-8, 9):
                            k = atm + (offset * step)
                            ce_p = BlackScholesEngine.calculate_price(spot_p, k, 3.0 / 365.0, iv=0.15, option_type="CE")
                            pe_p = BlackScholesEngine.calculate_price(spot_p, k, 3.0 / 365.0, iv=0.15, option_type="PE")
                            quotes_dict[f"{sym}{k}CE"] = ce_p
                            quotes_dict[f"{sym}{k}PE"] = pe_p

                await paper_engine.update_market_prices(quotes_dict)
                if live_feed or settings.ALLOW_SIMULATED_TRADING:
                    await paper_engine.check_intraday_squareoff(fresh_quotes=quotes_dict)

            # Live index ticks only during NSE hours. Closed-market browser
            # sessions already have INIT/last-known prices and replay has its
            # own stream; never re-authenticate the broker on the 0.5s UI loop.
            if ws_manager.active_connections and _is_market_open() and not replay_engine.is_replaying:
                spots = spots or await angel_service.get_spot_indices()
                await ws_manager.broadcast({
                    "type": "TICK",
                    "indices": spots,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Error in periodic MTM loop: %s", exc)
            await asyncio.sleep(2.0)


def _warmup_exchange_open(now: datetime, bounds) -> bool:
    return bool(bounds and bounds[0] <= now.time() < bounds[1])


def _nse_history_backfill_window(now: datetime, bounds) -> bool:
    """NIFTY only: warm completed history in the thirty minutes before open."""
    if not bounds:
        return False
    start=datetime.combine(now.date(),bounds[0],tzinfo=now.tzinfo)
    end=datetime.combine(now.date(),bounds[1],tzinfo=now.tzinfo)
    return start-timedelta(minutes=30) <= now < end


def _mcx_history_backfill_window(now: datetime, bounds) -> bool:
    """Use the verified commodity calendar, including special late opens."""
    if not bounds:
        return False
    start=datetime.combine(now.date(),bounds[0],tzinfo=now.tzinfo)
    end=datetime.combine(now.date(),bounds[1],tzinfo=now.tzinfo)
    return start-timedelta(minutes=30) <= now < end


async def _historical_warmup_loop():
    await asyncio.sleep(8.0)
    restored = False
    while True:
        now = datetime.now(ZoneInfo('Asia/Kolkata'))
        nse_open = _nse_history_backfill_window(now, get_session_bounds(now))
        mcx_open = settings.MCX_RESEARCH_ENABLED and _mcx_history_backfill_window(now, configured_mcx_bounds(now))
        try:
            if settings.CLOUD_PRODUCTION and angel_service.is_configured():
                # Keep last-known completed history available on a closed-day
                # cold start, but do not continuously backfill the broker or
                # rewrite historical blobs outside the applicable exchange session.
                if not restored and not nse_open:
                    await angel_service.refresh_market_cache("NIFTY", persist=False)
                if nse_open:
                    await angel_service.warmup_historical("NIFTY")
                if settings.MCX_RESEARCH_ENABLED and (mcx_open or not restored):
                    await angel_service.ensure_contracts()
                    _, future, _, _, _=select_contracts(scrip_master.mcx_contracts(), now.date())
                    requested=[c for ts,c in angel_service._requested_futures.values() if time.time()-ts<600 and c.expiry>=now.date().isoformat()]
                    targets={c.symbol:c for c in ([future] if future else [])+requested}
                    for c in targets.values():
                        if mcx_open:
                            await angel_service.warmup_historical('CRUDEOIL',c)
                        else:
                            await angel_service.refresh_market_cache('CRUDEOIL',c,persist=False)
                restored = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Historical warmup cycle skipped: %s", exc)
        await asyncio.sleep(15.0 if nse_open or mcx_open else 60.0)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _mtm_task
    logger.info("Initializing TradeLab Backend...")
    # Initialize SQLite database schema
    await init_db()
    # Restore active paper positions from SQLite into memory
    await paper_engine.restore_from_db()
    # Restore AI debate history from the database and resume the auto-debate scheduler if it was on
    await debate_engine.load_history()
    await get_scheduler().restore()
    # Open sessions authenticate immediately; closed sessions wait for the
    # broker stream/session-aware on-demand paths rather than login on boot.
    now = datetime.now(ZoneInfo('Asia/Kolkata'))
    if _warmup_exchange_open(now, get_session_bounds(now)) or _warmup_exchange_open(now, configured_mcx_bounds(now)):
        asyncio.create_task(angel_service.authenticate())
    angel_service.stream.watch([(INDEX_CONFIG[sym]['exchange'], INDEX_CONFIG[sym]['token']) for sym in ACTIVE_INDEX_SYMBOLS] + [('NSE','99926017')], persistent=True)
    asyncio.create_task(angel_service.ensure_contracts())
    _mtm_task = asyncio.create_task(_periodic_mtm_loop())
    from mcx_ai import monitor_loop, scheduler_loop
    from market_monitor import market_monitor_loop
    from shadow_engine import monitor_shadow_loop
    mcx_tick_monitor=None
    if settings.CLOUD_PRODUCTION:
        from mcx_exit_monitor import McxExitMonitor
        mcx_tick_monitor=McxExitMonitor(angel_service)
    mcx_tasks = [asyncio.create_task(monitor_loop(mcx_tick_monitor)), asyncio.create_task(scheduler_loop()), asyncio.create_task(monitor_shadow_loop()), asyncio.create_task(market_monitor_loop()), asyncio.create_task(_market_push_loop()), asyncio.create_task(_historical_warmup_loop())]
    if mcx_tick_monitor: mcx_tasks.append(asyncio.create_task(mcx_tick_monitor.run()))
    if settings.CLOUD_PRODUCTION:
        from exit_monitor import ExitMonitor
        exit_monitor=ExitMonitor(paper_engine,angel_service)
        mcx_tasks.append(asyncio.create_task(exit_monitor.run()))
    if getattr(settings, "ENABLE_KEEP_ALIVE", True):
        asyncio.create_task(keep_alive_manager.start())
    yield
    for task in mcx_tasks: task.cancel()
    await asyncio.gather(*mcx_tasks, return_exceptions=True)
    if _mtm_task and not _mtm_task.done():
        _mtm_task.cancel()
        await asyncio.gather(_mtm_task, return_exceptions=True)
    try:
        await keep_alive_manager.stop()
    except Exception as exc:
        logger.warning("Error stopping keep-alive service: %s", exc)
    try:
        await get_scheduler().shutdown()
    except Exception as exc:
        logger.warning("Error stopping scheduler on shutdown: %s", exc)
    # The warmup tasks are now stopped; the broker stream still exists. Flush
    # completed NIFTY observations once, bypassing only our 5-minute DB throttle.
    if settings.CLOUD_PRODUCTION and angel_service.is_configured():
        try:
            await asyncio.wait_for(angel_service.checkpoint_nifty_before_shutdown(), timeout=12.0)
        except asyncio.TimeoutError:
            logger.warning("Final NIFTY candle checkpoint timed out; missing slots remain for recovery.")
        except Exception:
            logger.warning("Final NIFTY candle checkpoint failed; missing slots remain for recovery.")
    if settings.CLOUD_PRODUCTION and settings.MCX_RESEARCH_ENABLED and angel_service.is_configured():
        try:
            await asyncio.wait_for(angel_service.checkpoint_mcx_before_shutdown(), timeout=12.0)
        except asyncio.TimeoutError:
            logger.warning("Final MCX candle checkpoint timed out; missing slots remain for recovery.")
        except Exception:
            logger.warning("Final MCX candle checkpoint failed; missing slots remain for recovery.")
    await angel_service.close()
    await replay_engine.stop_replay()
    logger.info("TradeLab Backend shutdown complete.")


app = FastAPI(
    title="TradeLab Paper Trading API",
    description="Professional Indian Options Paper Trading Platform",
    version="2.0.0",
    lifespan=lifespan,
)

# ── GZip Compression (reduces JSON bandwidth usage ~70-85%) ──────────────────
app.add_middleware(GZipMiddleware, minimum_size=1024)

# ── CORS Middleware ──────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://papertrade-ebon.vercel.app",
        "http://localhost:5173",
        "http://localhost:3000",
        "http://localhost:8000",
    ],
    allow_origin_regex=r"^https://.*\.vercel\.app$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(DatabasePoolTimeout)
async def database_pool_timeout_handler(request: Request, exc: DatabasePoolTimeout):
    # A saturated pool is a temporary capacity failure, not a corrupted
    # trade or successful response. Avoid repeated multi-line tracebacks.
    logger.warning("Database connections busy on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=503,
                        content={"detail": "Database temporarily busy; retry shortly."},
                        headers={"Retry-After": "10"})


# ── Global 500 Handler (preserves CORS headers so browsers see real errors) ──
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled server error on %s %s", request.method, request.url.path)
    headers = {}
    origin = request.headers.get("origin")
    if origin and (
        origin in (
            "https://papertrade-ebon.vercel.app",
            "http://localhost:5173",
            "http://localhost:3000",
            "http://localhost:8000",
        )
        or origin.endswith(".vercel.app")
    ):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error ({type(exc).__name__})."},
        headers=headers,
    )

# ── Authentication Router ────────────────────────────────────────────────────
app.include_router(auth_router)


# ── Pydantic Request Models ──────────────────────────────────────────────────
class OrderCreateRequest(BaseModel):
    symbol: Optional[str] = Field(default="", description="Trading symbol e.g. NIFTY26112025400CE")
    underlying: str = Field(default="NIFTY", description="Underlying index: NIFTY, BANKNIFTY, FINNIFTY, SENSEX")
    strike: float = Field(default=0.0, description="Strike price")
    option_type: str = Field(default="CE", description="CE or PE")
    lots: int = Field(default=1, ge=1, le=50, description="Number of lots")
    request_id: Optional[str] = Field(default=None, min_length=8, max_length=80)
    side: str = Field(default="BUY", description="BUY or SELL")
    order_type: str = Field(default="MARKET", description="MARKET, LIMIT, or SL")
    price: float = Field(default=0.0, description="Limit price for LIMIT orders")
    trigger_price: float = Field(default=0.0, description="Trigger price for SL orders")
    stop_loss: Optional[float] = Field(default=None, ge=0, description="Optional stop loss level")
    target: Optional[float] = Field(default=None, ge=0, description="Optional profit target level")
    current_ltp: Optional[float] = Field(default=None, description="Current LTP estimate")
    expiry: Optional[str] = Field(default=None, description="Expiry ISO date (YYYY-MM-DD); nearest if omitted")
    stop_loss_pct: Optional[float] = Field(default=None, gt=0, lt=100, description="SL as % below the live fill price")
    target_pct: Optional[float] = Field(default=None, gt=0, description="Target as % above the live fill price")


class UpdateSLRequest(BaseModel):
    stop_loss: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    target: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)


class StrategyLeg(BaseModel):
    strike: float
    option_type: str = Field(default="CE", description="CE or PE")
    side: str = Field(default="BUY", description="BUY or SELL")
    quantity: int = Field(default=25, ge=1)
    price: float = Field(default=0.0, ge=0.0)


class PayoffRequest(BaseModel):
    symbol: str = "NIFTY"
    spot: Optional[float] = None
    legs: list[StrategyLeg]


class DebateRunRequest(BaseModel):
    symbol: str = Field(default="NIFTY", description="Index symbol: NIFTY or BANKNIFTY")
    request_id: Optional[str] = Field(default=None, description="Optional client idempotency key for job recovery")


class DebateExecuteRequest(BaseModel):
    lots: int = Field(default=1, ge=1, description="Number of lots to execute")
    strike: Optional[float] = None
    option_type: Optional[str] = None
    price: Optional[float] = None
    stop_loss: Optional[float] = None
    target: Optional[float] = None


class SchedulerStartRequest(BaseModel):
    interval_minutes: int = Field(default=5, description="Interval in minutes: 3, 5, 10, or 15")
    symbol: str = Field(default="NIFTY", description="Underlying index: NIFTY or BANKNIFTY")
    auto_execute: bool = Field(default=False, description="Auto-execute Judge trades if confidence >= 70%")
    market_hours_only: bool = Field(default=True, description="Only debate 09:15-15:30 IST on weekdays")
    lots: int = Field(default=1, ge=1, le=50, description="Lots per auto-executed trade")


class ReportGenerateRequest(BaseModel):
    date: Optional[str] = Field(default=None, description="Report date in YYYY-MM-DD format")


# ── Real-Time WebSocket Terminal Feed ────────────────────────────────────────
@app.websocket("/ws/terminal")
async def websocket_terminal_endpoint(websocket: WebSocket, token: Optional[str] = Query(None)):
    """Real-time streaming tick feed for options chain, MTM, and order updates."""
    user_id: Optional[int] = None
    if settings.CLOUD_PRODUCTION and websocket.headers.get('origin') != 'https://papertrade-ebon.vercel.app':
        await websocket.close(code=1008)
        return
    if settings.CLOUD_PRODUCTION and not token:
        await websocket.close(code=1008)
        return
    if token:
        try:
            payload = decode_access_token(token)
            user_id = int(payload["sub"])
            async with async_session_factory() as session:
                if await session.get(UserModel, user_id) is None:
                    raise ValueError("Unknown user")
        except Exception:
            await websocket.close(code=1008)
            return
    await ws_manager.connect(websocket, user_id)
    try:
        spots = await angel_service.get_spot_indices()
        state = await paper_engine.get_state(user_id=user_id) if user_id is not None else None
        replay = replay_engine.get_state()
        await ws_manager.send(websocket,{
            "type": "INIT",
            "indices": spots,
            "trading_state": state,
            "replay_state": replay,
        })
        while True:
            if token: decode_access_token(token)
            try: msg=await asyncio.wait_for(websocket.receive_text(),timeout=30)
            except asyncio.TimeoutError: continue
            if msg == 'ping':
                async with ws_manager.send_locks[websocket]:
                    await asyncio.wait_for(websocket.send_text('pong'),timeout=2)
                continue
            if user_id is not None and len(msg)<=24000:
                import json
                from market_push import selection
                try:
                    request=json.loads(msg)
                    if isinstance(request,dict) and request.get('type')=='MARKET_SUBSCRIBE':
                        ws_manager.market_selections[websocket]=selection(request.get('contracts'),scrip_master,datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat())
                except (ValueError,TypeError): continue
    except (WebSocketDisconnect, asyncio.CancelledError):
        ws_manager.disconnect(websocket)
    except Exception as exc:
        logger.debug("WebSocket exception: %s", exc)
        ws_manager.disconnect(websocket)
        try: await websocket.close(code=1008)
        except Exception: pass


# ── System & Status Endpoints ────────────────────────────────────────────────
@app.get("/api/health")
@app.get("/healthz")
@app.get("/api/ping")
async def health_check():
    """Lightweight 200 OK endpoint to reset cloud hosting idle timers (Render, Railway)."""
    db_dialect = engine.dialect.name
    is_postgres = db_dialect == "postgresql"
    return {
        "status": "ok",
        "service": "TradeLab Paper Trading Engine",
        "database": {
            "dialect": db_dialect,
            "provider": "Supabase PostgreSQL" if is_postgres else "Local SQLite",
            "is_postgres": is_postgres,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "keep_alive": keep_alive_manager.get_status(),
    }


@app.get("/api/keep-alive/status")
async def get_keep_alive_status():
    """Return diagnostics on the Render self-ping keep-alive loop."""
    return keep_alive_manager.get_status()


@app.get("/api/monitor/summary")
async def get_live_market_monitor_summary(date: Optional[str] = Query(default=None, description="Optional IST date YYYY-MM-DD")):
    """Return 30-minute live-market snapshots & NO_TRADE reason history (NIFTY + MCX)."""
    from market_monitor import get_monitor_summary
    return await get_monitor_summary(date)


@app.post("/api/keep-alive/ping")
async def trigger_manual_keep_alive_ping():
    """Manually dispatch a keep-alive heartbeat ping immediately."""
    return await keep_alive_manager.ping_once()


def _is_market_open() -> bool:
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    bounds = get_session_bounds(now)
    if not bounds:
        return False
    return bounds[0] <= now.time() < bounds[1]


@app.get("/api/status")
async def get_system_status():
    """Return platform and Angel One connection health status."""
    angel_configured = angel_service.is_configured()
    replay_state = replay_engine.get_state()
    return {
        "status": "ONLINE",
        "angel_one_connected": angel_configured and angel_service.data_source == "live",
        "data_source": angel_service.data_source,
        "vix": angel_service.vix,
        "market_open": _is_market_open(),
        "broker_stream": angel_service.stream_status(),
        "v6_auto_execution_enabled": settings.V6_AUTO_EXECUTION_ENABLED and (not settings.CLOUD_PRODUCTION or settings.V62_AUTO_EXECUTION_VERIFIED),
        "mcx_research_enabled": settings.MCX_RESEARCH_ENABLED,
        "exchange_holidays_configured": bool(settings.EXCHANGE_HOLIDAYS.strip()),
        "allow_short_options": bool(settings.ALLOW_SHORT_OPTIONS and not settings.CLOUD_PRODUCTION),
        "mode": "REPLAY" if replay_state["is_replaying"] else "LIVE",
        "replay_active": replay_state["is_replaying"],
        "virtual_capital": settings.VIRTUAL_STARTING_CAPITAL,
        "available_indices": list(ACTIVE_INDEX_SYMBOLS),
        "last_debate_trace": debate_engine.last_trace(),
    }


# ── Market Data Endpoints ────────────────────────────────────────────────────
def active_index_or_400(symbol):
    try:
        return require_active_index(symbol)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


async def require_market_access(user: Optional[UserModel] = Depends(get_optional_user)):
    if settings.CLOUD_PRODUCTION and user is None:
        raise HTTPException(401, 'Sign in to access market data.')


@app.get('/api/broker/quota')
async def broker_quota_status(current_user: UserModel = Depends(get_current_user)):
    return await angel_service.quota_status()


@app.get('/api/gemini/quota')
async def gemini_quota_status(current_user: UserModel = Depends(get_current_user)):
    from gemini_gateway import models_status, token_status
    tok = await token_status()
    return {**tok, "models": await models_status()}


@app.get('/api/market/historical-readiness')
async def historical_readiness_endpoint(symbol: str = Query(default="NIFTY"), current_user: UserModel = Depends(get_current_user)):
    if symbol.upper() in ('MCX','CRUDEOIL'):
        await angel_service.ensure_contracts()
        _, future, _, _, _=select_contracts(scrip_master.mcx_contracts(),datetime.now(ZoneInfo('Asia/Kolkata')).date())
        if not future: return {'symbol':'MCX','timeframes':[]}
        await angel_service.refresh_market_cache('CRUDEOIL',future,restore=False,persist=False)
        return {'symbol':future.symbol,'timeframes':angel_service.historical_readiness('CRUDEOIL',future),'analysis_quality':angel_service.analysis_readiness('CRUDEOIL',future)}
    sym = active_index_or_400(symbol)
    await angel_service.refresh_market_cache(sym,restore=False,persist=False)
    return {"symbol": sym, "timeframes": angel_service.historical_readiness(sym), "analysis_quality": angel_service.analysis_readiness(sym)}


@app.get("/api/indices", dependencies=[Depends(require_market_access)])
async def get_indices():
    """Return real-time spot prices for major Indian benchmark indices."""
    if replay_engine.is_replaying:
        current_tick = replay_engine.get_current_tick()
        if current_tick:
            rep_sym = replay_engine.symbol
            spec = INDEX_CONFIG.get(rep_sym, INDEX_CONFIG["NIFTY"])
            spot = current_tick["close"]
            return [
                {
                    "symbol": rep_sym,
                    "name": spec["name"],
                    "trading_symbol": spec["trading_symbol"],
                    "token": spec["token"],
                    "exchange": spec["exchange"],
                    "ltp": spot,
                    "open": current_tick["open"],
                    "high": current_tick["high"],
                    "low": current_tick["low"],
                    "close": spot,
                    "net_change": round(spot - spec["default_spot"], 2),
                    "percent_change": round(((spot - spec["default_spot"]) / spec["default_spot"]) * 100, 2),
                    "timestamp": current_tick.get("timestamp"),
                }
            ]

    indices = await angel_service.get_spot_indices()
    return indices


@app.get("/api/mcx/market")
async def get_mcx_market(
    future: Optional[str] = Query(default=None, max_length=64),
    expiry: Optional[str] = Query(default=None, max_length=10),
    current_user: UserModel = Depends(get_current_user),
):
    """Read-only standard MCX CRUDEOIL contracts. No wallet or order path."""
    if not settings.MCX_RESEARCH_ENABLED:
        raise HTTPException(404, "MCX research disabled")
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    bounds = configured_mcx_bounds(now)
    await angel_service.ensure_contracts()
    try:
        futures, selected_future, expiries, selected_expiry, options = select_contracts(
            scrip_master.mcx_contracts(), now.date(), future, expiry)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not selected_future:
        raise HTTPException(503, "Current MCX Crude Oil contract master unavailable")
    fq = (await angel_service.get_token_quotes([("MCX",selected_future.token)])).get(selected_future.token)
    # Select a small strike window for viewing only. The option's underlying futures month
    # is not inferred from this price; the exact series is independently labelled.
    strikes = sorted({c.strike for c in options})
    if fq and strikes:
        atm = min(range(len(strikes)), key=lambda i:abs(strikes[i]-float(fq["ltp"])))
        strikes = strikes[max(0,atm-5):atm+6]
    else:
        strikes = []
    wanted = [c for c in options if c.strike in strikes][:22]
    oq = await angel_service.get_token_quotes([("MCX",c.token) for c in wanted])
    return {"market":"MCX", "instrument":"CRUDEOIL", "research_only":True,
            "session_status": "UNVERIFIED_OR_CLOSED" if not bounds else
                ("OPEN" if bounds[0]<=now.time()<bounds[1] else "CLOSED"),
            "session_open": bounds[0].isoformat(timespec="minutes") if bounds else None,
            "session_close": bounds[1].isoformat(timespec="minutes") if bounds else None,
            "calendar_valid_until":settings.MCX_SESSION_VALID_UNTIL,
            "calendar_holidays_configured":bool(settings.MCX_HOLIDAYS or settings.MCX_SPECIAL_SESSIONS),
            "future": quote_view(selected_future,fq), "futures": [quote_view(c,None) for c in futures],
            "option_expiries":expiries, "selected_expiry":selected_expiry,
            "options":[quote_view(c,oq.get(c.token)) for c in wanted],
            "manual_execution_enabled":bool(settings.MCX_SPECIFICATIONS_VERIFIED and settings.MCX_CALENDAR_VERIFIED),
            "warning":"Manual and automatic paper BUY require verified mapping, commodity specifications and calendar."}


@app.get("/api/mcx/candles")
async def get_mcx_candles(future: str = Query(..., max_length=64),
                          interval: str = Query(default="5m"),
                          current_user: UserModel = Depends(get_current_user)):
    if not settings.MCX_RESEARCH_ENABLED:
        raise HTTPException(404, "MCX research disabled")
    if interval not in ("1m","5m","15m","1h","1d"):
        raise HTTPException(400, "Unsupported timeframe")
    await angel_service.ensure_contracts()
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    try:
        _, contract, _, _, _ = select_contracts(scrip_master.mcx_contracts(), now.date(), future)
    except ValueError as exc:
        raise HTTPException(400,str(exc))
    span = {"1m":"5d","5m":"5d","15m":"15d","1h":"30d","1d":"1y"}[interval]
    meta = await angel_service.get_candles_with_meta("CRUDEOIL", interval, span, contract=contract)
    observed_at = datetime.now(ZoneInfo("Asia/Kolkata"))
    analysis = None
    reason = meta.get("reason")
    if meta.get("source") in ("live","cached"):
        try:
            analysis = frame_features(validated_bars(meta["candles"], observed_at, interval, historical_mcx_bounds))
        except ValueError as exc:
            reason = str(exc)
    return {**meta, "contract":contract.symbol,"analysis":analysis,"analysis_reason":reason,"research_only":True}


@app.post("/api/mcx/debate/run")
async def run_mcx_debate_endpoint(future: Optional[str] = Query(default=None,max_length=64),
    expiry: Optional[str] = Query(default=None,max_length=10), current_user: UserModel = Depends(get_current_user)):
    if current_user is None: raise HTTPException(401, "Sign in required")
    if not settings.MCX_RESEARCH_ENABLED: raise HTTPException(404,"MCX disabled")
    from mcx_ai import run
    try: return await run(current_user.id,future=future,expiry=expiry)
    except ValueError as exc: raise HTTPException(503,str(exc))


@app.get("/api/mcx/debate/status")
async def mcx_status_endpoint(current_user: UserModel = Depends(get_current_user)):
    if current_user is None: raise HTTPException(401,"Sign in required")
    from mcx_ai import status
    return await status(current_user.id)


@app.post("/api/mcx/debate/config")
async def mcx_config_endpoint(payload: dict[str,Any],current_user: UserModel = Depends(get_current_user)):
    if current_user is None: raise HTTPException(401,"Sign in required")
    from mcx_ai import configure
    try: return await configure(current_user.id,payload)
    except ValueError as exc: raise HTTPException(400,str(exc))


@app.get("/api/mcx/debate/history")
async def mcx_history_endpoint(limit: int = Query(30,ge=1,le=100),offset: int = Query(0,ge=0), current_user: UserModel = Depends(get_current_user)):
    if current_user is None: raise HTTPException(401,"Sign in required")
    from mcx_ai import history
    return await history(current_user.id,limit,offset)


@app.get("/api/mcx/research/summary")
async def mcx_research_endpoint(current_user: UserModel = Depends(get_current_user)):
    if current_user is None: raise HTTPException(401,"Sign in required")
    from mcx_market import get_mcx_paper_state
    return {ledger:await get_mcx_paper_state(current_user.id,ledger=ledger) for ledger in ('champion','challenger')}


@app.get("/api/mcx/paper/state")
async def get_mcx_paper_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    if current_user is None: raise HTTPException(401,"Sign in required")
    from mcx_market import get_mcx_paper_state
    state=await get_mcx_paper_state(current_user.id)
    from mcx_ai import daily_summaries
    state["daily_reports"]=daily_summaries(state["trades"])
    return state


@app.post("/api/mcx/paper/order")
async def place_mcx_paper_endpoint(
    payload: dict[str, Any],
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    if not settings.MCX_RESEARCH_ENABLED:
        raise HTTPException(404, "MCX research disabled")
    if current_user is None:
        raise HTTPException(401, "Sign in required")
    if pause_active(): raise HTTPException(409, 'MCX temporarily paused for NIFTY-only testing until 15:30 IST')
    from mcx_market import prior_manual_order
    from order_integrity import request_identity
    request_id = payload.get('request_id')
    if settings.CLOUD_PRODUCTION and not request_id:
        raise HTTPException(400, 'A unique MCX order request_id is required.')
    fingerprint = None
    if request_id is not None:
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 80:
            raise HTTPException(400, 'Invalid request_id')
        try:
            _, fingerprint = request_identity(current_user.id, request_id, {k:v for k,v in payload.items() if k != 'request_id'})
            previous = await prior_manual_order(current_user.id, request_id, fingerprint)
        except (ValueError, TypeError) as exc:
            raise HTTPException(409, str(exc))
        if previous is not None:
            return previous
    if not settings.MCX_SPECIFICATIONS_VERIFIED or not settings.MCX_CALENDAR_VERIFIED:
        raise HTTPException(409, "Verify MCX specifications and exchange calendar before paper execution.")
    from mcx_market import place_mcx_paper_order, calculate_mcx_charges
    from mcx_ai import near_close, session_active
    import json
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    await angel_service.ensure_contracts()
    sym = str(payload.get("symbol") or "").strip().upper()
    contract = next((c for c in scrip_master.mcx_contracts() if c.symbol == sym and c.option_type in ("CE", "PE")), None)
    if not contract:
        raise HTTPException(400, f"Valid MCX CRUDEOIL option contract not found for {sym}.")
    mapped=json.loads(settings.MCX_OPTION_FUTURE_MAP).get(contract.expiry)
    if not mapped or not any(c.symbol==mapped and c.option_type=='FUT' and c.expiry>=contract.expiry for c in scrip_master.mcx_contracts()):
        raise HTTPException(409,"Exact MCX option-to-futures mapping not verified.")
    if not session_active(now) or near_close(now): raise HTTPException(409,'MCX entry window closed.')
    quotes = await angel_service.get_token_quotes([("MCX", contract.token)])
    q = quotes.get(contract.token)
    if not q or not q.get("ltp"):
        raise HTTPException(503, f"Live MCX quote unavailable for {sym}; order not placed.")
    depth = q.get("depth") or {}
    ask = ((depth.get("sell") or [{}])[0]).get("price")
    bid = ((depth.get("buy") or [{}])[0]).get("price")
    if not ask or not bid or not 0<float(bid)<=float(ask) or not angel_service._quote_is_current(q,settings.BROKER_QUOTE_MAX_AGE_SECONDS):
        raise HTTPException(503,"Fresh MCX ask price required")
    try:
        entry = float(ask)
        lots = payload.get("lots",1)
        sl = float(payload.get("stop_loss",round(entry * 0.85, 1)))
        tgt = float(payload.get("target",round(entry * 1.25, 1)))
        from risk_budget import long_risk
        from adaptive_memory import parse_time
        from quant_engine import option_validation
        if type(lots) is not int or not 1<=lots<=20: raise ValueError('Invalid lots')
        qty=lots*contract.lot_size
        validation=option_validation({'bid':bid,'ask':ask,'ltp':q['ltp'],'exchange_timestamp':angel_service._parse_exchange_quote_time(q).isoformat()},entry,sl,tgt,qty,datetime.now(ZoneInfo('Asia/Kolkata')),lambda b,s:calculate_mcx_charges(b,s)['total_charges'],settings.QUANT_MIN_NET_RR,settings.QUANT_MAX_SPREAD_PCT,max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS)
        if not validation['eligible']: raise ValueError('; '.join(validation['reasons']))
        def guard(data):
            now=datetime.now(ZoneInfo('Asia/Kolkata'))
            if not session_active(now) or near_close(now): raise ValueError('MCX entry window closed')
            if not angel_service._quote_is_current(q,settings.BROKER_QUOTE_MAX_AGE_SECONDS): raise ValueError('MCX executable quote expired before wallet lock')
            if data.get('positions'): raise ValueError('MCX already has an open primary position')
            risk=long_risk(entry,sl,qty,lambda b,s:calculate_mcx_charges(b,s)['total_charges'])
            pnl=sum(float(t.get('net_pnl') or 0) for t in data.get('trades',[]) if (d:=parse_time(t.get('closed_at'))) and d.date()==now.date())
            cash=float(data['cash_balance']); start=cash-pnl
            from mcx_market import small_mcx_active
            if not small_mcx_active(data) and (risk>cash*settings.MCX_MAX_RISK_PCT/100 or max(0,-pnl)+risk>start*settings.MCX_MAX_DAILY_LOSS_PCT/100): raise ValueError('MCX risk budget exceeded')
            if small_mcx_active(data) and lots!=1: raise ValueError('MCX ₹5,000 paper wallet requires exactly one broker lot.')
        return await place_mcx_paper_order(current_user.id, contract, lots, entry, sl, tgt, datetime.now(ZoneInfo("Asia/Kolkata")),guard=guard,request_id=request_id,fingerprint=fingerprint,projected_risk=validation['metrics']['net_risk'])
    except (ValueError,TypeError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/mcx/paper/squareoff")
async def squareoff_mcx_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    if current_user is None:
        raise HTTPException(401, "Sign in required")
    from mcx_market import get_mcx_paper_state, settle_mcx_positions
    state = await get_mcx_paper_state(current_user.id)
    from mcx_exit_monitor import exact_contract, fresh_bid
    await angel_service.ensure_contracts()
    now=datetime.now(ZoneInfo('Asia/Kolkata'))
    contracts=scrip_master.mcx_contracts()
    positions=[p for p in state['positions'] if exact_contract(p,contracts,now)]
    tokens = [('MCX',str(p['token'])) for p in positions]
    if not tokens:
        if state['positions']: raise HTTPException(409,'Exact MCX contract unavailable; positions remain unresolved.')
        return {'settled':0}
    from mcx_ai import session_active
    if not session_active(datetime.now(ZoneInfo('Asia/Kolkata'))): raise HTTPException(409,'MCX session closed; positions remain open pending verified recovery.')
    angel_service.stream.watch(tokens,priority=True)
    quotes = await angel_service.get_token_quotes(tokens,priority=True)
    from adaptive_memory import number, parse_time
    bids = {}
    ids = set()
    for p in positions:
        bid=fresh_bid(p,quotes.get(str(p['token'])),angel_service,settings.BROKER_QUOTE_MAX_AGE_SECONDS)
        if bid is not None:
            bids[str(p['token'])]=bid;ids.add(p['id'])
    if not bids: raise HTTPException(503,"No fresh executable MCX bid; positions remain open")
    return await settle_mcx_positions(current_user.id,bids,force_squareoff=True,eligible_ids=ids)


@app.get("/api/shadow/summary")
async def get_shadow_summary_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    from shadow_engine import get_shadow_summary
    return await get_shadow_summary(current_user.id if current_user else None)


@app.post("/api/shadow/small-capital/{debate_id}/confirm")
async def confirm_small_capital_paper_endpoint(
    debate_id: str, current_user: UserModel = Depends(get_current_user),
):
    """Explicit user confirmation for an isolated simulated position only."""
    if current_user is None:
        raise HTTPException(401, "Sign in required")
    if not debate_id.startswith("deb-") or len(debate_id) > 64:
        raise HTTPException(400, "Invalid debate ID")
    from shadow_engine import execute_small_capital_paper
    try:
        return await execute_small_capital_paper(current_user.id, debate_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except asyncio.TimeoutError as exc:
        raise HTTPException(503, "Fresh option quote unavailable; no new simulated position confirmed.") from exc


@app.post("/api/shadow/settle")
async def settle_shadow_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    if current_user is None:
        raise HTTPException(401, "Sign in required")
    from shadow_engine import get_shadow_summary, monitor_shadow_user
    settled=await monitor_shadow_user(current_user.id)
    return {"settled":settled, **(await get_shadow_summary(current_user.id))}


@app.get("/api/risk/settings")
async def get_risk_settings_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    from shadow_engine import get_risk_settings
    return await get_risk_settings(current_user.id if current_user else None)


@app.put("/api/risk/settings")
async def update_risk_settings_endpoint(
    patch: dict[str, Any],
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    if current_user is None:
        raise HTTPException(401, "Sign in required")
    from shadow_engine import update_risk_settings
    return await update_risk_settings(current_user.id, patch)


@app.get("/api/candles", dependencies=[Depends(require_market_access)])
async def get_candles(
    symbol: str = Query(default="NIFTY"),
    interval: str = Query(default="5m"),
    range_period: str = Query(default="5d"),
    strike: Optional[float] = Query(default=None),
    option_type: Optional[str] = Query(default=None),
    expiry: Optional[str] = Query(default=None),
):
    """Return historical candlestick data for spot index or specific option strike contract."""
    norm = active_index_or_400(symbol)
    replaying_symbol = replay_engine.is_replaying and replay_engine.symbol == norm
    if strike and option_type and not replaying_symbol and angel_service.is_configured():
        await angel_service.ensure_contracts()
        expiries = scrip_master.expiries(norm)
        selected_expiry = expiry or (expiries[0] if expiries else None)
        contract = scrip_master.contract(norm, selected_expiry, int(strike), option_type.upper()) if selected_expiry else None
        if not contract:
            return []
        return await angel_service.get_candles(
            symbol=symbol, interval=interval, range_period=range_period, contract=contract
        )

    if replaying_symbol:
        # Return replayed candles up to current candle index
        candles = replay_engine.candles[: replay_engine.candle_index + 1]
    else:
        candles = await angel_service.get_candles(symbol=symbol, interval=interval, range_period=range_period)

    # Offline fallback: translate spot candles to option candles via Black-Scholes
    if strike and option_type:
        from greeks import BlackScholesEngine
        opt_type = option_type.upper()
        opt_candles = []
        for c in candles:
            o = BlackScholesEngine.calculate_price(c["open"], strike, 3.0 / 365.0, iv=0.15, option_type=opt_type)
            cl = BlackScholesEngine.calculate_price(c["close"], strike, 3.0 / 365.0, iv=0.15, option_type=opt_type)
            p_high = BlackScholesEngine.calculate_price(c["high"], strike, 3.0 / 365.0, iv=0.15, option_type=opt_type)
            p_low = BlackScholesEngine.calculate_price(c["low"], strike, 3.0 / 365.0, iv=0.15, option_type=opt_type)
            opt_candles.append({
                "time": c["time"],
                "open": o,
                "high": max(o, cl, p_high, p_low),
                "low": min(o, cl, p_high, p_low),
                "close": cl,
                "volume": max(1000, int(c.get("volume", 50000) * 0.35)),
            })
        return opt_candles

    return candles


@app.get("/api/expiries", dependencies=[Depends(require_market_access)])
async def get_expiries(symbol: str = Query(default="NIFTY")):
    """Return list of upcoming weekly and monthly expiry dates."""
    symbol = active_index_or_400(symbol)
    await angel_service.ensure_contracts()
    return angel_service.get_expiries(symbol=symbol)


@app.get("/api/option-chain", dependencies=[Depends(require_market_access)])
async def get_option_chain(
    symbol: str = Query(default="NIFTY"),
    strikes: int = Query(default=10, ge=3, le=25),
    expiry: Optional[str] = Query(default=None),
):
    """Return TradeLab Option Chain with strikes, CE & PE quotes, Greeks, PCR, and Max Pain."""
    symbol = active_index_or_400(symbol)
    override_spot = None
    if replay_engine.is_replaying and replay_engine.symbol == normalize_index_symbol(symbol):
        current_tick = replay_engine.get_current_tick()
        if current_tick:
            override_spot = current_tick["close"]

    try:
        chain = await angel_service.get_option_chain(
            symbol=symbol, strikes_count=strikes, expiry=expiry, override_spot=override_spot,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return chain


class PositionExitRequest(BaseModel):
    position_id: Optional[str] = None
    exit_price: Optional[float] = None


# ── Paper Trading Execution Endpoints ────────────────────────────────────────
@app.get("/api/trading/state")
async def get_trading_state(
    include_history: bool = Query(default=True, description="Include full closed/all trade history arrays"),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Return virtual wallet, active positions, pending orders, and P&L."""
    user_id = current_user.id if current_user else None
    return await paper_engine.get_state(user_id=user_id, include_history=include_history)


@app.post("/api/trading/order")
async def place_paper_order(order: OrderCreateRequest, current_user: Optional[UserModel] = Depends(get_current_user)):
    """Place a paper trade order (Market, Limit, SL)."""
    user_id = current_user.id if current_user else None
    order_data = order.model_dump()
    order_data["user_id"] = user_id
    if settings.CLOUD_PRODUCTION and not order.request_id:
        raise HTTPException(400,"A unique order request_id is required.")
    if order.request_id:
        from order_integrity import request_identity, prior_response
        try:
            key,fingerprint=request_identity(user_id,order.request_id,order.model_dump(exclude={'request_id'}))
        except (ValueError,TypeError):
            raise HTTPException(400,'Invalid order input')
        async with async_session_factory() as session:
            previous=await prior_response(session,key,fingerprint)
        if previous:
            if previous.get('status')=='REJECTED': raise HTTPException(409,previous['reject_reason'])
            return previous
        order_data['_idempotency_key']=key
        order_data['_fingerprint']=fingerprint
    try:
        order_data["underlying"] = require_active_index(order_data.get("underlying", "NIFTY"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if str(order_data.get("symbol", "")).upper().startswith(("CRUDEOIL", "MCX")):
        raise HTTPException(status_code=400, detail="MCX execution is not enabled.")

    # If in replay mode and current_ltp not supplied, calculate from replay tick
    replaying_for_me = replay_engine.is_replaying and user_id is not None and replay_engine.owner_id == user_id
    if replay_engine.is_replaying and not replaying_for_me:
        raise HTTPException(status_code=409, detail="Historical replay is active; new live orders are temporarily blocked.")
    if replaying_for_me:
        raise HTTPException(status_code=409, detail="Replay playback only: replay trading is paused pending isolated wallet support.")

    if not replaying_for_me:
        quote = await angel_service.get_option_quote(
            order_data.get("underlying", "NIFTY"),
            order_data.get("strike", 0),
            order_data.get("option_type", "CE"),
            expiry=order_data.get("expiry"),
        )
        if quote:
            # Use the exchange trading symbol and the live Angel One price (not the client's guess)
            order_data["symbol"] = quote["symbol"]
            order_data["lot_size"] = quote["lot_size"]
            lots_req = max(1, int(order_data.get("lots") or 1))
            qty_req = lots_req * int(quote["lot_size"])
            from order_integrity import simulate_executable_fill, compact_execution_evidence
            sim = simulate_executable_fill(
                quote,
                order_data["side"],
                qty_req,
                max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS,
                allow_partial=False,
            )
            if sim["status"] != "FILLED":
                raise HTTPException(
                    503,
                    f"Executable option quote unavailable ({sim['status']}: {sim.get('reject_reason')}).",
                )
            executable = sim["executable_price"]
            order_data["current_ltp"] = executable
            if order_data["order_type"].upper() == "MARKET":
                order_data["price"] = executable
            order_data["_execution_evidence"] = compact_execution_evidence(
                symbol=quote["symbol"],
                underlying=order_data.get("underlying", "NIFTY"),
                expiry=quote.get("expiry"),
                strike=order_data.get("strike"),
                option_type=order_data.get("option_type"),
                side=str(order_data["side"]).upper(),
                quantity=qty_req,
                lots=lots_req,
                lot_size=int(quote["lot_size"]),
                exchange_quote_timestamp=quote.get("exchange_timestamp"),
                receipt_timestamp=quote.get("receipt_timestamp"),
                quote_transport=quote.get("quote_transport"),
                bid=quote.get("bid"),
                ask=quote.get("ask"),
                ltp=quote.get("ltp"),
                depth=quote.get("depth_top"),
                decision_price=sim["base_side_price"],
                fill_price=executable,
                base_side_price=sim["base_side_price"],
                slippage_per_unit=sim["slippage_per_unit"],
                charges_counted_once=True,
            )
        elif angel_service.is_configured() or not settings.ALLOW_SIMULATED_TRADING:
            raise HTTPException(
                status_code=503,
                detail="Live option price unavailable for this contract right now. Please retry in a moment.",
            )

    fill_ref = float(order_data.get("current_ltp") or order_data.get("price") or 0)
    if fill_ref > 0 and str(order_data.get("side", "BUY")).upper() == "BUY":
        if order.stop_loss_pct and not order_data.get("stop_loss"):
            order_data["stop_loss"] = round(fill_ref * (1 - order.stop_loss_pct / 100.0), 2)
        if order.target_pct and not order_data.get("target"):
            order_data["target"] = round(fill_ref * (1 + order.target_pct / 100.0), 2)

    result = await paper_engine.place_order(
        order_data, user_id=user_id, enforce_hours=not replaying_for_me
    )
    if result.get("status") == "REJECTED":
        raise HTTPException(status_code=400, detail=result.get("reject_reason", "Order rejected."))
    return result


@app.delete("/api/trading/order/{order_id}")
@app.post("/api/trading/order/{order_id}/cancel")
async def cancel_paper_order(order_id: str, current_user: Optional[UserModel] = Depends(get_current_user)):
    """Cancel a pending paper order."""
    user_id = current_user.id if current_user else None
    result = await paper_engine.cancel_order(order_id, user_id=user_id)
    if result.get("status") == "ERROR":
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@app.post("/api/trading/position/{pos_id}/exit")
async def exit_paper_position(
    pos_id: str,
    exit_price: Optional[float] = Query(default=None),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Exit / square off an active paper position at market price or specified limit."""
    user_id = current_user.id if current_user else None
    if replay_engine.is_replaying:
        raise HTTPException(
            status_code=409,
            detail="Replay playback is active; replay synthetic exits are disabled until an isolated ledger is implemented.",
        )

    if exit_price is not None:
        raise HTTPException(400, "Client-supplied exit prices are not accepted.")
    position = paper_engine.active_positions.get(pos_id)
    if not position or position.get("user_id") != user_id:
        raise HTTPException(404, "Position not found.")
    if not _is_market_open():
        raise HTTPException(409, "Market closed; position requires verified recovery.")
    await angel_service.ensure_contracts()
    from order_integrity import simulate_executable_fill, compact_execution_evidence
    quotes = await angel_service.executable_quotes([position])
    q = quotes.get(pos_id)
    if not q:
        raise HTTPException(503, "Fresh executable quote unavailable; position remains open.")
    exit_side = "SELL" if position.get("side", "BUY") == "BUY" else "BUY"
    sim = simulate_executable_fill(q, exit_side, position["quantity"], max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS, allow_partial=False)
    if sim["status"] != "FILLED":
        raise HTTPException(503, f"Executable exit quote unavailable ({sim['status']}: {sim.get('reject_reason')}); position remains open.")
    ev = compact_execution_evidence(
        symbol=q.get("symbol") or position["symbol"],
        underlying=position["underlying"],
        expiry=q.get("expiry"),
        strike=position.get("strike"),
        option_type=position.get("option_type"),
        side=exit_side,
        quantity=position["quantity"],
        lots=position.get("lots"),
        lot_size=position.get("lot_size"),
        exchange_quote_timestamp=q.get("exchange_timestamp"),
        receipt_timestamp=q.get("receipt_timestamp"),
        quote_transport=q.get("quote_transport"),
        bid=q.get("bid"),
        ask=q.get("ask"),
        ltp=q.get("ltp"),
        depth=q.get("depth_top"),
        decision_price=sim["base_side_price"],
        fill_price=sim["executable_price"],
        base_side_price=sim["base_side_price"],
        slippage_per_unit=sim["slippage_per_unit"],
        charges_counted_once=True,
    )
    result = await paper_engine.exit_position(pos_id, exit_price=sim["executable_price"], user_id=user_id, exit_evidence=ev)
    if result.get("status") == "ERROR":
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@app.post("/api/trading/exit")
async def exit_paper_position_legacy(
    req: PositionExitRequest,
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Legacy exit position endpoint by JSON body."""
    if not req.position_id:
        raise HTTPException(status_code=400, detail="position_id is required.")
    return await exit_paper_position(req.position_id, exit_price=req.exit_price, current_user=current_user)


@app.post("/api/trading/exit-all")
@app.post("/api/trading/positions/exit-all")
async def exit_all_paper_positions(current_user: Optional[UserModel] = Depends(get_current_user)):
    """Exit / square off all active paper positions at current market price."""
    user_id = current_user.id if current_user else None
    if replay_engine.is_replaying or not _is_market_open():
        raise HTTPException(409, "Live exits unavailable in replay or outside market hours.")
    await angel_service.ensure_contracts()
    from order_integrity import simulate_executable_fill, compact_execution_evidence
    positions = [p for p in paper_engine.active_positions.values() if p.get('user_id') == user_id]
    quotes = await angel_service.executable_quotes(positions)
    results = []
    for p in positions:
        pid = p['id']
        q = quotes.get(pid)
        if q:
            exit_side = "SELL" if p.get("side", "BUY") == "BUY" else "BUY"
            sim = simulate_executable_fill(q, exit_side, p["quantity"], max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS, allow_partial=False)
            if sim["status"] != "FILLED":
                results.append({'status':'ERROR','position_id':pid,'message':f"Executable exit quote unavailable ({sim['status']}: {sim.get('reject_reason')}); remains open."})
                continue
            ev = compact_execution_evidence(
                symbol=q.get("symbol") or p["symbol"],
                underlying=p["underlying"],
                expiry=q.get("expiry"),
                strike=p.get("strike"),
                option_type=p.get("option_type"),
                side=exit_side,
                quantity=p["quantity"],
                lots=p.get("lots"),
                lot_size=p.get("lot_size"),
                exchange_quote_timestamp=q.get("exchange_timestamp"),
                receipt_timestamp=q.get("receipt_timestamp"),
                quote_transport=q.get("quote_transport"),
                bid=q.get("bid"),
                ask=q.get("ask"),
                ltp=q.get("ltp"),
                depth=q.get("depth_top"),
                decision_price=sim["base_side_price"],
                fill_price=sim["executable_price"],
                base_side_price=sim["base_side_price"],
                slippage_per_unit=sim["slippage_per_unit"],
                charges_counted_once=True,
            )
            results.append(await paper_engine.exit_position(pid, exit_price=sim["executable_price"], user_id=user_id, exit_evidence=ev))
        else:
            results.append({'status':'ERROR','position_id':pid,'message':'Fresh executable quote unavailable; remains open.'})
    closed=sum(r.get('status')=='SUCCESS' for r in results)
    if closed != len(results):
        raise HTTPException(503, f"Closed {closed}/{len(results)} positions; remaining positions need fresh quotes.")
    return {"status": "SUCCESS", "message": f"Closed {closed} positions.", "results": results}


@app.post("/api/trading/position/{pos_id}/sl")
@app.post("/api/trading/position/{pos_id}/stoploss")
@app.put("/api/trading/position/{pos_id}")
async def update_position_stop_loss(
    pos_id: str,
    req: UpdateSLRequest,
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Update stop loss and target for an active position."""
    user_id = current_user.id if current_user else None
    result = await paper_engine.update_sl(pos_id, stop_loss=req.stop_loss, target=req.target, user_id=user_id)
    if result.get("status") == "ERROR":
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@app.post("/api/trading/reset")
async def reset_paper_wallet(current_user: Optional[UserModel] = Depends(get_current_user)):
    raise HTTPException(403, "Wallet resets disabled to preserve trading records and balances.")


@app.get("/api/trading/history")
async def get_trading_history(
    limit: Optional[int] = Query(default=None, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    underlying: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Return closed trade history journal with optional server-side filters and pagination."""
    user_id = current_user.id if current_user else None
    return await paper_engine.get_history(
        user_id=user_id,
        limit=limit,
        offset=offset,
        from_date=from_date,
        to_date=to_date,
        status_filter=status,
        underlying=underlying,
        search=search,
    )


@app.get("/api/trading/all-trades")
async def get_all_trading_positions(current_user: Optional[UserModel] = Depends(get_current_user)):
    """Return all executed trades (active positions and closed history) for the user."""
    user_id = current_user.id if current_user else None
    return await paper_engine.get_all_trades(user_id=user_id)


@app.get("/api/trading/export")
async def export_trading_history_csv(current_user: Optional[UserModel] = Depends(get_current_user)):
    """Export closed trades as a downloadable CSV report."""
    import csv
    import io
    from fastapi.responses import Response

    user_id = current_user.id if current_user else None
    trades = await paper_engine.get_history(user_id=user_id)
    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Position ID",
        "Symbol",
        "Underlying",
        "Strike",
        "Type",
        "Side",
        "Lots",
        "Quantity",
        "Entry Price",
        "Exit Price",
        "Gross P&L (INR)",
        "Charges & Taxes (INR)",
        "Net Realized P&L (INR)",
        "Return (%)",
        "Entry Time (IST)",
        "Exit Time (IST)",
        "Exit Reason",
    ])

    for t in trades:
        writer.writerow([
            t.get("pos_id", t.get("id", "")),
            t.get("symbol", ""),
            t.get("underlying", ""),
            t.get("strike", ""),
            t.get("option_type", ""),
            t.get("side", ""),
            t.get("lots", ""),
            t.get("quantity", ""),
            t.get("entry_price", ""),
            t.get("exit_price", ""),
            t.get("gross_pnl", t.get("realized_pnl", 0.0)),
            t.get("total_charges", t.get("charges", {}).get("total_charges", 0.0)),
            t.get("realized_pnl", ""),
            t.get("pnl_pct", ""),
            t.get("entry_time", t.get("created_at", "")),
            t.get("exit_time", t.get("closed_at", "")),
            t.get("exit_reason", ""),
        ])

    csv_data = output.getvalue()
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="tradelab_trade_journal.csv"'},
    )


# Retired replay endpoints: cached older frontend clients receive a clear
# permanent response, without invoking authentication, playback or the broker.
@app.get("/api/replay/{action}", include_in_schema=False)
@app.post("/api/replay/{action}", include_in_schema=False)
async def retired_historical_replay(action: str):
    raise HTTPException(status_code=410, detail="Historical Replay has been removed.")


# ── Analytics Endpoints ──────────────────────────────────────────────────────
@app.get("/api/analytics/pcr-oi", dependencies=[Depends(require_market_access)])
async def get_pcr_oi_analytics(
    symbol: str = Query(default="NIFTY"),
    expiry: Optional[str] = Query(default=None),
):
    """Return Strike-wise Open Interest distribution and PCR metrics for charts."""
    symbol = active_index_or_400(symbol)
    chain_data = await angel_service.get_option_chain(symbol=symbol, strikes_count=12, expiry=expiry)
    rows = chain_data.get("chain", [])

    strikes = []
    ce_oi_list = []
    pe_oi_list = []
    ce_vol_list = []
    pe_vol_list = []

    for r in rows:
        strikes.append(r["strike"])
        ce_oi_list.append(r.get("ce", {}).get("oi", 0))
        pe_oi_list.append(r.get("pe", {}).get("oi", 0))
        ce_vol_list.append(r.get("ce", {}).get("volume", 0))
        pe_vol_list.append(r.get("pe", {}).get("volume", 0))

    return {
        "symbol": chain_data.get("symbol"),
        "data_source": chain_data.get("data_source"),
        "spot_price": chain_data.get("spot_price"),
        "atm_strike": chain_data.get("atm_strike"),
        "pcr": chain_data.get("pcr"),
        "pcr_volume": chain_data.get("pcr_volume"),
        "sentiment": chain_data.get("sentiment"),
        "max_pain": chain_data.get("max_pain"),
        "call_oi_wall": chain_data.get("call_oi_wall"),
        "put_oi_wall": chain_data.get("put_oi_wall"),
        "total_ce_oi": chain_data.get("total_ce_oi"),
        "total_pe_oi": chain_data.get("total_pe_oi"),
        "strikes": strikes,
        "ce_oi": ce_oi_list,
        "pe_oi": pe_oi_list,
        "ce_volume": ce_vol_list,
        "pe_volume": pe_vol_list,
    }


@app.get("/api/analytics/pnl-calendar")
@app.get("/api/trading/pnl-calendar")
async def get_pnl_calendar(current_user: Optional[UserModel] = Depends(get_current_user)):
    """Return daily P&L heatmap data for trading journal calendar."""
    user_id = current_user.id if current_user else None
    return await paper_engine.get_pnl_calendar(user_id=user_id)


# ── Daily Trading Report Endpoints ──────────────────────────────────────────
@app.get("/api/reports/daily")
async def get_daily_trading_report(
    date: Optional[str] = Query(default=None),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Fetch or generate the comprehensive Daily Trading Report with AI analysis."""
    user_id = current_user.id if current_user else None
    target_date = date or datetime.now(tz=ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    return await report_agent.get_or_generate_report(date_str=target_date, user_id=user_id)


@app.get("/api/reports/daily/observations")
async def get_daily_trade_observations(
    date: Optional[str] = Query(default=None),
    market: str = Query(default="ALL"),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Read-only evidence review; never fetches broker data or generates AI analysis."""
    if current_user is None:
        raise HTTPException(401, "Sign in required")
    from trade_observation import daily_observations
    target_date = date or datetime.now(tz=ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    try:
        return await daily_observations(current_user.id,target_date,market.upper())
    except ValueError as exc:
        raise HTTPException(400,"Invalid observation date or market") from exc


@app.post("/api/reports/daily/generate")
async def generate_daily_trading_report(
    req: Optional[ReportGenerateRequest] = None,
    date: Optional[str] = Query(default=None),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Force re-generate the Daily Trading Report with refreshed AI analysis."""
    user_id = current_user.id if current_user else None
    target_date = (req.date if req and req.date else None) or date or datetime.now(tz=ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    return await report_agent.generate_daily_report(date_str=target_date, user_id=user_id)


@app.get("/api/reports/dates")
async def get_available_report_dates(
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Return list of dates with executed trades or generated reports."""
    user_id = current_user.id if current_user else None
    async with async_session_factory() as session:
        # Dates from daily_reports
        stmt_reports = select(DailyReportModel.date).distinct()
        if user_id is not None:
            stmt_reports = stmt_reports.where(DailyReportModel.user_id == user_id)
        report_dates = (await session.execute(stmt_reports)).scalars().all()

        # Dates from trades
        stmt_trades = select(PaperTradeModel.created_at, PaperTradeModel.closed_at)
        if user_id is not None:
            stmt_trades = stmt_trades.where(PaperTradeModel.user_id == user_id)
        trade_dates_raw = (await session.execute(stmt_trades)).all()

    dates_set = set(d for d in report_dates if d)
    for c_at, cl_at in trade_dates_raw:
        if c_at and len(c_at) >= 10:
            dates_set.add(c_at[:10])
        if cl_at and len(cl_at) >= 10:
            dates_set.add(cl_at[:10])

    today_str = datetime.now(tz=ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    dates_set.add(today_str)
    return sorted(list(dates_set), reverse=True)


@app.get("/api/reports/daily/export")
async def export_daily_trading_report(
    date: Optional[str] = Query(default=None),
    format: str = Query(default="markdown"),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Download daily trading report as Markdown or JSON file."""
    from fastapi.responses import Response

    user_id = current_user.id if current_user else None
    target_date = date or datetime.now(tz=ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    rep = await report_agent.get_or_generate_report(date_str=target_date, user_id=user_id)

    if format == "json":
        import json as py_json
        return Response(
            content=py_json.dumps(rep, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="daily_trading_report_{target_date}.json"'},
        )

    md_content = rep.get("markdown_report") or rep.get("report_markdown") or ""
    return Response(
        content=md_content,
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="daily_trading_report_{target_date}.md"'},
    )


@app.post("/api/analytics/payoff")
async def calculate_payoff_endpoint(req: PayoffRequest):
    """Calculate multi-leg options strategy payoff curve at expiry."""
    from greeks import calculate_strategy_payoff

    spot = req.spot
    if spot is None or spot <= 0:
        spot = await angel_service.get_spot_price(req.symbol)
        if not spot or spot <= 0:
            spot = 25400.0 if req.symbol == "NIFTY" else 52000.0
    legs_dicts = [leg.model_dump() for leg in req.legs]
    return calculate_strategy_payoff(spot=float(spot), legs=legs_dicts)


# ── AI Debate Studio Endpoints ───────────────────────────────────────────────
@app.post("/api/debate/run")
async def run_debate_endpoint(
    req: Optional[DebateRunRequest] = None,
    symbol: Optional[str] = Query(default=None),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Trigger live multi-agent AI debate (Bull vs Bear vs Judge) for NIFTY or BANKNIFTY."""
    target_symbol = active_index_or_400(symbol or (req.symbol if req else "NIFTY"))
    try:
        uid = current_user.id if current_user else None
        job = await debate_engine.start_debate_job(target_symbol, user_id=uid)
        session = await debate_engine.wait_debate_job(job["job_id"], user_id=uid)
        return session
    except ValueError as exc:
        logger.warning("Debate skipped/unavailable for %s: %s", target_symbol, exc)
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        logger.error("Debate execution failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"AI Debate failed: {str(exc)}")


@app.post("/api/debate/start")
async def start_debate_job_endpoint(
    req: Optional[DebateRunRequest] = None,
    symbol: Optional[str] = Query(default=None),
    current_user: UserModel = Depends(get_current_user),
):
    """Start an asynchronous NIFTY AI debate job and return immediately with job_id."""
    target_symbol = active_index_or_400(symbol or (req.symbol if req else "NIFTY"))
    req_id = req.request_id if req else None
    return await debate_engine.start_debate_job(target_symbol, user_id=current_user.id, request_id=req_id)


@app.get("/api/debate/active")
async def get_active_debate_job_endpoint(
    symbol: str = Query(default="NIFTY"),
    request_id: Optional[str] = Query(default=None),
    current_user: UserModel = Depends(get_current_user),
):
    """Recover an active or idempotently-matched debate job if the submission response was lost."""
    target_symbol = active_index_or_400(symbol)
    job = debate_engine.get_active_or_recent_job(target_symbol, user_id=current_user.id, request_id=request_id)
    if not job:
        raise HTTPException(status_code=404, detail="No active debate job found.")
    return job


@app.get("/api/debate/job/{job_id}")
async def get_debate_job_endpoint(
    job_id: str,
    current_user: UserModel = Depends(get_current_user),
):
    """Poll status, stage progress, and completed session for an asynchronous debate job."""
    job = await debate_engine.get_debate_job_with_recovery(job_id, user_id=current_user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Debate job not found.")
    return job


@app.get("/api/debate/latest")
async def get_latest_debate_endpoint(
    symbol: Optional[str] = Query(default=None),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """The signed-in user's latest debate (never triggers a new debate)."""
    return await debate_engine.get_latest_saved_debate(symbol=symbol, user_id=current_user.id if current_user else None)


@app.get("/api/debate/history")
async def get_debate_history_endpoint(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Historical AI debates; executed ones include their trade outcome (SL / target / P&L)."""
    return await debate_engine.get_history_with_outcomes(
        limit=limit, offset=offset, user_id=current_user.id if current_user else None
    )


@app.post("/api/debate/{debate_id}/execute")
async def execute_debate_verdict_endpoint(
    debate_id: str,
    req: Optional[DebateExecuteRequest] = None,
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Execute the Judge's recommended trade directly into the Paper Trading portfolio."""
    try:
        lots = req.lots if req else 1
        override = req.model_dump(exclude_none=True) if req else None
        if override is not None and set(override) <= {"lots"}:
            override = None
        result = await debate_engine.execute_verdict(
            debate_id=debate_id,
            lots=lots,
            override_payload=override,
            user_id=current_user.id if current_user else None,
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Failed to execute debate trade: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Trade execution failed: {str(exc)}")


# ── Auto-Debate Scheduler Endpoints ──────────────────────────────────────────
@app.post("/api/scheduler/start")
async def start_scheduler_endpoint(
    req: SchedulerStartRequest,
    current_user: Optional[UserModel] = Depends(get_current_user),
):
    """Start automated periodic background debating (trades go to the caller's paper account)."""
    uid = current_user.id if current_user else None
    try:
        status = await get_scheduler().start(
            interval_minutes=req.interval_minutes,
            symbol=active_index_or_400(req.symbol),
            auto_execute=req.auto_execute,
            market_hours_only=req.market_hours_only,
            lots=req.lots,
            user_id=uid,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"status": "started", "scheduler": get_scheduler().get_status(uid) if status else status}


@app.post("/api/scheduler/stop")
async def stop_scheduler_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    """Stop automated periodic background debating (only the account that started it)."""
    uid = current_user.id if current_user else None
    try:
        await get_scheduler().stop(user_id=uid)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"status": "stopped", "scheduler": get_scheduler().get_status(uid)}


@app.get("/api/scheduler/status")
async def get_scheduler_status_endpoint(current_user: Optional[UserModel] = Depends(get_current_user)):
    """Scheduler status as seen by the caller (another account's schedule is reported as off)."""
    return get_scheduler().get_status(current_user.id if current_user else None)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=settings.HOST, port=settings.PORT, reload=settings.DEBUG)
