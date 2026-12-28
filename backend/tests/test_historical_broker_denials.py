"""Offline broker denial classification and durable historical hold regressions."""
from contextlib import asynccontextmanager
from datetime import datetime
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from api_quota import (RollingQuota, QuotaExceeded, broker_quota,
                       response_classification, retry_after, safe_request_id)
from angel_service import AngelService
from test_candle_resilience import _configured_service
from test_mcx_ws_recovery import FUT, NOW, frames
from config import settings
from completed_cache import IST


@pytest.mark.parametrize("status,body,kind,code", [
    (403, {"status":False,"message":"Access denied because of exceeding access rate"}, "rate_limit", None),
    (403, {"status":False,"errorcode":"AB1021"}, "rate_limit", "AB1021"),
    (403, {"status":False,"message":"Forbidden"}, "forbidden_unknown", None),
    (403, {"status":False,"message":"Static IP not registered"}, "forbidden_ip", None),
    (403, {"status":False,"message":"No permission"}, "forbidden_access", None),
    (403, {"status":False,"errorcode":"AG8001"}, "forbidden_auth", "AG8001"),
    (429, {}, "rate_limit", None),
    (200, {"status":False,"errorcode":"AB1021"}, "rate_limit", "AB1021"),
    (200, {"status":False,"message":"IP address rejected"}, "forbidden_ip", None),
    (200, {"status":False,"message":"Too many requests"}, "rate_limit", None),
    (401, {}, "auth_expired", None),
    (200, {"status":False,"errorcode":"AG8003"}, "auth_expired", "AG8003"),
    (200, {"status":False,"errorcode":"PRIVATE_SECRET_DO_NOT_LOG"}, "broker_error", None),
    (200, {"status":True,"data":[]}, "success", None),
])
def test_classification(status,body,kind,code):
    assert response_classification(httpx.Response(status,json=body)) == (kind,code)


def test_safe_header_and_plain_text():
    assert response_classification(httpx.Response(403,text="Access denied because of exceeding access rate; SECRET")) == ("rate_limit",None)
    assert response_classification(httpx.Response(403,text="Forbidden from edge; SECRET")) == ("forbidden_unknown",None)
    assert safe_request_id({"x-request-id":"01234567-89ab-cdef-0123-456789abcdef"})=="01234567-89ab-cd"
    assert safe_request_id({"x-request-id":"Bearer SECRET"}) is None
    assert safe_request_id({"x-request-id":"192.168.1.1"}) is None
    assert retry_after({"Retry-After":"3600"})==3600
    assert retry_after({"Retry-After":"Thu, 01 Jan 1970 00:20:00 GMT"},now=100)==1100


