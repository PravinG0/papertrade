from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo
import time
import pytest
from angel_service import AngelService

@pytest.mark.asyncio
async def test_mtm_ignores_rest_cache_and_never_requests_missing_or_stale_ticks(monkeypatch):
    svc=AngelService()
    monkeypatch.setattr(svc,'is_configured',lambda:True)
    monkeypatch.setattr(svc,'_exchange_is_open',lambda *a:True)
    svc.stream.enabled=True
    svc.stream.connected=True
    svc.stream.watch=Mock()
    key=('NFO','123')
    now=datetime.now(ZoneInfo('Asia/Kolkata'))
    quote={'ltp':11.6,'_feed_epoch':now.timestamp(),'depth':{'buy':[{'price':11.5}],'sell':[{'price':11.7}]},'_transport':'websocket'}
    svc._rest_quote_cache[key]=(time.time(),{**quote,'_transport':'rest'})
    monkeypatch.setattr(svc.stream,'get',Mock(return_value=None))
    fetch=AsyncMock(return_value={})
    monkeypatch.setattr(svc,'fetch_quotes',fetch)
    for _ in range(3):
        assert await svc.get_token_quotes([key],websocket_only=True)=={}
    fetch.assert_not_awaited()
    monkeypatch.setattr(svc,'_quote_is_current',lambda q, age: q is not None and q.get('_transport')=='websocket')
    svc.stream.get.return_value=quote
    assert (await svc.get_token_quotes([key],websocket_only=True))['123']==quote
    fetch.assert_not_awaited()
    svc.stream.get.return_value=None
    svc.stream.enabled=False
    assert await svc.get_token_quotes([key],websocket_only=True)=={}
    fetch.assert_not_awaited()
    # Explicit execution/default path still has genuine missing quote recovery.
    svc._rest_quote_cache.clear()
    assert await svc.get_token_quotes([key])=={}
    fetch.assert_awaited_once()
    await svc.close()

@pytest.mark.asyncio
async def test_executable_mtm_uses_bid_and_forwards_ws_only(monkeypatch):
    svc=AngelService()
    svc.stream.watch=Mock()
    symbol='NIFTY29DEC2625150PE'
    c=SimpleNamespace(symbol=symbol,exchange='NFO',token='123')
    monkeypatch.setattr(svc,'ensure_contracts',AsyncMock(return_value=True))
    monkeypatch.setattr(svc,'_pick_contract',lambda *a:c)
    monkeypatch.setattr(svc,'_quote_is_current',lambda *a:True)
    quote={'ltp':11.6,'depth':{'buy':[{'price':11.5}],'sell':[{'price':11.7}]}}
    get=AsyncMock(return_value={'123':quote})
    monkeypatch.setattr(svc,'get_token_quotes',get)
    leg={'id':'pos','symbol':symbol,'underlying':'NIFTY','strike':25150,'option_type':'PE','side':'BUY'}
    assert await svc.executable_prices([leg],websocket_only=True)=={'pos':11.5}
    get.assert_awaited_with([('NFO','123')], priority=True, websocket_only=True)
    get.return_value={}
    assert await svc.executable_prices([leg],websocket_only=True)=={}
    assert await svc.executable_prices([leg])=={}
    get.assert_awaited_with([('NFO','123')],priority=True)
    await svc.close()
