from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import market_monitor as mm

IST = ZoneInfo("Asia/Kolkata")


def test_session_detection_respects_weekday_and_hours(monkeypatch):
    monkeypatch.setattr(mm.settings, "MCX_RESEARCH_ENABLED", True)
    # Monday 10:00 IST -> both open
    mon_open = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    assert mm.is_nifty_session(mon_open) is True
    assert mm.is_mcx_session(mon_open) is True
    # Monday 18:00 IST -> MCX open, NIFTY closed
    mon_eve = datetime(2026, 12, 28, 18, 0, tzinfo=IST)
    assert mm.is_nifty_session(mon_eve) is False
    assert mm.is_mcx_session(mon_eve) is True
    # Sunday -> both closed
    sun = datetime(2026, 12, 27, 12, 0, tzinfo=IST)
    assert mm.is_nifty_session(sun) is False
    assert mm.is_mcx_session(sun) is False


def test_evaluate_alerts_flags_stale_disconnected_and_no_trade():
    alerts = mm._evaluate_alerts(
        nifty_open=True,
        mcx_open=True,
        stream={"enabled": True, "connected": False, "last_tick_age_seconds": 30.2, "error": "timeout"},
        last_debate={"status": "FAILED", "error": "boom"},
        mcx_summary={"recent_count": 6, "verdicts": {"NO_TRADE": 6}},
    )
    assert "BROKER_STREAM_DISCONNECTED" in alerts
    assert any(a.startswith("STALE_TICKS_") for a in alerts)
    assert any(a.startswith("STREAM_ERROR:") for a in alerts)
    assert any(a.startswith("NIFTY_DEBATE_ERROR:") for a in alerts)
    assert "MCX_ALL_RECENT_NO_TRADE" in alerts


def test_summarize_mcx_debates_counts_verdicts_and_reasons():
    debates = [
        {
            "timestamp": "2026-12-28T10:00:00+05:30",
            "verdict": "NO_TRADE",
            "future": "CRUDEOIL19JAN27FUT",
            "quantitative_validation": {"reasons": ["One or more timeframes unavailable."]},
            "execution": {"status": "NOT_EXECUTED"},
        },
        {
            "timestamp": "2026-12-28T10:30:00+05:30",
            "verdict": "BUY CE",
            "future": "CRUDEOIL19JAN27FUT",
            "quantitative_validation": {"reasons": []},
            "execution": {"status": "EXECUTED"},
        },
    ]
    summary = mm._summarize_mcx_debates(debates)
    assert summary["recent_count"] == 2
    assert summary["verdicts"] == {"NO_TRADE": 1, "BUY CE": 1}
    assert summary["top_reasons"][0]["reason"] == "One or more timeframes unavailable."
    assert summary["latest"]["verdict"] == "BUY CE"


@pytest.mark.asyncio
async def test_record_and_get_monitor_summary(monkeypatch):
    store = {}

    async def fake_build(now=None):
        return {
            "timestamp": now.isoformat(),
            "nifty_open": True,
            "mcx_open": True,
            "vix": 12.5,
            "broker_stream": {"enabled": True, "connected": True, "ticks": 100},
            "nifty_last_debate": None,
            "mcx_summary": None,
            "alerts": ["BROKER_STREAM_DISCONNECTED"],
        }

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_edit(key, default):
        data = store.setdefault(key, default())
        yield data

    async def fake_read(key, default):
        return store.get(key, default())

    monkeypatch.setattr(mm, "build_snapshot", fake_build)
    monkeypatch.setattr(mm, "edit", fake_edit)
    monkeypatch.setattr(mm, "read", fake_read)

    ts = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    await mm.record_snapshot(ts)
    summary = await mm.get_monitor_summary("2026-12-28")
    assert summary["count"] == 1
    assert summary["alert_counts"] == {"BROKER_STREAM_DISCONNECTED": 1}
    assert summary["latest"]["vix"] == 12.5


def test_health_is_warning_only_and_recovers():
    unhealthy = mm.market_data_health(market_open=True, data_source="stale",
        stream={"enabled": True, "connected": False, "error": "timeout"},
        frames=[{"timeframe": "5m", "status": "RECOVERY IN PROGRESS"}])
    assert unhealthy["warning_only"] is True
    assert unhealthy["status"] == "WARNING"
    assert len(unhealthy["warnings"]) == 4
    healthy = mm.market_data_health(market_open=True, data_source="live",
        stream={"enabled": True, "connected": True, "last_tick_age_seconds": 1},
        frames=[{"timeframe": "5m", "status": "READY"}])
    assert healthy["status"] == "OBSERVED_OK"
    assert healthy["warnings"] == []
    closed = mm.market_data_health(market_open=False, data_source="stale",
        stream={"enabled": True, "connected": False}, frames=[])
    assert closed["status"] == "MARKET_CLOSED"