@pytest.mark.asyncio
async def test_durable_adaptive_streak_shared_and_restart():
    from database import init_db
    await init_db()
    import uuid
    code="offline-test-"+uuid.uuid4().hex
    first,_=broker_quota(code,True)
    now=[10000.]
    first.clock=lambda:now[0]
    await first.acquire("historical")
    until,reason=await first.penalize("historical",1200,reason="rate_limit",adaptive=True)
    assert until==11200 and reason=="rate_limit"
    second,_=broker_quota(code,True)
    second.clock=lambda:now[0]
    with pytest.raises(QuotaExceeded) as caught:
        await second.acquire("historical",max_wait=0)
    assert caught.value.reason=="rate_limit" and caught.value.delay==1200
    assert await second.active_hold("historical")== (1200,"rate_limit")
    # Quotes and login are independent; no need to disable healthy WebSocket.
    await second.acquire("quote",max_wait=0)
    await second.acquire("auth",max_wait=0)
    now[0]=11201
    await second.acquire("historical",max_wait=0)
    # Success cannot reset adaptive history (e.g. empty response).
    until,reason=await second.penalize("historical",15,reason="rate_limit",adaptive=True)
    assert until==11231
    now[0]=11232
    until,reason=await first.penalize("historical",15,reason="forbidden_unknown",adaptive=True)
    assert until==12432 and reason=="forbidden_unknown"
    now[0]=12433
    # Decay only after a full quiet hour beyond the prior cooldown.
    now[0]+=3600
    until,_=await second.penalize("historical",1,reason="rate_limit",adaptive=True)
    assert until==now[0]+15


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,first_code,hold_code",[
    (403,{"status":False,"message":"Access denied because of exceeding access rate"},"HTTP_403","RATE_LIMIT_COOLDOWN"),
    (403,{"status":False,"message":"Forbidden"},"HTTP_403","BROKER_FORBIDDEN_COOLDOWN"),
    (403,{"status":False,"errorcode":"AG8001"},"HTTP_403","BROKER_FORBIDDEN_COOLDOWN"),
    (429,{},"HTTP_429","RATE_LIMIT_COOLDOWN"),
    (200,{"status":False,"errorcode":"AB1021"},"RATE_LIMIT_COOLDOWN","RATE_LIMIT_COOLDOWN"),
])
async def test_shared_history_hold_across_nifty_and_mcx_after_restart(monkeypatch, caplog, status,body,first_code,hold_code):
    import angel_service as mod
    import completed_cache
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return NOW if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    monkeypatch.setattr(completed_cache,'load_series',AsyncMock(return_value=None))
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock())
    durable={}
    @asynccontextmanager
    async def storage(): yield durable
    first=AngelService()
    second=AngelService()
    async def peek(): return durable
    for svc in (first,second):
        svc.quota=RollingQuota(storage=storage,peek=peek)
        svc.stream.enabled=False
        svc._jwt_token="SECRET_JWT"
        svc.api_key="SECRET_API_KEY"
        svc.client_code="SECRET_CLIENT"
        svc.pin="SECRET_PIN"
        svc.totp_secret="SECRET_TOTP"
        svc.authenticate=AsyncMock(return_value=True)
        svc._candle_min_interval=0
    first._series_restored.update(first._market_keys('CRUDEOIL',FUT).values())
    frame=frames()['15m']
    mcxkey=first._market_keys('CRUDEOIL',FUT)['15m']
    first._completed_candles[mcxkey]=(NOW.timestamp(),frame[:-1])
    resp=httpx.Response(status,json={**body,"secret":"SECRET_BODY"},headers={
        "Retry-After":"900","X-Request-ID":"SECRET_HEADER"})
    post=AsyncMock(return_value=resp)
    first.get_http_client=AsyncMock(return_value=SimpleNamespace(post=post))
    second.get_http_client=AsyncMock(return_value=SimpleNamespace(post=post))
    caplog.set_level(logging.INFO,logger="angel_service")
    mcx=await first._fetch_candles_singleflight('CRUDEOIL',{'exchange':'MCX','token':FUT.token},
        '15m','FIFTEEN_MINUTE','15d',mcxkey,FUT)
    assert mcx['error_code']==first_code
    assert first._candle_cooldown_until-time.time()>890
    assert durable['historical']['cooldown']-time.time()>890
    assert len(durable['historical']['attempts'])==1
    assert durable['historical']['rate_errors']==(hold_code=="RATE_LIMIT_COOLDOWN")
    assert durable['historical'].get('forbidden_errors',0)==(hold_code=="BROKER_FORBIDDEN_COOLDOWN")
    from test_nifty_ws_recovery import raw_frames
    second._series_restored.update(second._market_keys('NIFTY').values())
    niftykey=second._market_keys('NIFTY')['1m']
    second._completed_candles[niftykey]=(NOW.timestamp(),raw_frames(NOW)['1m'][:-1])
    second._jwt_token=None
    nifty=await second._fetch_candles_singleflight('NIFTY',{'exchange':'NSE','token':'99926000'},
        '1m','ONE_MINUTE','5d',niftykey,None)
    assert nifty['error_code']==hold_code
    assert post.await_count==1
    assert len(durable['historical']['attempts'])==1
    assert second._candle_cooldown_until-time.time()>890
    first.authenticate.assert_awaited_once_with()
    second.authenticate.assert_not_awaited()
    assert caplog.text.count("ANGEL_REST_ATTEMPT")==1
    assert "category=historical" in caplog.text
    assert "retry_after_seconds=900.0" in caplog.text
    assert "SECRET_" not in caplog.text
    assert "SECRET_" not in str(mcx)
    assert first._completed_candles[mcxkey][1]==frame[:-1]
