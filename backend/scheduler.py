"""
Auto-Debate Background Scheduler for TradeLab.

Runs the Bull-vs-Bear-vs-Judge debate on a wall-clock aligned schedule (e.g. every 5 minutes
at hh:mm:08 so the just-closed 5m candle is included), and - when auto-execute is on - places
the Judge's BUY CE / BUY PE verdict as a paper trade at the LIVE option price. The paper engine
then manages stop-loss / target exits.

Design notes
- First debate runs immediately on start (if the market is open), then on the clock grid.
- `next_run` is always the real next due time, so the UI countdown is accurate.
- Config is persisted in the DB and resumed after a server restart / redeploy.
- At most one auto-trade is open per symbol (no stacking every 5 minutes) and no new entries
  after 15:00 IST (positions are squared off at 15:15).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from config import require_active_index, get_session_bounds, normalize_index_symbol, settings, is_trading_day
from database import AppKVModel, async_session_factory
from debate_engine import debate_engine
from debate_runtime import NIFTY_DEBATE_TIMEOUT_SECONDS as DEBATE_TIMEOUT_SECONDS
from paper_engine import paper_engine

logger = logging.getLogger("debate_scheduler")
IST = ZoneInfo("Asia/Kolkata")

_INSTANCE_ID = uuid.uuid4().hex[:12]
_PROCESS_START_TS = time.time()
SLOT_CLAIMED = "CLAIMED"
SLOT_ALREADY_CLAIMED = "ALREADY_CLAIMED"
SLOT_DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
SLOT_CLAIM_TIMEOUT = "CLAIM_TIMEOUT"

SLOT_DELAY_SECONDS = 8          # run shortly after the candle closes
# Snapshot substeps alone have up to 34s of bounded network/cache work.
# The existing freshness, verdict age and entry cutoff are independent.
EXEC_TIMEOUT_SECONDS = 60.0
EXEC_RECOVERY_TIMEOUT_SECONDS = 15.0
MIN_CONFIDENCE_PCT = 70
NO_NEW_ENTRY_AFTER = (15, 0)
_KV_KEY = "scheduler"


def is_market_open(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(IST)
    bounds = get_session_bounds(now)
    if not bounds:
        return False
    start_t, end_t = bounds
    return start_t <= now.time() < end_t


def _next_open_after(now: datetime) -> datetime:
    """Next session open strictly after `now`."""
    d = now.replace(second=0, microsecond=0)
    for offset in range(0, 30):
        day = (d + timedelta(days=offset)).date()
        bounds = get_session_bounds(day)
        if not bounds:
            continue
        open_dt = datetime.combine(day, bounds[0], tzinfo=IST)
        if open_dt > now:
            return open_dt
    d = now.replace(hour=9, minute=15, second=0, microsecond=0) + timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


class DebateScheduler:
    """Async background debate scheduler with optional auto-execution."""

    def __init__(self, user_id: Optional[int] = None) -> None:
        self.is_running: bool = False
        self.interval_minutes: int = 5
        self.symbol: str = "NIFTY"
        self.auto_execute: bool = False
        self.market_hours_only: bool = True
        self.lots: int = 1
        self.user_id: Optional[int] = user_id

        self.last_run: Optional[str] = None
        self.next_run: Optional[str] = None
        self.run_count: int = 0
        self.last_session_id: Optional[str] = None
        self.last_error: Optional[str] = None
        self.status_text: str = "Standby"
        self._is_debating: bool = False
        self.last_job_id: Optional[str] = None

        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    # ── Status ───────────────────────────────────────────────────────────
    def get_status(self, viewer_id: Optional[int] = None) -> dict:
        now = datetime.now(IST)
        mine = (not self.is_running) or self.user_id == viewer_id
        job = debate_engine.get_debate_job(self.last_job_id, user_id=self.user_id) if self.user_id == viewer_id and self.last_job_id else None
        return {
            "is_running": self.is_running and mine,
            "owned_by_other": self.is_running and not mine,
            "interval_minutes": self.interval_minutes,
            "symbol": self.symbol,
            "auto_execute": self.auto_execute,
            "market_hours_only": self.market_hours_only,
            "lots": self.lots,
            "owner_user_id": self.user_id,
            "last_run": self.last_run,
            "next_run": self.next_run,
            "run_count": self.run_count,
            "last_session_id": self.last_session_id,
            "last_error": self.last_error,
            "status_text": self.status_text,
            "is_debating": self._is_debating,
            "market_open": is_market_open(now),
            "server_time": now.isoformat(),
            "debate_job": {k: job.get(k) for k in ("job_id", "status", "stage", "elapsed_sec", "timings", "failed_stage")} if job else None,
        }

    # ── Persistence ──────────────────────────────────────────────────────
    async def _save_state(self) -> None:
        payload = json.dumps({
            "is_running": self.is_running,
            "interval_minutes": self.interval_minutes,
            "symbol": self.symbol,
            "auto_execute": self.auto_execute,
            "market_hours_only": self.market_hours_only,
            "lots": self.lots,
            "user_id": self.user_id,
        })
        try:
            async with async_session_factory() as session:
                row = await session.get(AppKVModel, f"scheduler:{self.user_id}")
                if row is None:
                    session.add(AppKVModel(key=f"scheduler:{self.user_id}", value=payload))
                else:
                    row.value = payload
                await session.commit()
        except Exception as exc:
            logger.warning("Could not persist scheduler state: %s", exc)

    async def restore(self) -> None:
        """Resume the scheduler after a restart if it was running."""
        try:
            async with async_session_factory() as session:
                row = await session.get(AppKVModel, f"scheduler:{self.user_id}")
            if not row:
                return
            cfg = json.loads(row.value)
            if cfg.get("is_running"):
                await self.start(
                    interval_minutes=cfg.get("interval_minutes", 5),
                    symbol=cfg.get("symbol", "NIFTY"),
                    auto_execute=cfg.get("auto_execute", False),
                    market_hours_only=cfg.get("market_hours_only", True),
                    lots=cfg.get("lots", 1),
                    user_id=cfg.get("user_id"),
                    immediate=False,
                )
                logger.info("Auto-debate scheduler resumed after restart.")
        except Exception as exc:
            logger.warning("Could not restore scheduler: %s", exc)

    # ── Control ──────────────────────────────────────────────────────────
    async def start(
        self,
        interval_minutes: int = 5,
        symbol: str = "NIFTY",
        auto_execute: bool = False,
        market_hours_only: bool = True,
        lots: int = 1,
        user_id: Optional[int] = None,
        immediate: bool = True,
    ) -> dict:
        """Start or restart the auto-debate background loop."""
        symbol = require_active_index(symbol)
        async with self._lock:
            if self.is_running and self.user_id != user_id:
                raise PermissionError("Auto-debate is already running for another account.")
            await self._cancel_task()

            self.interval_minutes = int(interval_minutes) if interval_minutes in (3, 5, 10, 15) else 5
            self.symbol = normalize_index_symbol(symbol)
            self.auto_execute = bool(auto_execute)
            self.market_hours_only = bool(market_hours_only)
            self.lots = max(1, int(lots or 1))
            self.user_id = user_id
            self.is_running = True
            self.last_error = None

            now = datetime.now(IST)
            self._transient_retries = 0
            if immediate and self._market_ok(now):
                await self._release_slot(now)
                self.next_run = now.isoformat()
                self.status_text = "Starting - first debate now"
            else:
                self.next_run = self._next_run_after(now).isoformat()
                self.status_text = "Waiting for next slot" if self._market_ok(now) else "Market closed - waiting for open"

            self._task = asyncio.create_task(self._run_loop())
            logger.info(
                "DebateScheduler started: every %dm, %s, auto_execute=%s, user=%s, next_run=%s",
                self.interval_minutes, self.symbol, self.auto_execute, self.user_id, self.next_run,
            )
            await self._save_state()
        return self.get_status(self.user_id)

    async def stop(self, user_id: Optional[int] = None) -> dict:
        """Stop the background debate scheduler loop (owner only)."""
        async with self._lock:
            if self.is_running and self.user_id != user_id:
                raise PermissionError("Auto-debate was started by another account.")
            self.is_running = False
            self.next_run = None
            self.status_text = "Standby"
            await self._cancel_task()
            logger.info("DebateScheduler stopped cleanly.")
            await self._save_state()
        return self.get_status(self.user_id)

    async def shutdown(self) -> None:
        """Stop the loop on process shutdown WITHOUT clearing the persisted 'running' flag."""
        async with self._lock:
            await self._cancel_task()

    async def _cancel_task(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._is_debating = False
        self.last_job_id = None

    # ── Scheduling helpers ───────────────────────────────────────────────
    def _market_ok(self, now: datetime) -> bool:
        return (not self.market_hours_only) or is_market_open(now)

    def _next_run_after(self, now: datetime) -> datetime:
        """Next wall-clock aligned slot (e.g. :00 :05 :10 ...) plus a small delay."""
        iv = self.interval_minutes
        base = now.replace(second=0, microsecond=0)
        slot = base + timedelta(minutes=iv - (base.minute % iv)) + timedelta(seconds=SLOT_DELAY_SECONDS)
        if self.market_hours_only and not is_market_open(slot):
            # first slot of the next session: one full interval after the open
            slot = _next_open_after(now) + timedelta(minutes=max(iv, 5), seconds=SLOT_DELAY_SECONDS)
        return slot

    # ── Main loop ────────────────────────────────────────────────────────
    async def _run_loop(self) -> None:
        logger.info("DebateScheduler loop initiated.")
        try:
            while self.is_running:
                target = datetime.fromisoformat(self.next_run) if self.next_run else datetime.now(IST)
                delay = (target - datetime.now(IST)).total_seconds()
                if delay > 0:
                    await asyncio.sleep(min(delay, 15.0))  # wake often so stop/config changes apply quickly
                    continue

                # Due: schedule the NEXT slot first so the countdown is always accurate
                self.next_run = self._next_run_after(datetime.now(IST)).isoformat()

                if not self._market_ok(datetime.now(IST)):
                    self.status_text = "Market closed - waiting for open"
                    continue

                await self._run_cycle()

                # If the cycle overran the next slot, skip ahead instead of firing back-to-back
                if datetime.fromisoformat(self.next_run) <= datetime.now(IST):
                    self.next_run = self._next_run_after(datetime.now(IST)).isoformat()
        except asyncio.CancelledError:
            logger.info("DebateScheduler loop cancelled.")
            raise
        except Exception as loop_err:  # pragma: no cover - defensive
            logger.error("Unexpected error in DebateScheduler loop: %s", loop_err, exc_info=True)
            self.last_error = f"Scheduler crashed: {loop_err}"
            self.status_text = "Stopped (error) - press Start again"
            self.is_running = False
            await self._save_state()
        finally:
            self._is_debating = False

    def _slot_key(self) -> str:
        return f"scheduler-slot:{self.user_id}:{self.symbol}"

    @staticmethod
    def _slot_value(now: datetime, interval_minutes: int) -> str:
        iv = max(1, int(interval_minutes))
        slot_minute = now.minute - (now.minute % iv)
        return f"{now.strftime('%Y-%m-%d %H')}:{slot_minute:02d}:{iv}"

    async def _claim_slot(self, now: datetime) -> bool:
        """Boolean wrapper around _claim_slot_status for backwards-compatible callers."""
        return await self._claim_slot_status(now) == SLOT_CLAIMED

    async def _claim_slot_status(self, now: datetime) -> str:
        """Atomically claim this user's interval slot in app_kv to prevent duplicate runs on restart."""
        if self.user_id is None:
            return SLOT_CLAIMED
        slot_val = self._slot_value(now, self.interval_minutes)
        slot_key = self._slot_key()
        now_ts = time.time()
        lease_payload = json.dumps({
            "slot": slot_val,
            "owner": _INSTANCE_ID,
            "claimed_at": now_ts,
            "expires_at": now_ts + DEBATE_TIMEOUT_SECONDS + 30.0,
            "status": "RUNNING",
        })

        async def _do_claim() -> str:
            async with async_session_factory() as session:
                await session.execute(
                    update(AppKVModel).where(AppKVModel.key == slot_key).values(value=AppKVModel.value)
                )
                row = await session.get(AppKVModel, slot_key)
                if row is not None and row.value:
                    existing_slot = row.value
                    existing_owner = None
                    existing_status = None
                    existing_claimed_at = 0.0
                    existing_expires_at = 0.0
                    try:
                        parsed = json.loads(row.value)
                        if isinstance(parsed, dict):
                            existing_slot = parsed.get("slot")
                            existing_owner = parsed.get("owner")
                            existing_status = parsed.get("status")
                            existing_claimed_at = float(parsed.get("claimed_at") or 0.0)
                            existing_expires_at = float(parsed.get("expires_at") or 0.0)
                    except (ValueError, TypeError):
                        pass

                    if existing_slot == slot_val:
                        if existing_status == "COMPLETED" or existing_owner is None:
                            return SLOT_ALREADY_CLAIMED
                        # Same instance or active unexpired lease from current process -> genuine duplicate
                        if existing_owner == _INSTANCE_ID or (now_ts < existing_expires_at and existing_claimed_at >= _PROCESS_START_TS):
                            return SLOT_ALREADY_CLAIMED
                        logger.warning("Reclaiming stale scheduler slot %s from restarted owner=%s", slot_val, existing_owner)

                if row is None:
                    session.add(AppKVModel(key=slot_key, value=lease_payload))
                else:
                    row.value = lease_payload
                await session.commit()
            return SLOT_CLAIMED

        try:
            return await asyncio.wait_for(_do_claim(), timeout=8.0)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            logger.warning("Scheduler slot claim timed out (%s).", exc)
            return SLOT_CLAIM_TIMEOUT
        except Exception as exc:
            logger.warning("Scheduler slot claim failed (database unavailable: %s).", exc)
            return SLOT_DATABASE_UNAVAILABLE

    async def _mark_slot_completed(self, now: datetime) -> None:
        """Mark the current slot as COMPLETED so restarts in the same window never re-run it."""
        if self.user_id is None:
            return
        slot_val = self._slot_value(now, self.interval_minutes)
        slot_key = self._slot_key()
        try:
            async def _do_mark():
                async with async_session_factory() as session:
                    row = await session.get(AppKVModel, slot_key)
                    if row is not None and row.value:
                        try:
                            parsed = json.loads(row.value)
                            if isinstance(parsed, dict) and parsed.get("slot") == slot_val:
                                parsed["status"] = "COMPLETED"
                                parsed["completed_at"] = time.time()
                                row.value = json.dumps(parsed)
                                await session.commit()
                        except (ValueError, TypeError):
                            pass
            await asyncio.wait_for(_do_mark(), timeout=5.0)
        except Exception as exc:
            logger.warning("Could not mark scheduler slot completed (%s).", exc)

    async def _release_slot(self, now: datetime) -> None:
        """Release the slot if the debate failed or timed out so retries are not blocked."""
        if self.user_id is None:
            return
        slot_val = self._slot_value(now, self.interval_minutes)
        slot_key = self._slot_key()
        try:
            async def _do_release():
                async with async_session_factory() as session:
                    row = await session.get(AppKVModel, slot_key)
                    if row is not None and row.value:
                        matches = row.value == slot_val
                        if not matches:
                            try:
                                parsed = json.loads(row.value)
                                matches = isinstance(parsed, dict) and parsed.get("slot") == slot_val
                            except (ValueError, TypeError):
                                matches = False
                        if matches:
                            row.value = ""
                            await session.commit()
            await asyncio.wait_for(_do_release(), timeout=5.0)
        except Exception as exc:
            logger.warning("Could not release failed scheduler slot (%s).", exc)

    async def _run_cycle(self) -> None:
        self._is_debating = True
        self.status_text = "Agents deliberating..."
        now = datetime.now(IST)
        claimed = False
        try:
            claim_outcome = await self._claim_slot_status(now)
            if claim_outcome == SLOT_ALREADY_CLAIMED:
                self.status_text = "Slot already claimed (restart/duplicate guard)"
                logger.info("Skipped duplicate scheduler slot for user=%s symbol=%s", self.user_id, self.symbol)
                return
            if claim_outcome == SLOT_CLAIM_TIMEOUT:
                self.last_error = "Scheduler slot claim timed out (CLAIM_TIMEOUT)"
                self.status_text = "Slot check timed out - retrying next slot"
                return
            if claim_outcome == SLOT_DATABASE_UNAVAILABLE:
                self.last_error = "Scheduler slot check failed (DATABASE_UNAVAILABLE)"
                self.status_text = "Database unavailable during slot check - retrying next slot"
                return
            claimed = True
            logger.info("Scheduled debate for %s ...", self.symbol)
            job = await debate_engine.start_debate_job(symbol=self.symbol, user_id=self.user_id, source="scheduled")
            self.last_job_id = job["job_id"]
            session = await debate_engine.wait_debate_job(job["job_id"], user_id=self.user_id)
            await self._mark_slot_completed(now)
            # Attaching to a manual analysis must not authorize automatic execution.
            scheduled_job = job.get("source") == "scheduled"
            self.last_run = datetime.now(IST).isoformat()
            self.last_session_id = session.id
            sources = [getattr(getattr(session, role, None), "analysis_source", "unknown") for role in ("bull", "bear", "judge")]
            if any(source != "gemini" for source in sources):
                self.last_error = "Saved analysis contains non-Gemini fallback; automatic trade blocked."
                self.status_text = "Degraded analysis saved (not a successful AI debate)"
                self._transient_retries = 0
                return
            self.run_count += 1
            self.last_error = None
            self._transient_retries = 0

            verdict = (session.judge.verdict or "").upper()
            if getattr(getattr(session, "market_snapshot", None), "data_quality", {}).get("analysis_only"):
                self.status_text = "Recorded off-market test completed — NO TRADE" if session.market_snapshot.data_quality.get("mode") == "RECORDED_TEST" else "Partial-data analysis completed — NO TRADE"
            elif verdict == "NO_TRADE":
                self.status_text = "Last verdict: NO TRADE"
            elif self.auto_execute and scheduled_job:
                await self._maybe_execute(session)
            else:
                self.status_text = f"Last verdict: {verdict} (auto-execute off)"
        except asyncio.CancelledError:
            if claimed:
                await self._release_slot(now)
            raise
        except asyncio.TimeoutError:
            if claimed:
                await self._release_slot(now)
            self.last_error = f"Debate timed out after {int(DEBATE_TIMEOUT_SECONDS)}s"
            self.status_text = "Last run timed out - retrying next slot"
            logger.warning(self.last_error)
        except Exception as exc:
            if claimed:
                await self._release_slot(now)
            self.last_error = f"{type(exc).__name__}: {exc}"
            # Market readiness and quota errors should wait for the next scheduled slot, not hammer providers.
            retryable = not isinstance(exc, ValueError) or not any(word in str(exc).lower() for word in ("candle", "history", "historical", "quota", "cooldown", "timed out", "market", "spot", "option chain"))
            if retryable and getattr(self, "_transient_retries", 0) < 1 and self.is_running and self._market_ok(now):
                self._transient_retries = getattr(self, "_transient_retries", 0) + 1
                self.next_run = (datetime.now(IST) + timedelta(seconds=20)).isoformat()
                self.status_text = "Transient failure - retrying in 20s"
            else:
                self._transient_retries = 0
                self.status_text = ("Waiting for market data — skipped until next slot"
                                    if "market data not ready for analysis" in str(exc).lower()
                                    else "Last run failed - retrying next slot")
            logger.error("Scheduled debate cycle failed: %s", exc, exc_info=True)
        finally:
            self._is_debating = False

    async def _maybe_execute(self, session) -> None:
        judge = session.judge
        verdict = (judge.verdict or "").upper()
        conf = getattr(judge, "confidence", 0) or 0
        conf_pct = conf * 10 if conf <= 10 else conf

        async def skip(reason: str) -> None:
            logger.info("Auto-execute skipped: %s", reason)
            self.status_text = f"{verdict}: skipped - {reason}"
            await debate_engine.mark_skipped(session, reason)

        if verdict not in ("BUY CE", "BUY PE"):
            return
        from quant_engine import is_nifty_judge_paper_policy
        if not is_nifty_judge_paper_policy(session.symbol,getattr(session,"quantitative_validation",None)) and conf_pct < MIN_CONFIDENCE_PCT:
            return await skip(f"confidence {conf}/10 below {MIN_CONFIDENCE_PCT // 10}/10")

        now = datetime.now(IST)
        bounds = get_session_bounds(now)
        if not settings.ALLOW_OFFHOURS_TRADING and (not bounds or now >= datetime.combine(now.date(), bounds[1], tzinfo=IST)-timedelta(minutes=30)):
            return await skip("session entry cutoff reached")

        for pos in list(paper_engine.active_positions.values()):
            if pos.get("user_id") == self.user_id and pos.get("underlying") == session.symbol:
                return await skip("a position in this index is already open")

        started=time.monotonic()
        session.execution_attempt={"status":"RUNNING","stage":"WAITING_EXECUTION_LOCK",
                                   "started_at":datetime.now(IST).isoformat()}
        async def recover(reason):
            stage=(session.execution_attempt or {}).get("stage","UNKNOWN")
            elapsed=round(time.monotonic()-started,2)
            session.execution_attempt={**(session.execution_attempt or {}),"elapsed_sec":elapsed}
            detail=f"{reason} at {stage} ({elapsed:g}s)"
            logger.warning("NIFTY_EXECUTION_INTERRUPTED debate=%s %s",session.id,detail)
            try:
                state=await asyncio.wait_for(debate_engine.reconcile_execution_outcome(session,detail),
                                             timeout=EXEC_RECOVERY_TIMEOUT_SECONDS)
            except Exception as exc:
                logger.warning("NIFTY_EXECUTION_RECONCILIATION_FAILED debate=%s %s",session.id,type(exc).__name__)
                state="EXECUTED" if session.executed else "OUTCOME_UNCONFIRMED"
                session.skip_reason=None
                session.execution_attempt={**(session.execution_attempt or {}),"status":state,"failure_reason":detail}
            if state=="EXECUTED":
                self.status_text=f"Executed {verdict}: {session.exec_symbol} @ {session.exec_entry_price} (fill confirmed)"
            elif state=="NOT_EXECUTED":
                self.status_text=f"{verdict}: skipped - {detail}"
            else:
                self.status_text=f"{verdict}: execution outcome unconfirmed - no retry ({stage})"
                self.last_error=self.status_text
        try:
            res = await asyncio.wait_for(
                debate_engine.execute_verdict(
                    session.id, lots=self.lots, user_id=self.user_id, auto=True
                ),
                timeout=EXEC_TIMEOUT_SECONDS,
            )
            self.status_text = (
                f"Executed {verdict}: {res.get('symbol')} @ {res.get('entry_price')} "
                f"(SL {res.get('stop_loss')} / TGT {res.get('target')})"
            )
            logger.info("Auto-executed %s", self.status_text)
        except asyncio.TimeoutError as exc:
            await recover(f"execution timed out: {exc}" if str(exc) else "execution timed out")
        except Exception as exc:
            stage=(session.execution_attempt or {}).get("stage","UNKNOWN")
            if session.executed or stage in ("COMMITTING_FILL","COMMITTED_FILL","SAVING_DEBATE_LINK") or "durable fill" in str(exc):
                await recover(f"execution interrupted: {exc}")
            else:
                await skip(f"execution failed: {exc}")


