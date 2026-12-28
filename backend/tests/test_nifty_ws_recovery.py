"""NIFTY WebSocket evidence and recovery safety; no live network/DB."""
from datetime import datetime, timedelta, time
from unittest.mock import AsyncMock

import pytest

from angel_service import AngelService
from analysis_readiness import assess_analysis_frames, is_analysis_only
from config import settings, get_session_bounds
from completed_cache import IST, FRAME_INTERVALS
from quant_engine import expected_starts, validate_direction
from small_capital import core_ready


def raw_frames(now):
    frames={}
    for frame in FRAME_INTERVALS:
        frames[frame]=[dict(time=int(datetime.combine(t,time(0),IST).timestamp()) if frame=='1d' else t,
                           open=100., high=101., low=99., close=100., volume=10.)
                       for t in expected_starts(now,frame,get_session_bounds,200)]
    return frames


def test_mixed_ws_research_only_and_broker_confirmation_restores_eligibility():
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    raw=raw_frames(now-timedelta(seconds=2))
    for frame in ('1m','5m'):
        raw[frame][-1]['provenance']='websocket_observed' if frame=='1m' else 'aggregated_websocket'
    selected, features, quality=assess_analysis_frames(raw,now,get_session_bounds,research_only_ws=True)
    snap={'symbol':'NIFTY','data_status':'cached','spot_fresh':True,'session_active':True,
          'data_quality':quality,'timeframes':features,'candle_provenance':'mixed_observed_websocket'}
    assert selected['5m'] and quality['websocket_research_only']
    assert is_analysis_only(snap)
    assert not core_ready(snap,now,get_session_bounds)
    assert not validate_direction(snap,'BUY CE',10,1)['eligible']
    for frame in ('1m','5m'):
        raw[frame][-1].pop('provenance')
    _,features,quality=assess_analysis_frames(raw,now,get_session_bounds,research_only_ws=True)
    assert quality['status']=='FULL' and not quality['analysis_only']
    assert core_ready({**snap,'data_quality':quality,'timeframes':features,'candle_provenance':'broker_history'},now-timedelta(seconds=2),get_session_bounds)


def test_stale_unused_observation_does_not_poison_confirmed_dataset():
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    raw=raw_frames(now-timedelta(seconds=2))
    raw['5m'][0]['provenance']='aggregated_websocket'
    selected,_,quality=assess_analysis_frames(raw,now,get_session_bounds,research_only_ws=True)
    assert quality['status']=='FULL' and not quality['websocket_research_only']
    assert all('websocket' not in r.get('provenance','') for r in selected['5m'])


@pytest.mark.asyncio
async def test_recovery_waits_for_cooldown_and_prioritizes_unconfirmed_gap(monkeypatch):
    import angel_service as mod
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'V6_AUTO_EXECUTION_ENABLED',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    svc=AngelService()
    svc.stream.enabled=False
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    monkeypatch.setattr(svc,'refresh_market_cache',AsyncMock())
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    raw=raw_frames(now-timedelta(seconds=2))
    raw['1m'][-1]['provenance']='websocket_observed'
    for frame,key in svc._market_keys('NIFTY').items():
        svc._completed_candles[key]=(now.timestamp(),raw[frame])
    fetch=AsyncMock(return_value={'source':'stale','error_code':'HTTP_403'})
    monkeypatch.setattr(svc,'_fetch_candles_singleflight',fetch)
    svc._candle_cooldown_until=mod.time.time()+120
    assert await svc.warmup_historical('NIFTY')=={}
    fetch.assert_not_awaited()
    svc._candle_cooldown_until=0
    assert '1m' in await svc.warmup_historical('NIFTY')
    assert fetch.await_count==1
    assert await svc.warmup_historical('NIFTY')=={}
    assert fetch.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status, first_error", [(403, "HTTP_403"), (200, "RATE_LIMIT_COOLDOWN")])
async def test_real_recovery_respects_broker_cooldown(monkeypatch, http_status, first_error):
    import angel_service as mod
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    svc=AngelService()
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    svc._jwt_token='test-only'
    svc.stream.enabled=False
    monkeypatch.setattr(svc,'authenticate',AsyncMock(return_value=True))
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    key=svc._market_keys('NIFTY')['1m']
    incomplete=raw_frames(now-timedelta(seconds=2))['1m'][:-1]
    svc._completed_candles[key]=(now.timestamp(),incomplete)
    class Rejected:
        status_code=http_status
        headers={'Retry-After':'120','content-type':'application/json'}
        def json(self):
            return {"status": False, "errorcode": "AB1021", "message": "Too many requests"}
    call=AsyncMock(return_value=Rejected())
    monkeypatch.setattr(svc,'_broker_post',call)
    async def fetch():
        return await svc._fetch_candles_singleflight('NIFTY',{'exchange':'NSE','token':'99926000'},'1m','ONE_MINUTE','5d',key,None)
    first=await fetch()
    assert first['error_code']==first_error
    assert svc._candle_cooldown_until-mod.time.time()>115
    second=await fetch()
    assert second['error_code']=='RATE_LIMIT_COOLDOWN'
    assert call.await_count==1 and svc._completed_candles[key][1]==incomplete


def test_restored_observed_bars_retain_provenance_and_aggregation_never_fills_gap():
    from completed_cache import completed, aggregate_candles, merge_series
    now=datetime(2026,11,30,10,0,5,tzinfo=IST)
    stamps=expected_starts(now-timedelta(seconds=2),'1m',get_session_bounds,5)
    rows=[dict(time=t,open=100.,high=101.,low=99.,close=100.,volume=0.,
               provenance='websocket_observed') for t in stamps]
    restored=completed(rows,now,'ONE_MINUTE',get_session_bounds)
    five=aggregate_candles(restored,5,get_session_bounds,source_minutes=1)
    assert len(five)==1 and five[0]['provenance']=='aggregated_websocket'
    assert not aggregate_candles(restored[:-1],5,get_session_bounds,source_minutes=1)
    assert merge_series([],five,'FIVE_MINUTE')[0]['provenance']=='aggregated_websocket'
    native={**five[0]};native.pop('provenance')
    assert merge_series(five,[native],'FIVE_MINUTE')==[native]


def test_nifty_premarket_warmup_honors_calendar_and_mcx_window():
    from main import _nse_history_backfill_window, _warmup_exchange_open
    monday=datetime(2026,11,30,8,45,tzinfo=IST)
    session=get_session_bounds(monday)
    assert _nse_history_backfill_window(monday,session)
    assert not _warmup_exchange_open(monday,session)  # MCX generic behavior unchanged
    assert not _nse_history_backfill_window(monday-timedelta(minutes=1),session)
    assert not _nse_history_backfill_window(monday.replace(hour=15,minute=30),session)
    sunday=monday-timedelta(days=1)
    assert not _nse_history_backfill_window(sunday,get_session_bounds(sunday))
    assert not _nse_history_backfill_window(monday,None)  # holidays/calendar unavailable
