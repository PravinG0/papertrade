"""Offline tests of the real shared cache code. No broker, LLM or database connection."""
from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest

from completed_cache import IST, aggregate_candles, completed, merge_series, FRAME_INTERVALS
from stream_candles import StreamCandles
from quant_engine import expected_starts, candle_diagnostics, validated_bars
from session_calendar import nse_holidays, session_bounds
from angel_service import AngelService
from config import settings, get_session_bounds

START = datetime(2026, 11, 30, 9, 15, tzinfo=IST)
KEY = ('NSE', '26000')

def bounds(day):
    return session_bounds(day, nse_holidays())

def bar(t, p=100, **kwargs):
    return {'time': int(t.timestamp()) if isinstance(t, datetime) else int(t),
            'open': p, 'high': p + 1, 'low': p - 1, 'close': p, 'volume': 5, **kwargs}

def quote(ts, p=100, volume=100):
    return {'_feed_epoch': (START+timedelta(seconds=ts)).timestamp(), 'ltp': p, 'tradeVolume': volume}

def complete_minute(stream, key=KEY):
    for sec in (0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 59, 60):
        stream.ingest(key, quote(sec, 100+sec, 100+sec), bounds)

def test_observed_minute_needs_boundary_ticks_and_is_labelled():
    stream=StreamCandles(); stream.track(KEY)
    for sec in (0,5,10,15,20,25,30,35,40,45,50,55,59):
        stream.ingest(KEY,quote(sec,100+sec),bounds)
    assert not stream.rows(KEY)
    stream.ingest(KEY,quote(60,99),bounds)
    row,=stream.rows(KEY)
    assert row['provenance']=='websocket_observed'
    assert (row['open'],row['high'],row['low'],row['close'],row['volume'])==(100,159,100,159,0)

@pytest.mark.parametrize('times',[(5,10,20,30,40,50,59,60),(0,10,20,40,50,59,60),(0,10,20,30,40,50,55,60),(0,10,20,30,40,50,59,64)])
def test_rejects_late_start_gaps_and_unobserved_boundaries(times):
    s=StreamCandles(); s.track(KEY)
    for sec in times: s.ingest(KEY,quote(sec),bounds)
    assert not s.rows(KEY)

def test_disconnect_discards_partial_but_keeps_finished_observations():
    s=StreamCandles();s.track(KEY);complete_minute(s)
    s.reset()
    for sec in (65,70,75,80,85,90,95,100,105,110,115,119,120):s.ingest(KEY,quote(sec),bounds)
    assert len(s.rows(KEY))==1

def test_duplicate_or_out_of_order_tick_cannot_change_past_bar():
    s=StreamCandles();s.track(KEY);complete_minute(s)
    before=s.rows(KEY)
    s.ingest(KEY,quote(10,9000),bounds)
    assert s.rows(KEY)==before

def test_mcx_cumulative_volume_baseline_required_and_reset_rejects():
    key=('MCX','123'); s=StreamCandles();s.track(key)
    complete_minute(s,key)
    assert not s.rows(key)  # No volume baseline before first observed minute.
    for sec in (65,70,75,80,85,90,95,100,105,110,115,119,120):
        s.ingest(key,quote(sec,100,100+sec),bounds)
    assert len(s.rows(key))==1 and s.rows(key)[0]['volume']==60
    for sec in (125,130,135,140,145,150,155,160,165,170,175,179,180):
        s.ingest(key,quote(sec,100,sec),bounds)  # cumulative reset
    assert len(s.rows(key))==1

def test_complete_lower_bars_aggregate_without_fabrication():
    rows=[bar(START+timedelta(minutes=i),100+i) for i in range(15)]
    five=aggregate_candles(rows,5,bounds,source_minutes=1)
    assert len(five)==3 and five[0]['volume']==25 and five[0]['close']==104
    assert len(aggregate_candles(five,15,bounds))==1
    assert len(aggregate_candles(rows[:3]+rows[4:],5,bounds,source_minutes=1))==2
    assert not aggregate_candles(five[1:],15,bounds)