class SchedulerRegistry:
    """One scheduler per signed-in account in a single backend process.

    Persist account configs separately. Multi-worker leader election is not provided.
    """
    def __init__(self):
        self.schedulers: dict[int, DebateScheduler] = {}

    def for_user(self, user_id):
        if user_id is None:
            raise PermissionError("Sign in to use auto-debate.")
        if user_id not in self.schedulers:
            self.schedulers[user_id] = DebateScheduler(user_id)
        return self.schedulers[user_id]

    def get_status(self, viewer_id=None):
        scheduler = self.schedulers.get(viewer_id)
        return (scheduler or DebateScheduler(viewer_id)).get_status(viewer_id)

    async def start(self, *args, user_id=None, **kwargs):
        return await self.for_user(user_id).start(*args, user_id=user_id, **kwargs)

    async def stop(self, user_id=None):
        return await self.for_user(user_id).stop(user_id=user_id)

    async def restore(self):
        try:
            async with async_session_factory() as session:
                rows = (await session.execute(select(AppKVModel).where(
                    AppKVModel.key.like("scheduler:%") | (AppKVModel.key == _KV_KEY)))).scalars().all()
            configs = {}
            for row in rows:
                try:
                    cfg = json.loads(row.value)
                    uid = cfg.get("user_id")
                    if type(uid) is not int or uid <= 0:
                        continue
                    if row.key == _KV_KEY:
                        configs.setdefault(uid, cfg)
                    elif row.key == f"scheduler:{uid}":
                        configs[uid] = cfg
                except (ValueError, TypeError, AttributeError):
                    continue
            for uid, cfg in configs.items():
                if cfg.get("is_running"):
                    await self.start(interval_minutes=cfg.get("interval_minutes", 5),
                        symbol=cfg.get("symbol", "NIFTY"), auto_execute=cfg.get("auto_execute", False),
                        market_hours_only=cfg.get("market_hours_only", True), lots=cfg.get("lots", 1),
                        user_id=uid, immediate=False)
        except Exception as exc:
            logger.warning("Could not restore account schedulers: %s", exc)

    async def shutdown(self):
        await asyncio.gather(*(s.shutdown() for s in self.schedulers.values()))


_scheduler = SchedulerRegistry()


def get_scheduler() -> SchedulerRegistry:
    return _scheduler
