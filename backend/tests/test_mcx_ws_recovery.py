"""MCX exact-future WS-first recovery regressions. No live network or database."""
import json
from datetime import datetime, timedelta, time
from unittest.mock import AsyncMock, Mock
import pytest
from angel_service import AngelService
from completed_cache import IST, FRAME_INTERVALS, missing_confirmation_window
from config import settings
from mcx_market import CommodityContract, historical_mcx_bounds, configured_mcx_bounds
from quant_engine import expected_starts
from analysis_readiness import is_analysis_only

NOW=datetime(2026,11,30,14,15,5,tzinfo=IST)
FUT=CommodityContract('CRUDEOIL','2026-12-18',0,'FUT','MCX','567','CRUDEOIL18DEC26FUT',100,.1)
OTHER=CommodityContract('CRUDEOIL','2027-01-19',0,'FUT','MCX','568','CRUDEOIL19JAN27FUT',100,.1)

def frames(now=NOW):
    return {f:[dict(time=int(datetime.combine(t,time(0),IST).timestamp()) if f=='1d' else t,
                    open=100.,high=101.,low=99.,close=100.,volume=10.)
                for t in expected_starts(now-timedelta(seconds=2),f,historical_mcx_bounds,200)]
            for f in FRAME_INTERVALS}

@pytest.fixture
def service(monkeypatch):
    import angel_service as mod
    import completed_cache
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',True)
    monkeypatch.setattr(settings,'V6_AUTO_EXECUTION_ENABLED',True)
    monkeypatch.setattr(settings,'MCX_AUTO_EXECUTION_ENABLED',False)
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return NOW if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(mod,'datetime',Frozen)
    svc=AngelService()
    svc.quota.storage=None  # isolate durable broker mock from real DB
    svc.stream.enabled=False
    monkeypatch.setattr(svc,'is_configured',lambda:True)
    monkeypatch.setattr(svc,'authenticate',AsyncMock(return_value=True))
    monkeypatch.setattr(completed_cache,'load_series',AsyncMock(return_value=None))
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock())
    svc._jwt_token='test-only'
    svc._series_restored.update(svc._market_keys('CRUDEOIL',FUT).values())
    return svc

def test_mcx_gap_horizon_does_not_assume_listing_and_observed_is_not_missing():
    rows=frames()['15m']
    # Earliest broker evidence begins at index 80. Recover only real interior
    # gap; no repeated pre-listing 0:80 or disjoint ranges across valid bars.
    recent=[r.copy() for r in rows[80:] if r['time'] != rows[150]['time']]
    recent[-1]['provenance']='aggregated_websocket'
    plan=missing_confirmation_window(recent,NOW,'FIFTEEN_MINUTE',historical_mcx_bounds,
                                     known_history_only=True,allow_observed=True)
    assert not plan['seed'] and plan['slots']=={rows[150]['time']}
    recovered=recent+[rows[150]]
    assert not missing_confirmation_window(recovered,NOW,'FIFTEEN_MINUTE',historical_mcx_bounds,
                         known_history_only=True,allow_observed=True)['slots']
    cold=missing_confirmation_window([],NOW,'FIFTEEN_MINUTE',historical_mcx_bounds,
                                     known_history_only=True,allow_observed=True)
    assert cold['seed'] and 0<len(cold['slots'])<=200
    assert cold['to']<=NOW

@pytest.mark.asyncio
async def test_mcx_canonical_warmup_uses_ws_without_rest_and_verified_paper_quality(service,monkeypatch):
    raw=frames()
    for f,key in service._market_keys('CRUDEOIL',FUT).items():
        rows=raw[f]
        rows[-1]['provenance']='websocket_observed' if f=='1m' else 'aggregated_websocket'
        service._completed_candles[key]=(NOW.timestamp(),rows)
    post=AsyncMock(side_effect=AssertionError('No REST for complete WS observations'))
    monkeypatch.setattr(service,'_broker_post',post)
    assert await service.warmup_historical('CRUDEOIL',FUT)=={}
    service.authenticate.assert_not_awaited();post.assert_not_awaited()
    quality=service.analysis_readiness('CRUDEOIL',FUT)
    assert quality['status']=='FULL' and quality['websocket_paper_eligible']
    assert not is_analysis_only({'data_quality':quality})
    monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',False)
    quality=service.analysis_readiness('CRUDEOIL',FUT)
    assert quality['websocket_research_only'] and not quality['websocket_paper_eligible']
    assert is_analysis_only({'data_quality':quality})
    assert not settings.MCX_AUTO_EXECUTION_ENABLED

