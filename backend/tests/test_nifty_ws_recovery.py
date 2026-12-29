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
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',False)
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
    svc.quota.storage=None  # isolate durable broker mock from real DB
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


def test_precise_gap_planner_targets_disjoint_gaps_one_at_a_time_and_low_coverage():
    from completed_cache import missing_confirmation_window
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    rows=raw_frames(now-timedelta(seconds=2))['15m']
    # Split two gaps by confirmed rows; use only 60/200 valid slots.
    sparse=rows[60:120]
    plan=missing_confirmation_window(sparse,now,'FIFTEEN_MINUTE',get_session_bounds)
    assert not plan['seed']
    assert plan['slots']=={r['time'] for r in rows[:60]}
    assert not plan['slots'].intersection(r['time'] for r in sparse)
    first=missing_confirmation_window(sparse+rows[:60],now,'FIFTEEN_MINUTE',get_session_bounds)
    assert first['slots']=={r['time'] for r in rows[120:]}
    ws=[{**r,'provenance':'aggregated_websocket'} for r in rows]
    observed=missing_confirmation_window(ws,now,'FIFTEEN_MINUTE',get_session_bounds)
    assert not observed['seed'] and len(observed['slots'])==200
    assert missing_confirmation_window([],now,'FIFTEEN_MINUTE',get_session_bounds)['seed']
    assert missing_confirmation_window(rows,now,'FIFTEEN_MINUTE',get_session_bounds)['slots']==set()


@pytest.mark.asyncio
@pytest.mark.parametrize('empty',[False,True])
async def test_precise_gap_fetch_never_overwrites_confirmed_or_expands_empty(monkeypatch,empty):
    import angel_service as mod
    import completed_cache
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    svc=AngelService()
    svc.quota.storage=None  # isolate the durable quota mock from real storage
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    svc._jwt_token='test-only'
    svc.stream.enabled=False
    monkeypatch.setattr(svc,'authenticate',AsyncMock(return_value=True))
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock())
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    rows=raw_frames(now-timedelta(seconds=2))['1m']
    key=svc._market_keys('NIFTY')['1m']
    # First gap is one absent slot, then confirmed slot, then another gap.
    original=[r for i,r in enumerate(rows) if i not in (194,196)]
    svc._completed_candles[key]=(now.timestamp(),original)
    class FakeResponse:
        status_code=200
        headers={'content-type':'application/json'}
        def json(self):
            # Deliberately include the confirmed neighbor and the second gap
            # even though they are not part of the requested run.
            data=[] if empty else [[datetime.fromtimestamp(rows[i]['time'],IST).isoformat(),
                      110,111,109,110,20] for i in (194,195,196)]
            return {'status':True,'data':data}
    post=AsyncMock(return_value=FakeResponse())
    monkeypatch.setattr(svc,'_broker_post',post)
    result=await svc._fetch_candles_singleflight('NIFTY',{'exchange':'NSE','token':'99926000'},'1m','ONE_MINUTE','5d',key,None)
    assert post.await_count==1, result.get("reason")
    payload=post.call_args.kwargs['json']
    assert payload['fromdate']==datetime.fromtimestamp(rows[194]['time'],IST).strftime('%Y-%m-%d %H:%M')
    assert payload['todate']==datetime.fromtimestamp(rows[195]['time'],IST).strftime('%Y-%m-%d %H:%M')
    indexed={r['time']:r for r in svc._completed_candles[key][1]}
    assert indexed[rows[195]['time']]==rows[195]
    assert rows[196]['time'] not in indexed
    if empty:
        assert result['error_code']=='EMPTY_CANDLES'
        assert rows[194]['time'] not in indexed
    else:
        assert indexed[rows[194]['time']]['close']==110


@pytest.mark.asyncio
async def test_nifty_checkpoint_preserves_confirmed_cross_worker_candles(monkeypatch):
    from contextlib import asynccontextmanager
    from completed_cache import save_series
    import mcx_storage
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    rows=raw_frames(now-timedelta(seconds=2))['1m'][-2:]
    observed={**rows[1],'provenance':'websocket_observed'}
    state={'rows':[rows[0],observed],'fetched':now.timestamp()}
    @asynccontextmanager
    async def edit(key,default):
        yield state
    monkeypatch.setattr(mcx_storage,'edit',edit)
    newer=[{**r,'open':110.,'high':111.,'low':109.,'close':110.} for r in rows]
    key=AngelService()._market_keys('NIFTY')['1m']
    await save_series(key,newer,now.timestamp()+10,'ONE_MINUTE')
    assert state['rows']==[rows[0],newer[1]]