def test_aggregate_daily_requires_entire_session_and_provenance():
    five=[bar(START+timedelta(minutes=5*i)) for i in range(75)]
    five[-1]['provenance']='websocket_observed'
    assert not aggregate_candles(five[:-1],1440,bounds)
    day,=aggregate_candles(five,1440,bounds)
    assert day['provenance']=='aggregated_websocket'
    assert not completed([day],START+timedelta(hours=6),'ONE_DAY',bounds)
    assert completed([day],START.replace(hour=15,minute=30,second=2),'ONE_DAY',bounds)

def test_native_rest_overrides_stream_and_daily_dedup_by_date():
    stream=bar(START,100,provenance='websocket_observed')
    native=bar(START,101)
    assert merge_series([native],[stream],'ONE_MINUTE')==[native]
    assert merge_series([stream],[native],'ONE_MINUTE')==[native]
    midnight=bar(START.replace(hour=0,minute=0),102)
    assert merge_series([bar(START,100,provenance='aggregated_rest')],[midnight],'ONE_DAY')==[midnight]

def test_incremental_merge_preserves_15m_warmup_capacity():
    rows=[bar(START-timedelta(minutes=5*(700-i))) for i in range(700)]
    merged=AngelService._merge_candles(rows,[bar(START)],angel_interval='FIVE_MINUTE')
    assert len(merged)==701
    assert len(merge_series(rows,[bar(START)],'FIVE_MINUTE'))==701

def test_holiday_and_weekend_daily_continuity():
    now=START+timedelta(hours=3)
    days=expected_starts(now,'1d',bounds,80)
    assert days[-1]==date(2026,11,27) and date(2026,11,24) not in days
    rows=[bar(datetime.combine(day,time(0),IST)) for day in days]
    assert len(validated_bars(rows,now,'1d',bounds))==80
    diagnostics=candle_diagnostics(rows[:-1],now,'1d',bounds)
    assert diagnostics['status']=='STALE DATA' and diagnostics['coverage']==79

def test_readiness_reports_nonzero_tail_on_failure():
    now=START+timedelta(hours=3)
    keys=expected_starts(now,'5m',bounds,25)
    d=candle_diagnostics([bar(k) for k in keys],now,'5m',bounds)
    assert d['consecutive']==25 and d['coverage']==25 and d['status']=='INSUFFICIENT HISTORY'

@pytest.mark.asyncio
async def test_cache_only_cloud_read_and_warmup_no_rest_when_ready(monkeypatch):
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'V6_AUTO_EXECUTION_ENABLED',False)
    svc=AngelService()
    svc.api_key=svc.client_code=svc.pin=svc.totp_secret='test-only'
    svc.stream.enabled=False
    svc._fetch_candles_singleflight=AsyncMock(side_effect=AssertionError('Unexpected historical REST call'))
    # Avoid any real DB: mark series restored; fake persistence to memory.
    import completed_cache
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock())
    now=datetime.now(IST)-timedelta(seconds=2)
    for f,key in svc._market_keys('NIFTY').items():
        stamps=expected_starts(now,f,get_session_bounds,200)
        rows=[bar(datetime.combine(t,time(0),IST) if f=='1d' else t) for t in stamps]
        svc._completed_candles[key]=(now.timestamp(),rows)
        svc._series_restored.add(key)
    frames=await svc.ready_market_frames('NIFTY')
    assert all(len(rows)>=50 for rows in frames.values())
    chart=await svc.get_candles_with_meta('NIFTY','5m','5d')
    assert chart['source']=='cached' and chart['candles']
    assert all(r['status']=='READY' for r in svc.historical_readiness())
    assert await svc.warmup_historical()=={}
    svc._fetch_candles_singleflight.assert_not_awaited()

