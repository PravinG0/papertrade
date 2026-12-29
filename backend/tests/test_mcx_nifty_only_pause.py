"""Offline tests for the one-time NIFTY-only isolation."""
from datetime import datetime
from unittest.mock import AsyncMock
import httpx, pytest
import mcx_pause, mcx_ai
from config import settings
from angel_service import AngelService
from mcx_pause import McxRestPaused
from test_mcx_ws_recovery import FUT


def test_ist_cutoff_and_next_day(monkeypatch):
    monkeypatch.setenv('MCX_REST_PAUSE_UNTIL','2026-12-29T15:30:00+05:30')
    assert mcx_pause.pause_active(datetime.fromisoformat('2026-12-29T09:15:00+05:30'))
    assert mcx_pause.pause_active(datetime.fromisoformat('2026-12-29T15:29:59+05:30'))
    assert not mcx_pause.pause_active(datetime.fromisoformat('2026-12-29T15:30:00+05:30'))
    assert not mcx_pause.pause_active(datetime.fromisoformat('2026-12-30T09:15:00+05:30'))

@pytest.mark.asyncio
async def test_no_mcx_quote_login_or_historical_transport(monkeypatch):
    monkeypatch.setattr(mcx_pause,'pause_active',lambda now=None: True)
    s=AngelService();s.authenticate=AsyncMock(side_effect=AssertionError('No auth'))
    monkeypatch.setattr(s.quota,'acquire',AsyncMock(side_effect=AssertionError('No quota')))
    assert await s.fetch_quotes({'MCX':['123']})=={}
    with pytest.raises(McxRestPaused):
        await s._broker_post('getCandleData',json={'exchange':'MCX'},headers={})
    with pytest.raises(McxRestPaused):
        await s._broker_post('quote',json={'exchangeTokens':{'MCX':['123']}},headers={})
    s.authenticate.assert_not_awaited();s.quota.acquire.assert_not_awaited()

@pytest.mark.asyncio
async def test_mixed_quote_and_nifty_history_still_sent(monkeypatch):
    monkeypatch.setattr(mcx_pause,'pause_active',lambda now=None: True)
    s=AngelService();monkeypatch.setattr(s.quota,'acquire',AsyncMock())
    post=AsyncMock(return_value=httpx.Response(200,json={'status':True}));s.get_http_client=AsyncMock(return_value=type('Client',(),{'post':post})())
    await s._broker_post('quote',json={'exchangeTokens':{'MCX':['123'],'NFO':['456'],'NSE':['789']}},headers={})
    assert post.await_args.kwargs['json']=={'exchangeTokens':{'NFO':['456'],'NSE':['789']}}
    await s._broker_post('getCandleData',json={'exchange':'NSE'},headers={})
    assert post.await_args.kwargs['json']=={'exchange':'NSE'}

@pytest.mark.asyncio
async def test_warmup_keeps_websocket_cache_no_rest(monkeypatch):
    monkeypatch.setattr(mcx_pause,'pause_active',lambda now=None:True)
    s=AngelService();monkeypatch.setattr(s,'is_configured',lambda:True)
    s.refresh_market_cache=AsyncMock(); s.authenticate=AsyncMock(side_effect=AssertionError('No login'))
    assert await s.warmup_historical('CRUDEOIL',FUT)=={'skipped':'MCX_REST_PAUSED'}
    s.refresh_market_cache.assert_awaited_once_with('CRUDEOIL',FUT);s.authenticate.assert_not_awaited()

@pytest.mark.asyncio
async def test_scheduler_claim_and_manual_run_paused(monkeypatch):
    monkeypatch.setattr(mcx_ai,'pause_active',lambda now=None: True)
    assert await mcx_ai.claim(42,True) is None
    assert await mcx_ai.claim(42,False) is None
    with pytest.raises(ValueError,match='paused'):
        await mcx_ai.run(42)
