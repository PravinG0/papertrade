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