@pytest.mark.asyncio
async def test_cold_debate_fails_fast_without_broker_or_database(monkeypatch):
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    svc=AngelService();svc.stream.enabled=False
    svc._fetch_candles_singleflight=AsyncMock(side_effect=AssertionError('Unexpected broker access'))
    import completed_cache
    mock_load=AsyncMock(side_effect=AssertionError('Unexpected database load'))
    monkeypatch.setattr(completed_cache,'load_series',mock_load)
    with pytest.raises(ValueError,match='1m: only 0'):
        await svc.ready_market_frames('NIFTY')
    svc._fetch_candles_singleflight.assert_not_awaited();mock_load.assert_not_awaited()

@pytest.mark.asyncio
async def test_restore_legacy_cache_without_fetch(monkeypatch):
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    svc=AngelService();svc.stream.enabled=False
    now=datetime.now(IST)-timedelta(seconds=2)
    from completed_cache import FRAME_SPANS
    saved={}
    for f,key in svc._market_keys('NIFTY').items():
        rows=[bar(datetime.combine(t,time(0),IST) if f=='1d' else t) for t in expected_starts(now,f,get_session_bounds,200)]
        saved[key]={'rows':rows,'fetched':now.timestamp()+2}
    import completed_cache
    monkeypatch.setattr(completed_cache,'load_series',AsyncMock(side_effect=lambda key:saved.get(key)))
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock())
    await svc.refresh_market_cache('NIFTY')
    assert all(len(rows)>=50 for rows in (await svc.ready_market_frames('NIFTY')).values())

@pytest.mark.asyncio
async def test_stream_observations_research_only_even_with_auto_capability(monkeypatch):
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',False)
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    monkeypatch.setattr(settings,'V6_AUTO_EXECUTION_ENABLED',False)
    monkeypatch.setattr(settings,'MCX_AUTO_EXECUTION_ENABLED',False)
    monkeypatch.setattr(settings,'NSE_SHADOW_ENABLED',False)
    monkeypatch.setattr(settings,'MCX_SHADOW_ENABLED',False)
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    svc=AngelService(); svc.stream.enabled=False
    now=datetime.now(IST)-timedelta(seconds=2)
    keys=svc._market_keys('NIFTY'); ex,tok,_=svc._market_identity('NIFTY')
    minute=expected_starts(now,'1m',get_session_bounds,1)[0]
    observed=bar(minute,provenance='websocket_observed')
    svc.stream.completed_observations.closed[(ex,tok)]=[observed]
    await svc.refresh_market_cache('NIFTY',restore=False,persist=False)
    assert svc._analysis_rows('NIFTY')['1m']==[observed]
    monkeypatch.setattr(settings,'V6_AUTO_EXECUTION_ENABLED',True)
    assert svc._analysis_rows('NIFTY')['1m']==[observed]
    assert svc._analysis_rows('NIFTY',execution_only=True)['1m']==[]
    assert svc._completed_candles[keys['1m']][1]==[observed]  # stored history isn't deleted

def test_mcx_future_series_do_not_mix_contracts_or_nse():
    from mcx_market import CommodityContract
    svc=AngelService()
    one=CommodityContract('CRUDEOIL','2026-12-20',0,'FUT','MCX','567','CRUDEOIL20DEC26FUT',100,.1)
    two=CommodityContract('CRUDEOIL','2027-01-20',0,'FUT','MCX','568','CRUDEOIL20JAN27FUT',100,.1)
    a=svc._market_keys('CRUDEOIL',one);b=svc._market_keys('CRUDEOIL',two)
    assert set(a.values()).isdisjoint(b.values())
    assert all(svc._canonical_key(k) for k in a.values())
    assert set(a.values()).isdisjoint(svc._market_keys('NIFTY').values())

