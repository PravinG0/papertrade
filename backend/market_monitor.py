"""
Lightweight 30-minute live-market monitor for TradeLab (NIFTY first, then MCX).

Runs inside the always-on cloud backend during active market sessions only
(no laptop required), saving one compact JSON snapshot per 30-minute slot into
``app_kv`` under ``market-monitor:YYYY-MM-DD`` (~1-5 KB/day).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
import logging
from typing import Any, Optional
from zoneinfo import ZoneInfo

from config import get_session_bounds, settings
from mcx_market import configured_mcx_bounds
from mcx_storage import edit, keys, read

logger = logging.getLogger("tradelab_market_monitor")

IST = ZoneInfo("Asia/Kolkata")
KEY_PREFIX = "market-monitor:"
MAX_SNAPSHOTS_PER_DAY = 48
INTERVAL_SECONDS = 1800  # 30 minutes
CLOSED_POLL_SECONDS = 300  # 5 minutes when no market is open


def _empty_day() -> dict[str, Any]:
    return {"snapshots": []}


def is_nifty_session(now: datetime) -> bool:
    bounds = get_session_bounds(now)
    return bool(bounds and bounds[0] <= now.astimezone(IST).time() < bounds[1])


def is_mcx_session(now: datetime) -> bool:
    if not settings.MCX_RESEARCH_ENABLED:
        return False
    bounds = configured_mcx_bounds(now)
    return bool(bounds and bounds[0] <= now.astimezone(IST).time() < bounds[1])


def _summarize_mcx_debates(debates: list[dict[str, Any]]) -> dict[str, Any]:
    recent = debates[-20:] if debates else []
    verdicts = Counter(str(d.get("verdict") or "UNKNOWN") for d in recent)
    reasons: Counter[str] = Counter()
    for d in recent:
        qv = d.get("quantitative_validation") or {}
        if isinstance(qv, dict):
            for r in qv.get("reasons") or []:
                reasons[str(r)[:120]] += 1
    latest = recent[-1] if recent else None
    return {
        "recent_count": len(recent),
        "verdicts": dict(verdicts),
        "top_reasons": [{"reason": r, "count": c} for r, c in reasons.most_common(5)],
        "latest": (
            {
                "timestamp": latest.get("timestamp"),
                "verdict": latest.get("verdict"),
                "future": latest.get("future"),
                "execution_status": (latest.get("execution") or {}).get("status"),
            }
            if latest
            else None
        ),
    }


def _evaluate_alerts(
    *,
    nifty_open: bool,
    mcx_open: bool,
    stream: dict[str, Any],
    last_debate: Optional[dict[str, Any]],
    mcx_summary: Optional[dict[str, Any]],
) -> list[str]:
    alerts: list[str] = []
    if (nifty_open or mcx_open) and stream.get("enabled"):
        if not stream.get("connected"):
            alerts.append("BROKER_STREAM_DISCONNECTED")
        age = stream.get("last_tick_age_seconds")
        if age is not None and age > 15:
            alerts.append(f"STALE_TICKS_{round(float(age), 1)}s")
        if stream.get("error"):
            alerts.append(f"STREAM_ERROR:{str(stream['error'])[:80]}")
    if last_debate and (last_debate.get("error") or str(last_debate.get("status") or "").upper() == "FAILED"):
        alerts.append(f"NIFTY_DEBATE_ERROR:{str(last_debate.get('error') or last_debate.get('status'))[:80]}")
    if mcx_open and mcx_summary and mcx_summary.get("recent_count", 0) >= 5:
        verdicts = mcx_summary.get("verdicts") or {}
        if verdicts.get("NO_TRADE", 0) == mcx_summary["recent_count"]:
            alerts.append("MCX_ALL_RECENT_NO_TRADE")
    return alerts


def market_data_health(*, market_open: bool, data_source: str, stream: dict[str, Any], frames: list[dict[str, Any]]) -> dict[str, Any]:
    """Observational warnings only: never authorizes or vetoes a trade."""
    warnings = []
    if market_open:
        if data_source != "live":
            warnings.append("Live broker data unavailable")
        if stream.get("enabled") and not stream.get("connected"):
            warnings.append("Broker stream disconnected")
        age = stream.get("last_tick_age_seconds")
        if stream.get("enabled") and stream.get("connected") and age is not None and age > 15:
            warnings.append(f"Broker ticks stale ({age:.0f}s)")
        if stream.get("error"):
            warnings.append("Broker stream reported an error")
    for frame in frames:
        if frame.get("status") != "READY":
            warnings.append(f"{frame.get('timeframe', '?')} candles: {frame.get('status', 'UNKNOWN')}")
    return {"warning_only": True, "status": "WARNING" if warnings else "OBSERVED_OK" if market_open and frames else "MARKET_CLOSED" if not market_open else "UNKNOWN",
            "warnings": warnings, "market_open": market_open, "source": data_source}


async def build_snapshot(now: Optional[datetime] = None) -> dict[str, Any]:
    from angel_service import angel_service
    from debate_engine import debate_engine

    now = now or datetime.now(IST)
    nifty_open = is_nifty_session(now)
    mcx_open = is_mcx_session(now)

    stream_status = {}
    if getattr(angel_service, "stream", None):
        raw_stream = angel_service.stream.status()
        stream_status = {
            "enabled": raw_stream.get("enabled"),
            "connected": raw_stream.get("connected"),
            "subscribed": raw_stream.get("subscribed"),
            "ticks": raw_stream.get("ticks"),
            "last_tick_age_seconds": raw_stream.get("last_tick_age_seconds"),
            "reconnects": raw_stream.get("reconnects"),
            "error": raw_stream.get("error"),
        }

    trace = debate_engine.last_trace()
    last_debate = None
    if isinstance(trace, dict):
        last_debate = {
            "job_id": trace.get("job_id"),
            "symbol": trace.get("symbol"),
            "status": trace.get("status"),
            "elapsed_sec": trace.get("elapsed_sec"),
            "error": trace.get("error"),
        }

    # Reads from in-memory write-through cache in mcx_storage (near-zero DB egress).
    mcx_summary = None
    if mcx_open:
        debates_all: list[dict[str, Any]] = []
        for k in await keys("mcx-paper:"):
            ledger = await read(k, lambda: {"debates": []})
            debates_all.extend(ledger.get("debates") or [])
        mcx_summary = _summarize_mcx_debates(debates_all)

    try:
        frames = angel_service.historical_readiness("NIFTY") if nifty_open else []
    except Exception:
        frames = [{"timeframe": "NIFTY", "status": "CACHE STATUS UNAVAILABLE"}]
    health = market_data_health(market_open=nifty_open or mcx_open,
                                data_source=getattr(angel_service, "data_source", "unknown"),
                                stream=stream_status, frames=frames)
    alerts = _evaluate_alerts(
        nifty_open=nifty_open,
        mcx_open=mcx_open,
        stream=stream_status,
        last_debate=last_debate,
        mcx_summary=mcx_summary,
    )

    return {
        "timestamp": now.isoformat(),
        "nifty_open": nifty_open,
        "mcx_open": mcx_open,
        "vix": getattr(angel_service, "vix", None),
        "broker_stream": stream_status,
        "nifty_last_debate": last_debate,
        "mcx_summary": mcx_summary,
        "alerts": alerts,
        "market_data_health": health,
    }


async def record_snapshot(now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(IST)
    snap = await build_snapshot(now)
    day_key = f"{KEY_PREFIX}{now.strftime('%Y-%m-%d')}"
    async with edit(day_key, _empty_day) as bucket:
        snaps = bucket.setdefault("snapshots", [])
        snaps.append(snap)
        if len(snaps) > MAX_SNAPSHOTS_PER_DAY:
            del snaps[:-MAX_SNAPSHOTS_PER_DAY]
    if snap["alerts"]:
        logger.warning("[MarketMonitor] Alerts at %s: %s", snap["timestamp"], snap["alerts"])
    else:
        logger.info("[MarketMonitor] Recorded snapshot at %s (nifty=%s, mcx=%s)", snap["timestamp"], snap["nifty_open"], snap["mcx_open"])
    return snap


async def get_monitor_summary(date_str: Optional[str] = None) -> dict[str, Any]:
    target = date_str or datetime.now(IST).strftime("%Y-%m-%d")
    day_key = f"{KEY_PREFIX}{target}"
    data = await read(day_key, _empty_day)
    snapshots = data.get("snapshots") or []
    alert_counts: Counter[str] = Counter()
    for s in snapshots:
        for a in s.get("alerts") or []:
            alert_counts[str(a)] += 1
    return {
        "date": target,
        "count": len(snapshots),
        "alert_counts": dict(alert_counts),
        "latest": snapshots[-1] if snapshots else None,
        "snapshots": snapshots,
    }


async def market_monitor_loop() -> None:
    """Record one compact snapshot every 30 minutes only while NIFTY or MCX is open."""
    while True:
        try:
            now = datetime.now(IST)
            if is_nifty_session(now) or is_mcx_session(now):
                await record_snapshot(now)
                await asyncio.sleep(INTERVAL_SECONDS)
            else:
                await asyncio.sleep(CLOSED_POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[MarketMonitor] Snapshot failed")
            await asyncio.sleep(CLOSED_POLL_SECONDS)
