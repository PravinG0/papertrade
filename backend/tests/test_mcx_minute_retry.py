"""MCX exact-future 1m gap rotation, local retry delay and shared quota safeguards."""
from datetime import datetime, timedelta, time as dt_time
from unittest.mock import AsyncMock
import time
import pytest
from angel_service import AngelService
from completed_cache import IST, FRAME_INTERVALS, missing_confirmation_window
from config import settings, get_session_bounds
from mcx_market import CommodityContract, historical_mcx_bounds
from quant_engine import expected_starts

NOW=datetime(2026,11,30,14,15,5,tzinfo=IST)
FUT=CommodityContract('CRUDEOIL','2026-12-18',0,'FUT','MCX','567','CRUDEOIL18DEC26FUT',100,.1)
OTHER=CommodityContract('CRUDEOIL','2027-01-19',0,'FUT','MCX','568','CRUDEOIL19JAN27FUT',100,.1)


def frames(bounds=historical_mcx_bounds):
    return {f:[dict(time=int(datetime.combine(t,dt_time(0),IST).timestamp()) if f=='1d' else t,
                    open=100.,high=101.,low=99.,close=100.,volume=10.)
                for t in expected_starts(NOW-timedelta(seconds=2),f,bounds,200)]
            for f in FRAME_INTERVALS}


@pytest.fixture
def svc(monkeypatch):
    import angel_service as mod
    import completed_cache
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_AUTO_EXECUTION_ENABLED',False)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return NOW if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    service=AngelService(); service.stream.enabled=False
    service.quota.storage=None  # isolate durable broker mock from real DB
    monkeypatch.setattr(service,'is_configured',lambda:True)
    monkeypatch.setattr(service,'authenticate',AsyncMock(return_value=True))
    monkeypatch.setattr(completed_cache,'load_series',AsyncMock(return_value=None))
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock())
    service._jwt_token='test-only'
    service._candle_min_interval=0
    for fut in (FUT,OTHER):
        service._series_restored.update(service._market_keys('CRUDEOIL',fut).values())
    return service


def reply(rows=(),status=200):
    class Reply:
        status_code=status
        headers={'content-type':'application/json','Retry-After':'120'}
        def json(self):
            return {'status':True,'data':[
                [datetime.fromtimestamp(r['time'],IST).isoformat(),110,111,109,110,20] for r in rows]}
    return Reply()


def request_range(post):
    payload=post.call_args.kwargs['json']
    return payload['fromdate'],payload['todate']


def fmt(row):
    return datetime.fromtimestamp(row['time'],IST).strftime('%Y-%m-%d %H:%M')


def later_cycle(svc,key):
    # Only simulate passage of the existing warmup pacing interval; don't
    # bypass it in production or modify global broker cooldown.
    svc._series_backfill_attempts[key]=time.time()-181


def test_default_nifty_and_mcx_nonminute_plans_still_choose_oldest():
    nifty=frames(get_session_bounds)['1m']
    missing={nifty[i]['time'] for i in (140,190)}
    raw=[r for r in nifty if r['time'] not in missing]
    assert missing_confirmation_window(raw,NOW,'ONE_MINUTE',get_session_bounds)['slots']=={nifty[140]['time']}
    mcx=frames()['15m']
    raw=[r for i,r in enumerate(mcx) if i not in (140,190)]
    assert missing_confirmation_window(raw,NOW,'FIFTEEN_MINUTE',historical_mcx_bounds,
                known_history_only=True,allow_observed=True)['slots']=={mcx[140]['time']}