def test_series_storage_key_fits_postgres_schema():
    from completed_cache import series_storage_key
    a='MCX_123456_ONE_MINUTE_5d_CRUDEOIL20DEC26FUT_2026-12-20'
    b=a.replace('123456','123457')
    assert len(series_storage_key(a))<=64
    assert series_storage_key(a)!=series_storage_key(b)
    assert series_storage_key(a)==series_storage_key(a)

@pytest.mark.asyncio
async def test_stream_cache_does_not_hold_lock_during_persistence(monkeypatch):
    import asyncio
    import completed_cache
    service = AngelService()
    keys = service._market_keys('NIFTY')
    service._series_restored.update(keys.values())
    key=keys['1m']
    service._completed_candles[key]=(START.timestamp(), [bar(START)])
    service._series_dirty.add(key)
    started=asyncio.Event()
    release=asyncio.Event()
    async def slow_save(*args,**kwargs):
        started.set()
        await release.wait()
    monkeypatch.setattr(completed_cache,'save_series',slow_save)
    task=asyncio.create_task(service.refresh_market_cache('NIFTY',restore=True,persist=True))
    try:
        await asyncio.wait_for(started.wait(),1)
        assert not service._series_lock.locked()
        previous=service._completed_candles[key]
        # Simulate a newer in-memory merge while persistence is in flight.
        service._completed_candles[key]=(previous[0]+1, previous[1]+[bar(START+timedelta(minutes=1))])
        service._series_dirty.add(key)
    finally:
        release.set()
        await task
    assert key in service._series_dirty and key not in service._series_saving


def test_gap_diagnostics_and_readiness_states(monkeypatch):
    from quant_engine import candle_diagnostics, expected_starts
    from angel_service import AngelService
    import angel_service as as_mod
    from config import get_session_bounds

    now = datetime(2026, 11, 30, 14, 15, 2, tzinfo=IST)
    real_dt = as_mod.datetime
    class FrozenDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(as_mod, 'datetime', FrozenDT)
    expected = expected_starts(now, '1m', get_session_bounds, 200)
    # Simulate 2 missing candles at -3 and -4 (leaving 2 consecutive at the tail, coverage 198/200)
    gap_rows = [
        {'time': t, 'open': 25000.0, 'high': 25005.0, 'low': 24995.0, 'close': 25002.0, 'volume': 0.0}
        for i, t in enumerate(expected) if i not in (196, 197)
    ]
    diag = candle_diagnostics(gap_rows, now, '1m', get_session_bounds)
    assert diag['status'] == 'INSUFFICIENT HISTORY'
    assert diag['consecutive'] == 2
    assert diag['coverage'] == 198
    assert diag['missing'] == 2
    assert len(diag['missing_timestamps']) == 2

    # Invalid OHLC candle at index 197 -> flagged in invalid_timestamps
    bad_rows = list(gap_rows) + [
        {'time': expected[197], 'open': 25000.0, 'high': 24990.0, 'low': 25010.0, 'close': 25002.0, 'volume': 0.0}
    ]
    bad_diag = candle_diagnostics(bad_rows, now, '1m', get_session_bounds)
    assert len(bad_diag['invalid_timestamps']) == 1

    svc = AngelService()
    key_1m = 'NSE_99926000_ONE_MINUTE_5d'
    svc._completed_candles[key_1m] = (now.timestamp(), gap_rows)
    row = next(r for r in svc.historical_readiness('NIFTY') if r['timeframe'] == '1m')
    assert row['status'] in ('MISSING RECENT CANDLE', 'STALE DATA', 'INSUFFICIENT HISTORY')
    assert row['missing'] == 2
    assert len(row['missing_timestamps']) == 2

    svc._completed_candles[key_1m] = (now.timestamp(), bad_rows)
    bad_row = next(r for r in svc.historical_readiness('NIFTY') if r['timeframe'] == '1m')
    assert bad_row['status'] == 'INVALID CANDLE'


