"""Recorded testing uses a known data cutoff, never pretends to be live."""
from datetime import datetime, time, timedelta
import pytest
from analysis_readiness import recorded_analysis_frames, is_analysis_only
from quant_engine import IST, FRAMES, expected_starts, validate_direction, snapshot_frames_current
from session_calendar import session_bounds

NSE = lambda day: session_bounds(day, set())
MCX = lambda day: (time(9), time(23,30)) if day.weekday() < 5 else None


def raw_at(now,bounds):
    raw={}
    for f in FRAMES:
        raw[f]=[]
        for i,k in enumerate(expected_starts(now,f,bounds,200)):
            stamp=datetime.combine(k,time(0),IST).timestamp() if f=='1d' else k
            p=25000+i*2
            raw[f].append(dict(time=stamp,open=p,high=p+2,low=p-2,close=p,volume=10))
    return raw


@pytest.mark.parametrize('bounds,close',[(NSE,time(15,30)),(MCX,time(23,30))])
def test_recorded_after_close(bounds,close):
    end=datetime.combine(datetime(2026,11,30).date(),close,IST)
    raw=raw_at(end,bounds)
    selected, features, q, cutoff=recorded_analysis_frames(raw,end+timedelta(minutes=15),bounds)
    assert cutoff==end
    assert len(selected['5m'])>=50
    assert q['mode']=='RECORDED_TEST' and q['analysis_only'] and q['status']=='PARTIAL'
    assert q['recorded_as_of']==end.isoformat()
    assert is_analysis_only({'data_quality':q})
    # Even an otherwise eligible snapshot cannot execute.
    snap=dict(timeframes=features,data_status='cached',spot_fresh=True,session_active=True,spot_price=26000,
        vwap=25000,session_reference='VWAP',supertrend_direction='BULLISH',data_quality=q)
    assert not validate_direction(snap,'BUY CE',10)['eligible']
    assert not snapshot_frames_current(snap,end,bounds)


def test_weekend_and_incomplete_final_session_use_actual_cutoff():
    end=datetime(2026,11,27,15,25,tzinfo=IST)
    raw=raw_at(end,NSE)
    selected, _, q, cutoff=recorded_analysis_frames(raw,datetime(2026,11,29,12,tzinfo=IST),NSE)
    assert cutoff==end
    assert selected['5m'][-1]['time']==(end-timedelta(minutes=5)).timestamp()
    assert q['recorded_as_of']==end.isoformat()


def test_recorded_without_core_history_fails():
    now=datetime(2026,11,30,17,tzinfo=IST)
    raw=raw_at(now,NSE); raw['5m']=[]
    with pytest.raises(ValueError,match='recorded completed 5m'): recorded_analysis_frames(raw,now,NSE)


def test_no_simulated_history_or_stale_week():
    now=datetime(2026,11,30,17,tzinfo=IST)
    raw=raw_at(now,NSE)
    for row in raw['5m']: row['provenance']='simulated'
    with pytest.raises(ValueError,match='recorded completed 5m'): recorded_analysis_frames(raw,now,NSE)
    with pytest.raises(ValueError,match='older than seven days'): recorded_analysis_frames(raw_at(now-timedelta(days=9),NSE),now,NSE)


def test_future_candles_not_used_at_recorded_cutoff():
    now=datetime(2026,11,30,17,tzinfo=IST)
    end=datetime(2026,11,30,14,50,tzinfo=IST)
    raw=raw_at(now,NSE); raw['5m']=raw_at(end,NSE)['5m']
    selected, _, _, cutoff=recorded_analysis_frames(raw,now,NSE)
    assert cutoff==end
    for f in ('1m','5m','15m','1h'):
        assert all(r['time']<cutoff.timestamp() for r in selected[f])