@pytest.mark.asyncio
async def test_warmup_rotates_newest_then_partial_then_older_without_retrying_unresolved(svc,monkeypatch):
    raw=frames()
    rows=raw['1m']
    indices=(140,180,181,182,190,191,192)
    for frame,key in svc._market_keys('CRUDEOIL',FUT).items():
        svc._completed_candles[key]=(NOW.timestamp(),[r for i,r in enumerate(raw[frame]) if frame!='1m' or i not in indices])
    key=svc._market_keys('CRUDEOIL',FUT)['1m']
    # Empty newest range; partial next range (with incidental confirmed neighbor);
    # non-target-only reply to oldest range; finally one expired retry succeeds.
    post=AsyncMock(side_effect=[reply(),reply([rows[180],rows[183]]),reply([rows[141]]),reply([rows[190]])])
    monkeypatch.setattr(svc,'_broker_post',post)
    assert '1m' in await svc.warmup_historical('CRUDEOIL',FUT)
    assert request_range(post)==(fmt(rows[190]),fmt(rows[193]))
    retry=svc._mcx_minute_retry_after
    assert {slot for series,slot in retry if series==key}=={rows[i]['time'] for i in (190,191,192)}
    assert await svc.warmup_historical('CRUDEOIL',FUT)=={}  # existing 180s pacing
    assert post.await_count==1

    later_cycle(svc,key)
    await svc.warmup_historical('CRUDEOIL',FUT)
    assert request_range(post)==(fmt(rows[180]),fmt(rows[183]))
    indexed={r['time']:r for r in svc._completed_candles[key][1]}
    assert indexed[rows[180]['time']]['close']==110
    assert indexed[rows[183]['time']]==rows[183]
    assert (key,rows[180]['time']) not in retry
    assert {(key,rows[i]['time']) for i in (181,182)}<=set(retry)
    assert rows[181]['time'] not in indexed

    later_cycle(svc,key)
    await svc.warmup_historical('CRUDEOIL',FUT)
    assert request_range(post)==(fmt(rows[140]),fmt(rows[141]))
    assert (key,rows[140]['time']) in retry
    assert post.await_count==3

    later_cycle(svc,key)
    auth_count=svc.authenticate.await_count
    await svc.warmup_historical('CRUDEOIL',FUT)
    assert post.await_count==3 and svc.authenticate.await_count==auth_count
    # An expired individual slot becomes eligible, without broadening its REST range.
    retry[(key,rows[190]['time'])]=time.monotonic()-1
    later_cycle(svc,key)
    await svc.warmup_historical('CRUDEOIL',FUT)
    assert request_range(post)==(fmt(rows[190]),fmt(rows[191]))
    assert (key,rows[190]['time']) not in retry
    # A valid observed WS bar and an out-of-window mark are pruned before any
    # new broker request; no duplicate verified data or artificial candles.
    cached=svc._completed_candles[key][1]
    svc._completed_candles[key]=(NOW.timestamp(),sorted(cached+[{**rows[191],'provenance':'websocket_observed'}],key=lambda r:r['time']))
    outside=(key,rows[0]['time']-60)
    retry[outside]=time.monotonic()+900
    later_cycle(svc,key)
    await svc.warmup_historical('CRUDEOIL',FUT)
    assert (key,rows[191]['time']) not in retry and outside not in retry
    assert post.await_count==4 and not settings.MCX_AUTO_EXECUTION_ENABLED


@pytest.mark.asyncio
async def test_contract_separation_and_global_403_cooldown(svc,monkeypatch):
    rows=frames()['1m']
    first=svc._market_keys('CRUDEOIL',FUT)['1m']
    second=svc._market_keys('CRUDEOIL',OTHER)['1m']
    for key in (first,second):
        svc._completed_candles[key]=(NOW.timestamp(),rows[:-1])
    post=AsyncMock(side_effect=[reply(),reply(status=403)])
    monkeypatch.setattr(svc,'_broker_post',post)
    async def fetch(fut,key):
        return await svc._fetch_candles_singleflight('CRUDEOIL',{'exchange':'MCX','token':fut.token},
                    '1m','ONE_MINUTE','5d',key,fut)
    assert (await fetch(FUT,first))['error_code']=='EMPTY_CANDLES'
    assert (first,rows[-1]['time']) in svc._mcx_minute_retry_after
    assert (await fetch(OTHER,second))['error_code']=='HTTP_403'
    assert post.call_args.kwargs['json']['symboltoken']==OTHER.token
    assert (second,rows[-1]['time']) not in svc._mcx_minute_retry_after
    assert svc._candle_cooldown_until-time.time()>110
    # Shared broker cooldown blocks even an independent NIFTY request.
    nifty=svc._market_keys('NIFTY')['1m']
    svc._completed_candles[nifty]=(NOW.timestamp(),frames(get_session_bounds)['1m'][:-1])
    blocked=await svc._fetch_candles_singleflight('NIFTY',{'exchange':'NSE','token':'99926000'},
                    '1m','ONE_MINUTE','5d',nifty,None)
    assert blocked['error_code']=='BROKER_FORBIDDEN_COOLDOWN'
    assert post.await_count==2


def test_retry_state_bounded(svc):
    rows=frames()['1m']
    key=svc._market_keys('CRUDEOIL',FUT)['1m']
    for i in range(svc._MCX_MINUTE_RETRY_MAX_SLOTS):
        svc._mcx_minute_retry_after[(f'old-exact-contract-{i}',i)]=time.monotonic()+1
    svc._defer_mcx_minute_response(key,rows[:-1],NOW,historical_mcx_bounds,{rows[-1]['time']},allow_observed=True)
    assert len(svc._mcx_minute_retry_after)<=svc._MCX_MINUTE_RETRY_MAX_SLOTS
    assert (key,rows[-1]['time']) in svc._mcx_minute_retry_after