@pytest.mark.asyncio
async def test_targeted_gap_recovery_requests_only_missing_window(monkeypatch, caplog):
    from angel_service import AngelService
    from quant_engine import expected_starts
    from config import get_session_bounds

    svc = AngelService()
    monkeypatch.setattr(svc, 'is_configured', lambda: True)
    svc._jwt_token = 'tok'
    now = datetime(2026, 11, 30, 14, 15, 2, tzinfo=IST)
    expected = expected_starts(now, '1m', get_session_bounds, 200)
    gap_rows = [
        {'time': t, 'open': 25000.0, 'high': 25005.0, 'low': 24995.0, 'close': 25002.0, 'volume': 0.0}
        for i, t in enumerate(expected) if i not in (196, 197)
    ]
    key_1m = 'NSE_99926000_ONE_MINUTE_5d'
    svc._completed_candles[key_1m] = (now.timestamp(), gap_rows)
    svc._series_restored.add(key_1m)

    captured_payloads = []

    class FakeResp:
        status_code = 200
        headers = {'content-type': 'application/json'}
        def json(self):
            return {
                'status': True,
                'data': [
                    [datetime.fromtimestamp(expected[i], IST).strftime('%Y-%m-%dT%H:%M:%S+05:30'), 25001, 25006, 24998, 25003, 0]
                    for i in (196, 197, 198, 199)
                ]
            }

    class FakeClient:
        async def post(self, url, json, headers):
            captured_payloads.append(json)
            return FakeResp()

    async def fake_client():
        return FakeClient()

    async def fake_auth():
        return True

    async def fake_post(url, json=None, headers=None, **kwargs):
        return await FakeClient().post(url, json=json, headers=headers)

    async def fake_save(*args, **kwargs):
        return None

    monkeypatch.setattr(svc, 'authenticate', fake_auth)
    monkeypatch.setattr(svc, '_broker_post', fake_post)
    import completed_cache
    monkeypatch.setattr(completed_cache, 'save_series', fake_save)

    # Freeze datetime.now(IST) inside angel_service to our test 'now'
    import angel_service as as_mod
    monkeypatch.setattr(as_mod.settings, 'CLOUD_PRODUCTION', True)
    real_dt = as_mod.datetime
    class FrozenDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(as_mod, 'datetime', FrozenDT)

    with caplog.at_level('INFO', logger='angel_service'):
        meta = await svc._fetch_candles_singleflight('NIFTY', {'exchange': 'NSE', 'token': '99926000'}, '1m', 'ONE_MINUTE', '5d', key_1m, None)
    assert meta['source'] == 'live'
    assert len(captured_payloads) == 1
    from_dt = datetime.strptime(captured_payloads[0]['fromdate'], '%Y-%m-%d %H:%M').replace(tzinfo=IST)
    # Must request targeted recent gap window (~10m before gap), NOT 5 full days
    assert (now - from_dt) < timedelta(hours=1)
    assert len(svc._completed_candles[key_1m][1]) == 200
    assert 'NIFTY_HISTORICAL_REQUEST timeframe=ONE_MINUTE mode=missing_only' in caplog.text
    assert 'target_slots=2 cached_rows=198 http_status=200' in caplog.text
    assert 'received_rows=4 valid_rows=4' in caplog.text
    assert 'accepted_slots=2 new_slots=2 confirmed_existing_slots=0' in caplog.text
    assert 'NIFTY_HISTORICAL_CHECKPOINT' in caplog.text
    assert 'saved_series_rows=200' in caplog.text