@pytest.mark.asyncio
@pytest.mark.parametrize('empty',[False,True])
async def test_mcx_warmup_exact_missing_gap_preserves_confirmed_neighbor(service,monkeypatch,empty):
    raw=frames()
    for f,key in service._market_keys('CRUDEOIL',FUT).items():
        rows=raw[f]
        if f=='15m':
            rows=[r for i,r in enumerate(rows) if i!=196]
        service._completed_candles[key]=(NOW.timestamp(),rows)
    # Other frames can reconstruct 15m from 5m; isolate broker entry by removing
    # the corresponding lower-minute data too, but don't request it this cycle.
    from completed_cache import MINUTES
    gap=raw['15m'][196]['time']; gap_end=gap+15*60
    keys=service._market_keys('CRUDEOIL',FUT)
    for f in ('1m','5m'):
        key=keys[f]
        service._completed_candles[key]=(NOW.timestamp(),[r for r in raw[f] if not gap<=r['time']<gap_end])
        service._series_backfill_attempts[key]=__import__('time').time()
    class Reply:
        status_code=200
        headers={'content-type':'application/json'}
        def json(self):
            return {'status':True,'data':[] if empty else [
                [datetime.fromtimestamp(raw['15m'][i]['time'],IST).isoformat(),110,111,109,110,20] for i in (196,197)]}
    post=AsyncMock(return_value=Reply())
    monkeypatch.setattr(service,'_broker_post',post)
    out=await service.warmup_historical('CRUDEOIL',FUT)
    assert '15m' in out and post.await_count==1
    payload=post.call_args.kwargs['json']
    assert payload['exchange']=='MCX' and payload['symboltoken']==FUT.token
    assert payload['fromdate']==datetime.fromtimestamp(gap,IST).strftime('%Y-%m-%d %H:%M')
    indexed={r['time']:r for r in service._completed_candles[keys['15m']][1]}
    assert indexed[raw['15m'][197]['time']]==raw['15m'][197]
    assert (gap in indexed) is not empty
    assert not service._completed_candles.get(service._market_keys('CRUDEOIL',OTHER)['15m'])

@pytest.mark.asyncio
async def test_mcx_shutdown_saves_known_dirty_exact_future_without_network(service,monkeypatch):
    import completed_cache
    key=service._market_keys('CRUDEOIL',FUT)['1m']
    service._mcx_active_futures[(FUT.token,FUT.symbol,FUT.expiry)]=(NOW.timestamp(),FUT)
    service._completed_candles[key]=(NOW.timestamp(),frames()['1m'][-1:])
    service._series_dirty.add(key)
    service._series_persisted[key]=NOW.timestamp()
    monkeypatch.setattr(service.stream,'watch',Mock(side_effect=AssertionError('No new stream subscription')))
    monkeypatch.setattr(service,'_broker_post',AsyncMock(side_effect=AssertionError('No shutdown REST')))
    await service.checkpoint_mcx_before_shutdown()
    assert any(c.args[0]==key for c in completed_cache.save_series.await_args_list)
    assert key not in service._series_dirty
    service.authenticate.assert_not_awaited()
    completed_cache.load_series.assert_not_awaited()

@pytest.mark.asyncio
async def test_mcx_subscription_uses_snapquote_exchange_5_and_calendar(service,monkeypatch):
    socket=Mock();socket.send=AsyncMock()
    await service.stream._subscription(socket,{('MCX',FUT.token)},1)
    payload=json.loads(socket.send.call_args.args[0])
    assert payload['params']=={'mode':3,'tokenList':[{'exchangeType':5,'tokens':[FUT.token]}]}
    assert service.stream._market_session_open(NOW.replace(hour=20))
    # Main imports the isolated SQLite test DB; do not mark that import as production.
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',False)
    from main import _mcx_history_backfill_window
    start=NOW.replace(hour=8,minute=30)
    assert _mcx_history_backfill_window(start,configured_mcx_bounds(start))
    holiday=NOW+timedelta(days=6)
    assert not _mcx_history_backfill_window(holiday,configured_mcx_bounds(holiday))