def test_paper_ready_observed_candles_keep_provenance_and_fail_closed(monkeypatch):
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    raw=raw_frames(now-timedelta(seconds=2))
    for frame in ('1m','5m'):
        raw[frame][-1]['provenance']='websocket_observed' if frame=='1m' else 'aggregated_websocket'
    selected,features,quality=assess_analysis_frames(raw,now,get_session_bounds,paper_ws=True)
    snap={'symbol':'NIFTY','data_status':'cached','spot_fresh':True,'session_active':True,
          'data_quality':quality,'timeframes':features,'candle_provenance':'mixed_observed_websocket'}
    assert quality['status']=='FULL' and quality['websocket_paper_eligible']
    assert not is_analysis_only(snap)
    assert core_ready(snap,now-timedelta(seconds=2),get_session_bounds)
    assert selected['1m'][-1]['provenance']=='websocket_observed'
    directional={**snap,'timeframes':{f:{**v,'direction':'BULLISH'} for f,v in features.items()},
                 'spot_price':102.,'vwap':100.,'session_reference':'TYPICAL_PRICE_PROXY','supertrend_direction':'BULLISH'}
    assert validate_direction(directional,'BUY CE',10,8)['eligible']
    assert not validate_direction({**directional,'spot_fresh':False},'BUY CE',10,8)['eligible']
    assert not validate_direction(directional,'NO_TRADE',10,8)['eligible']
    assert is_analysis_only({**snap,'data_quality':{'status':'FULL'}})  # older snapshot not implicitly promoted
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',False)
    assert is_analysis_only(snap)
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    raw['5m']=raw['5m'][:-1]  # actual missing latest candle
    _,_,bad=assess_analysis_frames(raw,now,get_session_bounds,paper_ws=True)
    assert not bad['websocket_paper_eligible']
    assert is_analysis_only({**snap,'data_quality':bad})


@pytest.mark.asyncio
async def test_paper_ws_warmup_skips_complete_observed_bars_but_recovers_true_gap(monkeypatch):
    import angel_service as mod
    from completed_cache import missing_confirmation_window
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    svc=AngelService();svc.stream.enabled=False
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
    assert await svc.warmup_historical('NIFTY')=={}
    fetch.assert_not_awaited()
    assert missing_confirmation_window(raw['1m'],now,'ONE_MINUTE',get_session_bounds,allow_observed=True)['slots']==set()
    missing=raw['1m'].pop(-2)['time']
    assert missing_confirmation_window(raw['1m'],now,'ONE_MINUTE',get_session_bounds,allow_observed=True)['slots']=={missing}
    assert '1m' in await svc.warmup_historical('NIFTY')
    assert fetch.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize("close_result",["valid","invalid","disconnect"])