@pytest.mark.asyncio
async def test_shutdown_checkpoint_saves_completed_observations_without_rest_or_watch(monkeypatch):
    monkeypatch.setattr(settings,'NIFTY_WS_PAPER_EXECUTION_ENABLED',False)
    import completed_cache
    from unittest.mock import Mock
    monkeypatch.setattr(settings, 'WS_CANDLE_ANALYSIS_ENABLED', True)
    monkeypatch.setattr(settings, 'CLOUD_PRODUCTION', True)
    svc=AngelService()
    svc.stream.enabled=False
    svc._fetch_candles_singleflight=AsyncMock(side_effect=AssertionError('No REST during shutdown'))
    load=AsyncMock(side_effect=AssertionError('No restore during shutdown'))
    save=AsyncMock()
    monkeypatch.setattr(completed_cache,'load_series',load)
    monkeypatch.setattr(completed_cache,'save_series',save)
    now=datetime.now(IST)
    keys=svc._market_keys('NIFTY');ex,tok,_=svc._market_identity('NIFTY')
    minute=expected_starts(now-timedelta(seconds=2),'1m',get_session_bounds,2)[0]
    observed=bar(minute,provenance='websocket_observed')
    svc.stream.completed_observations.closed[(ex,tok)]=[observed]
    svc._series_persisted[keys['1m']]=now.timestamp()
    await svc.refresh_market_cache('NIFTY',restore=False,persist=True)
    save.assert_not_awaited()
    assert keys['1m'] in svc._series_dirty
    # A checkpoint immediately following the previous update cannot be skipped
    # by the 1-second read-side throttle or the 5-minute DB-write throttle.
    watch=Mock(side_effect=AssertionError('Must not reconnect on shutdown'))
    monkeypatch.setattr(svc.stream,'watch',watch)
    await svc.checkpoint_nifty_before_shutdown()
    save.assert_awaited_once()
    assert save.call_args.args[0]==keys['1m']
    assert save.call_args.args[1]==[observed]
    assert keys['1m'] not in svc._series_dirty
    assert svc._analysis_rows('NIFTY',execution_only=True)['1m']==[]
    load.assert_not_awaited();svc._fetch_candles_singleflight.assert_not_awaited();watch.assert_not_called()
    await svc.checkpoint_nifty_before_shutdown()
    save.assert_awaited_once()  # a clean repeat does not write again


@pytest.mark.asyncio
async def test_shutdown_checkpoint_failed_save_keeps_dirty_flag(monkeypatch):
    import completed_cache
    monkeypatch.setattr(settings,'WS_CANDLE_ANALYSIS_ENABLED',True)
    svc=AngelService()
    svc.stream.enabled=False
    key=svc._market_keys('NIFTY')['1m']
    now=datetime.now(IST)
    minute=expected_starts(now-timedelta(seconds=2),'1m',get_session_bounds,2)[0]
    svc._completed_candles[key]=(now.timestamp(),[bar(minute)])
    svc._series_dirty.add(key)
    monkeypatch.setattr(completed_cache,'save_series',AsyncMock(side_effect=RuntimeError('offline')))
    await svc.checkpoint_nifty_before_shutdown()
    assert key in svc._series_dirty and key not in svc._series_saving


def test_mcx_unchanged_volume_and_price_prove_quiet_adjacent_boundary():
    key=('MCX','123'); s=StreamCandles(); s.track(key)
    # Both boundaries are bracketed by actual ordered observations but the
    # first/last quote lands outside the narrow edge. No trade delta there.
    s.ingest(key, quote(57, 101, 1000), bounds)
    for sec in (63, 70, 80, 90, 100, 110, 117):
        s.ingest(key, quote(sec, 101 if sec == 63 else 102,
                            1000 if sec == 63 else 1005), bounds)
    s.ingest(key, quote(123, 102, 1005), bounds)
    row,=s.rows(key)
    assert row['time']==int((START+timedelta(seconds=60)).timestamp())
    assert row['volume']==5 and row['provenance']=='websocket_observed'
    assert (row['open'],row['high'],row['low'],row['close'])==(101,102,101,102)

@pytest.mark.parametrize('changed_price,changed_volume',[(True,False),(False,True),(True,True)])
def test_mcx_ambiguous_boundary_still_missing(changed_price, changed_volume):
    key=('MCX','123'); s=StreamCandles(); s.track(key)
    s.ingest(key, quote(59,100,1000),bounds)
    for sec in (60,65,75,85,95,105,115,117):
        s.ingest(key, quote(sec,100,1000),bounds)
    s.ingest(key, quote(123,101 if changed_price else 100,1001 if changed_volume else 1000),bounds)
    assert not s.rows(key)