@pytest.mark.asyncio
async def test_mcx_debate_entrypoint_preserves_ws_provenance_and_blocks_unverified_candidate(service,monkeypatch):
    import angel_service
    import mcx_ai
    import scrip_master
    from mcx_market import _empty_mcx_ledger
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return NOW if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(mcx_ai,'datetime',Frozen)
    monkeypatch.setattr(angel_service,'angel_service',service)
    opt=CommodityContract('CRUDEOIL','2026-12-16',100,'CE','MCX','123','CRUDEOIL16DEC26100CE',100,.1)
    monkeypatch.setattr(settings,'MCX_OPTION_FUTURE_MAP',json.dumps({opt.expiry:FUT.symbol}))
    monkeypatch.setattr(scrip_master.scrip_master,'mcx_contracts',lambda:[FUT,opt])
    monkeypatch.setattr(service,'ensure_contracts',AsyncMock(return_value=True))
    q={'ltp':100,'depth':{'buy':[{'price':99.9}],'sell':[{'price':100}]},'exchFeedTime':NOW.isoformat()}
    quotes=AsyncMock(return_value={FUT.token:q,opt.token:q})
    monkeypatch.setattr(service,'get_token_quotes',quotes)
    monkeypatch.setattr(service,'_quote_is_current',lambda *_:True)
    monkeypatch.setattr(mcx_ai,'read',AsyncMock(return_value=_empty_mcx_ledger()))
    raw=frames()
    for f,key in service._market_keys('CRUDEOIL',FUT).items():
        rows=raw[f]
        rows[-1]['provenance']='websocket_observed' if f=='1m' else 'aggregated_websocket'
        service._completed_candles[key]=(NOW.timestamp(),rows)
    async def agent(role,context,memory):
        if role=='Judge':
            return {'verdict':'BUY CE','confidence':9,'recommended_strike':100,'entry_price':100,'stop_loss':90,'target':130,'reasoning':'test'}
        return {'confidence':8,'thesis':'test','arguments':['test']}
    result=await mcx_ai.build_debate(1,FUT.symbol,opt.expiry,agent=agent)
    snapshot=result['market_snapshot']
    assert snapshot['candle_provenance']=='mixed_observed_websocket'
    assert snapshot['data_quality']['websocket_paper_eligible'] is True
    assert snapshot['option_mapping_verified'] and not result['auto_execution_enabled']
    # Old/malformed mixed snapshot cannot bypass provenance gate at execution.
    snapshot['data_quality']['websocket_paper_eligible']=False
    before=quotes.await_count
    with pytest.raises(ValueError,match='WebSocket evidence'):
        await mcx_ai.execution_candidate(result,1)
    assert quotes.await_count==before


@pytest.mark.asyncio
async def test_mcx_rejection_honors_shared_broker_cooldown(service,monkeypatch):
    rows=frames()['15m'][:-1]
    key=service._market_keys('CRUDEOIL',FUT)['15m']
    service._completed_candles[key]=(NOW.timestamp(),rows)
    class Rejected:
        status_code=403
        headers={'Retry-After':'120','content-type':'application/json'}
    post=AsyncMock(return_value=Rejected())
    monkeypatch.setattr(service,'_broker_post',post)
    args=('CRUDEOIL',{'exchange':'MCX','token':FUT.token},'15m','FIFTEEN_MINUTE','15d',key,FUT)
    first=await service._fetch_candles_singleflight(*args)
    assert first['error_code']=='HTTP_403'
    second=await service._fetch_candles_singleflight(*args)
    assert second['error_code']=='BROKER_FORBIDDEN_COOLDOWN'
    assert post.await_count==1
    assert service._completed_candles[key][1]==rows

