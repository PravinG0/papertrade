import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from broker_stream import BrokerStream

IST = ZoneInfo('Asia/Kolkata')


def test_stream_sessions_nse_mcx_and_weekend():
    stream = BrokerStream(None, True)
    assert stream._market_session_open(datetime(2026,12,28,10,0,tzinfo=IST))
    assert stream._market_session_open(datetime(2026,12,28,18,0,tzinfo=IST))
    assert not stream._market_session_open(datetime(2026,12,28,4,0,tzinfo=IST))
    assert not stream._market_session_open(datetime(2026,12,26,16,0,tzinfo=IST))


@pytest.mark.asyncio
async def test_closed_market_stream_never_authenticates(monkeypatch):
    async def authenticate():
        pytest.fail('broker login attempted while both markets closed')
    stream = BrokerStream(SimpleNamespace(authenticate=authenticate), True)
    monkeypatch.setattr(stream, '_market_session_open', lambda: False)
    async def sleep(seconds):
        assert seconds == 15
        raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    with pytest.raises(asyncio.CancelledError):
        await stream.run()
    assert not stream.connected
    assert stream.reconnects == 0


@pytest.mark.asyncio
async def test_failed_closed_display_quote_attempt_is_throttled_and_reopens(monkeypatch):
    from angel_service import AngelService
    from unittest.mock import AsyncMock
    svc = AngelService()
    monkeypatch.setattr(svc, 'is_configured', lambda: True)
    svc.stream.enabled = False
    active = False
    monkeypatch.setattr(svc, '_exchange_is_open', lambda exchange, now_dt=None: active)
    fetch = AsyncMock(return_value={})
    monkeypatch.setattr(svc, 'fetch_quotes', fetch)
    items = [('NSE', '99926000')]
    assert await svc.get_token_quotes(items, allow_closed=True) == {}
    assert await svc.get_token_quotes(items, allow_closed=True) == {}
    assert fetch.await_count == 1
    assert await svc.get_token_quotes(items, allow_closed=False) == {}
    assert fetch.await_count == 1
    # A minute later the exchange opens: no five minute closed-display delay.
    svc._rest_attempts[items[0]] -= 60
    active = True
    assert await svc.get_token_quotes(items, allow_closed=True) == {}
    assert fetch.await_count == 2
    await svc.close()
