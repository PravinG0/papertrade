from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import market_monitor as mm
from angel_service import angel_service
from debate_engine import debate_engine

IST = ZoneInfo('Asia/Kolkata')


def test_monitor_respects_holidays_special_hours_and_calendar_validity(monkeypatch):
    monkeypatch.setattr(mm.settings, 'MCX_RESEARCH_ENABLED', True)
    monkeypatch.setattr(mm.settings, 'MCX_HOLIDAYS', '2026-12-25')
    monkeypatch.setattr(mm.settings, 'MCX_SPECIAL_SESSIONS', '2026-12-26=17:00-20:00')
    monkeypatch.setattr(mm.settings, 'MCX_SESSION_VALID_FROM', '2026-11-02')
    monkeypatch.setattr(mm.settings, 'MCX_SESSION_VALID_UNTIL', '2027-03-12')
    monkeypatch.setattr(mm.settings, 'MCX_SESSION_OPEN', '10:00')
    monkeypatch.setattr(mm.settings, 'MCX_SESSION_CLOSE', '22:00')
    at = lambda y, m, d, h, minute=0: datetime(y, m, d, h, minute, tzinfo=IST)
    assert not mm.is_mcx_session(at(2026, 12, 25, 10))
    assert not mm.is_mcx_session(at(2026, 12, 26, 16, 59))
    assert mm.is_mcx_session(at(2026, 12, 26, 17))  # explicit weekend session
    assert not mm.is_mcx_session(at(2026, 12, 26, 20))
    assert not mm.is_mcx_session(at(2026, 12, 28, 9, 59))
    assert mm.is_mcx_session(at(2026, 12, 28, 10))
    assert not mm.is_mcx_session(at(2026, 12, 28, 22))
    assert not mm.is_mcx_session(at(2027, 3, 15, 12))  # unverified calendar
    assert mm.is_mcx_session(at(2026, 12, 28, 10).astimezone(timezone.utc))
    assert mm.is_nifty_session(at(2026, 12, 28, 10).astimezone(timezone.utc))
    monkeypatch.setattr(mm.settings, 'MCX_RESEARCH_ENABLED', False)
    assert not mm.is_mcx_session(at(2026, 12, 28, 12))


@pytest.mark.asyncio
async def test_build_snapshot_uses_real_debate_trace_and_skips_mcx_on_holiday(monkeypatch):
    monkeypatch.setattr(mm.settings, 'MCX_RESEARCH_ENABLED', True)
    monkeypatch.setattr(mm.settings, 'MCX_HOLIDAYS', '2026-12-25')
    monkeypatch.setattr(angel_service, 'stream', SimpleNamespace(status=lambda: {'enabled': False}))
    trace = {'job_id': 'regression-id', 'symbol': 'NIFTY', 'status': 'FAILED',
             'elapsed_sec': 1.2, 'error': 'offline error', 'internal': 'ignored'}
    monkeypatch.setattr(debate_engine, '_last_trace', trace, raising=False)
    keys = AsyncMock(side_effect=AssertionError('closed session should not read MCX ledger'))
    monkeypatch.setattr(mm, 'keys', keys)
    snapshot = await mm.build_snapshot(datetime(2026, 12, 25, 12, tzinfo=IST))
    assert snapshot['nifty_last_debate'] == {k: v for k, v in trace.items() if k != 'internal'}
    assert 'NIFTY_DEBATE_ERROR:offline error' in snapshot['alerts']
    assert not snapshot['nifty_open'] and not snapshot['mcx_open']
    assert snapshot['mcx_summary'] is None
    keys.assert_not_awaited()


@pytest.mark.asyncio
async def test_monitor_loop_skips_holiday_and_records_special_session(monkeypatch):
    monkeypatch.setattr(mm.settings, 'MCX_RESEARCH_ENABLED', True)
    monkeypatch.setattr(mm.settings, 'MCX_HOLIDAYS', '2026-12-25')
    monkeypatch.setattr(mm.settings, 'MCX_SPECIAL_SESSIONS', '2026-12-26=17:00-20:00')
    moments = iter([datetime(2026, 12, 25, 12, tzinfo=IST),
                    datetime(2026, 12, 26, 18, tzinfo=IST)])
    monkeypatch.setattr(mm, 'datetime', SimpleNamespace(now=lambda _: next(moments)))
    record = AsyncMock()
    monkeypatch.setattr(mm, 'record_snapshot', record)
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise mm.asyncio.CancelledError()

    monkeypatch.setattr(mm.asyncio, 'sleep', fake_sleep)
    with pytest.raises(mm.asyncio.CancelledError):
        await mm.market_monitor_loop()
    assert sleeps == [mm.CLOSED_POLL_SECONDS, mm.INTERVAL_SECONDS]
    record.assert_awaited_once_with(datetime(2026, 12, 26, 18, tzinfo=IST))