@pytest.mark.asyncio
@pytest.mark.parametrize('close_result',['valid','invalid','disconnect'])
async def test_mcx_waits_for_exact_ws_completion_before_rest(service,monkeypatch,close_result):
    raw=frames()
    keys=service._market_keys('CRUDEOIL',FUT)
    for f in ('1m','5m','15m'):
        raw[f].pop()
    for f,key in keys.items():
        service._completed_candles[key]=(NOW.timestamp(),raw[f])
    service.stream.enabled=service.stream.connected=True
    monkeypatch.setattr(service,'refresh_market_cache',AsyncMock())
    identity=('MCX',FUT.token)
    service.stream.active.add(identity)
    collector=service.stream.completed_observations
    collector.track(identity)
    start=NOW.replace(minute=14,second=0).timestamp()
    def tick(ts):
        q={'_feed_epoch':ts,'ltp':101.,'tradeVolume':100+int(ts-start)}
        service.stream.quotes[identity]=q
        collector.ingest(identity,q,historical_mcx_bounds)
    tick(start-1)  # exact pre-boundary cumulative volume baseline is required by MCX
    for offset in list(range(0,60,5))+[59]:
        tick(start+offset)
    fetch=AsyncMock(return_value={'source':'stale','error_code':'HTTP_403'})
    monkeypatch.setattr(service,'_fetch_candles_singleflight',fetch)
    assert await service.warmup_historical('CRUDEOIL',FUT)=={}
    fetch.assert_not_awaited()
    assert not service._series_backfill_attempts
    if close_result=='valid':
        tick(start+60)
        assert await service.warmup_historical('CRUDEOIL',FUT)=={}
        fetch.assert_not_awaited()
        assert service._completed_candles[keys['1m']][1][-1]['time']==start
    else:
        if close_result=='invalid':
            collector.partial[identity]['good']=False
            tick(start+60)
        else:
            service.stream.connected=False
        assert '1m' in await service.warmup_historical('CRUDEOIL',FUT)
        assert fetch.await_count==1
        assert fetch.call_args.args[2]=='1m'

@pytest.mark.asyncio
async def test_mcx_pre_send_recheck_avoids_rest_after_ws_merges(service,monkeypatch):
    raw=frames()
    keys=service._market_keys('CRUDEOIL',FUT)
    needed=raw['1m'][-1]
    for f,key in keys.items():
        service._completed_candles[key]=(NOW.timestamp(),raw[f][:-1] if f=='1m' else raw[f])
    # Simulate the feed finalized after the first plan and while auth awaited.
    async def auth():
        service.stream.completed_observations.closed[('MCX',FUT.token)]=[{**needed,'provenance':'websocket_observed'}]
        return True
    monkeypatch.setattr(service,'authenticate',AsyncMock(side_effect=auth))
    post=AsyncMock(side_effect=AssertionError('WS resolved exact candle before REST'))
    monkeypatch.setattr(service,'_broker_post',post)
    result=await service._fetch_candles_singleflight('CRUDEOIL',{'exchange':'MCX','token':FUT.token},
                                                  '1m','ONE_MINUTE','5d',keys['1m'],FUT)
    post.assert_not_awaited()
    assert result['source']=='cached'
    assert result['candles'][-1]['time']==needed['time']

@pytest.mark.asyncio
async def test_mcx_rebuilds_higher_frames_after_single_exact_minute(service,monkeypatch):
    raw=frames()
    keys=service._market_keys('CRUDEOIL',FUT)
    needed=raw['1m'][-1]
    for f,key in keys.items():
        service._completed_candles[key]=(NOW.timestamp(),raw[f][:-1] if f in ('1m','5m','15m') else raw[f])
    # 5m / 15m older requests would be chosen first with no minute preference.
    import time
    service._series_backfill_attempts[keys['1m']]=time.time()-1000
    class Reply:
        status_code=200
        headers={'content-type':'application/json'}
        def json(self):
            return {'status':True,'data':[[datetime.fromtimestamp(needed['time'],IST).isoformat(),110,111,109,110,20]]}
    post=AsyncMock(return_value=Reply())
    monkeypatch.setattr(service,'_broker_post',post)
    out=await service.warmup_historical('CRUDEOIL',FUT)
    assert list(out)==['1m'] and post.await_count==1
    assert post.call_args.kwargs['json']['interval']=='ONE_MINUTE'
    for f in ('5m','15m'):
        assert service._completed_candles[keys[f]][1][-1]['time']==raw[f][-1]['time']