def test_mcx_unchanged_quote_does_not_fabricate_missing_entire_minute():
    key=('MCX','123'); s=StreamCandles(); s.track(key)
    s.ingest(key, quote(59,100,1000),bounds)
    s.ingest(key, quote(123,100,1000),bounds)
    s.ingest(key, quote(183,100,1000),bounds)
    assert not s.rows(key)


@pytest.mark.asyncio
async def test_nifty_startup_observes_first_feed_before_history_restore(monkeypatch):
    import broker_stream
    import completed_cache
    monkeypatch.setattr(settings, 'WS_CANDLE_ANALYSIS_ENABLED', True)
    svc = AngelService()
    svc.stream.enabled = False
    ex, tok, _ = svc._market_identity('NIFTY')
    key = (ex, tok)
    # No historical refresh or read has taken place yet. The feed may already
    # be subscribed while the startup warmup loop is asleep.
    assert not svc._series_restored
    assert key in svc.stream.completed_observations.keys
    assert not svc.stream.wanted
    svc.stream.active.add(key)
    svc.stream.connected = True
    monkeypatch.setattr(broker_stream, 'decode_packet', lambda packet: packet)
    monkeypatch.setattr(broker_stream, 'fresh', lambda *args, **kwargs: True)
    for sec in (0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 59, 60):
        assert svc.stream.ingest(dict(quote(sec, 100+sec), exchange=ex,
                                      symbolToken=tok, _sequence=sec))
    row, = svc.stream.completed_observations.rows(key)
    assert row['time'] == int(START.timestamp())
    assert row['open'] == 100 and row['close'] == 159
    assert row['provenance'] == 'websocket_observed'
    mock_load = AsyncMock(return_value=None)
    monkeypatch.setattr(completed_cache, 'load_series', mock_load)
    svc._fetch_candles_singleflight = AsyncMock(side_effect=AssertionError('No REST'))
    await svc.refresh_market_cache('NIFTY', persist=False)
    assert row in svc._market_rows('NIFTY')['1m']
    svc._fetch_candles_singleflight.assert_not_awaited()


def test_nifty_restart_midminute_never_promotes_partial_or_overwrites_history(caplog):
    import logging
    svc = AngelService()
    ex, tok, _ = svc._market_identity('NIFTY')
    key = (ex, tok)
    stream = svc.stream.completed_observations
    complete_minute(stream, key)
    # A transport reset during the next minute discards it. An incoming
    # post-reset feed cannot establish the missing opening boundary.
    stream.ingest(key, quote(65), bounds)
    with caplog.at_level(logging.INFO):
        stream.reset()
        for sec in (75, 80, 85, 90, 95, 100, 105, 110, 115, 119, 120):
            stream.ingest(key, quote(sec), bounds)
    assert [r['time'] for r in stream.rows(key)] == [int(START.timestamp())]
    assert 'NIFTY_WS_PARTIAL_DISCARDED slot_ist=2026-11-30T09:16:00+05:30 reason=stream_reset' in caplog.text
    assert 'NIFTY_WS_MINUTE_REJECTED slot_ist=2026-11-30T09:16:00+05:30 reason=unconfirmed_opening_boundary' in caplog.text


def test_tracking_other_instruments_cannot_evict_persistent_nifty_candles():
    svc = AngelService()
    ex, tok, _ = svc._market_identity('NIFTY')
    key = (ex, tok)
    stream = svc.stream.completed_observations
    complete_minute(stream, key)
    for other in range(20):
        stream.track(('NSE', str(other)))
    assert len(stream.keys) == 8 and key in stream.keys
    assert len(stream.rows(key)) == 1
    assert stream.partial[key]['good']