async def test_event_based_ws_close_precedes_rest_recovery(monkeypatch,close_result):
    """Before the next exchange tick there is no confirmed gap; no new timer."""
    import angel_service as mod
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    svc=AngelService()
    svc.stream.enabled=svc.stream.connected=True
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    monkeypatch.setattr(svc,'refresh_market_cache',AsyncMock())
    now=datetime(2026,11,30,10,0,3,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    raw=raw_frames(now-timedelta(seconds=2))
    # The 09:59 minute and the containing 09:55 5m / 09:45 15m
    # frames are in the cache's expected horizon, but are not final yet.
    raw['1m'].pop()
    for frame in ('5m','15m'):
        raw[frame].pop()
    keys=svc._market_keys('NIFTY')
    for frame,key in keys.items():
        svc._completed_candles[key]=(now.timestamp(),raw[frame])
    ex,tok,_=svc._market_identity('NIFTY')
    ident=(ex,tok)
    svc.stream.active.add(ident)
    collector=svc.stream.completed_observations
    collector.track(ident)
    start=now.replace(hour=9,minute=59,second=0).timestamp()
    def tick(ts):
        q={'_feed_epoch':ts,'ltp':101.}
        svc.stream.quotes[ident]=q
        collector.ingest(ident,q,get_session_bounds)
    # Full observed WS minute, but no next-minute tick delivered yet.
    for offset in list(range(0,60,5))+[59]:
        tick(start+offset)
    fetch=AsyncMock(return_value={'source':'stale','error_code':'HTTP_403'})
    monkeypatch.setattr(svc,'_fetch_candles_singleflight',fetch)
    assert await svc.warmup_historical('NIFTY')=={}
    fetch.assert_not_awaited()
    assert keys['1m'] not in svc._series_backfill_attempts
    assert svc._nifty_pending_ws_slot('ONE_MINUTE',now)=={int(start)}
    assert svc._nifty_pending_ws_slot('FIVE_MINUTE',now)
    # Valid closure is driven by exchange timestamp, not receipt wall time.
    if close_result=='valid':
        tick(start+60.5)
        result=await svc.warmup_historical('NIFTY')
        assert result=={}
        assert fetch.await_count==0
        final=svc._completed_candles[keys['1m']][1][-1]
        assert final['time']==int(start) and final['provenance']=='websocket_observed'
    else:
        if close_result=='invalid':
            tick(start+63) # collector rejects boundary outside existing quality rules
        else:
            svc.stream.connected=False
        result=await svc.warmup_historical('NIFTY')
        assert '1m' in result
        assert fetch.await_count==1


@pytest.mark.asyncio
async def test_fresh_ws_completion_during_auth_cancels_exact_rest(monkeypatch):
    import angel_service as mod
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    svc=AngelService(); svc.quota.storage=None; svc.stream.enabled=False
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    svc._jwt_token='test-only'
    svc._token_expiry_epoch=mod.time.time()+1000
    now=datetime(2026,11,30,10,0,5,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    rows=raw_frames(now-timedelta(seconds=2))['1m']
    key=svc._market_keys('NIFTY')['1m']
    svc._completed_candles[key]=(now.timestamp(),rows[:-1])
    ex,tok,_=svc._market_identity('NIFTY')
    async def auth():
        svc.stream.completed_observations.closed[(ex,tok)]=[{**rows[-1],'provenance':'websocket_observed'}]
        return True
    monkeypatch.setattr(svc,'authenticate',auth)
    post=AsyncMock(side_effect=AssertionError('No historical REST after WS merge'))
    monkeypatch.setattr(svc,'_broker_post',post)
    result=await svc._fetch_candles_singleflight('NIFTY',{'exchange':ex,'token':tok},'1m','ONE_MINUTE','5d',key,None)
    assert result['source']=='cached'
    assert len(result['candles'])==200
    assert result['candles'][-1]['provenance']=='websocket_observed'
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_final_network_preflight_cancels_during_quota_wait(monkeypatch):
    import angel_service as mod
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    svc=AngelService(); svc.quota.storage=None; svc.stream.enabled=False
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    svc._jwt_token='test-only'
    svc._token_expiry_epoch=mod.time.time()+1000
    monkeypatch.setattr(svc,'authenticate',AsyncMock(return_value=True))
    now=datetime(2026,11,30,10,0,5,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    rows=raw_frames(now-timedelta(seconds=2))['1m']
    key=svc._market_keys('NIFTY')['1m']
    svc._completed_candles[key]=(now.timestamp(),rows[:-1])
    ex,tok,_=svc._market_identity('NIFTY')
    async def acquire(*args,**kwargs):
        svc.stream.completed_observations.closed[(ex,tok)]=[{**rows[-1],'provenance':'websocket_observed'}]
    monkeypatch.setattr(svc.quota,'acquire',acquire)
    from types import SimpleNamespace
    http=AsyncMock(side_effect=AssertionError('No HTTP request after WS confirmation'))
    monkeypatch.setattr(svc,'get_http_client',AsyncMock(return_value=SimpleNamespace(post=http)))
    result=await svc._fetch_candles_singleflight('NIFTY',{'exchange':ex,'token':tok},'1m','ONE_MINUTE','5d',key,None)
    assert result['source']=='cached'
    assert len(result['candles'])==200
    http.assert_not_awaited()


def test_pending_slot_does_not_hide_older_confirmed_gap():
    from completed_cache import missing_confirmation_window
    now=datetime(2026,11,30,10,0,3,tzinfo=IST)
    rows=raw_frames(now-timedelta(seconds=2))['1m']
    old_gap=rows[-5]['time']
    pending=rows[-1]['time']
    plan=missing_confirmation_window([r for r in rows if r['time'] not in (old_gap,pending)],
                                    now,'ONE_MINUTE',get_session_bounds,
                                    allow_observed=True,deferred_slots={pending})
    assert plan['slots']=={old_gap}


@pytest.mark.asyncio
@pytest.mark.parametrize('denied',[False,True])
async def test_nifty_repairs_minute_constituents_before_dependent_5m(monkeypatch,denied):
    """Reproduce restart gaps: oldest-attempt 5m must not precede eligible 1m."""
    import angel_service as mod
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',True)
    svc=AngelService(); svc.stream.enabled=False
    monkeypatch.setattr(svc,'is_configured',lambda: True)
    now=datetime(2026,11,30,14,15,5,tzinfo=IST)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    raw=raw_frames(now-timedelta(seconds=2))
    keys=svc._market_keys('NIFTY')
    for frame,key in keys.items():
        series=raw[frame]
        if frame=='1m': series=series[:-3]+series[-1:]
        if frame=='5m': series=series[:-1]
        svc._completed_candles[key]=(now.timestamp(),series)
    # As in the live incident, 1m previously attempted and 5m not attempted.
    svc._series_backfill_attempts[keys['1m']]=mod.time.time()-181
    async def refresh(*args,**kwargs):
        svc._merge_observed_market_frames('NIFTY',None,now)
    monkeypatch.setattr(svc,'refresh_market_cache',refresh)
    async def fetch(symbol,spec,frame,interval,period,key,contract):
        assert frame=='1m', 'A higher-frame REST call would duplicate minute recovery'
        if denied:
            return {'source':'stale','error_code':'HTTP_403'}
        svc._completed_candles[key]=(now.timestamp(),raw['1m'])
        return {'source':'live','candles':raw['1m']}
    mocked=AsyncMock(side_effect=fetch)
    monkeypatch.setattr(svc,'_fetch_candles_singleflight',mocked)
    result=await svc.warmup_historical('NIFTY')
    assert list(result)==['1m'] and mocked.await_count==1
    assert keys['5m'] not in svc._series_backfill_attempts
    if not denied:
        assert svc._completed_candles[keys['5m']][1][-1]['time']==raw['5m'][-1]['time']
        assert svc._completed_candles[keys['5m']][1][-1]['provenance']=='aggregated_rest'
