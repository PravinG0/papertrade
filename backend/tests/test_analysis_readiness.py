"""Offline replay of the production 199/200 case and strict execution barrier."""
from datetime import datetime, time, timedelta
import pytest
from analysis_readiness import (analysis_frame, assess_analysis_frames, require_analysis_frames,
                                is_analysis_only, PUBLICATION_GRACE_SECONDS)
from quant_engine import IST, FRAMES, expected_starts, validated_bars, validate_direction, snapshot_frames_current
from session_calendar import session_bounds

NOW = datetime(2026,11,30,14,50,40,tzinfo=IST)
NSE = lambda day: session_bounds(day, set())
MCX = lambda day: (time(9),time(23,30)) if day.weekday()<5 else None


def bars(now, frame, bounds=NSE, count=200):
    result=[]
    for i,k in enumerate(expected_starts(now,frame,bounds,count)):
        t=datetime.combine(k,time(0),IST).timestamp() if frame=='1d' else k
        p=25000+i*2
        result.append(dict(time=t,open=p,high=p+2,low=p-2,close=p,volume=10))
    return result


def data(now=NOW,bounds=NSE):
    return {f:bars(now,f,bounds) for f in FRAMES}


@pytest.mark.parametrize('bounds',[NSE,MCX])
def test_full_matches_original_trade_validation(bounds):
    raw=data(bounds=bounds)
    selected, features, quality=require_analysis_frames(raw,NOW,bounds)
    assert quality['status']=='FULL' and not quality['analysis_only']
    for frame in FRAMES:
        assert selected[frame]==validated_bars(raw[frame],NOW-timedelta(seconds=2),frame,bounds)
        assert features[frame]['quality']=='FULL'


@pytest.mark.parametrize('bounds',[NSE,MCX])
def test_production_199_of_200_recent_1m_gap(bounds):
    raw=data(bounds=bounds)
    del raw['1m'][-3]
    with pytest.raises(ValueError,match='only 2 consecutive'): validated_bars(raw['1m'],NOW-timedelta(seconds=2),'1m',bounds)
    selected, features, quality=require_analysis_frames(raw,NOW,bounds)
    assert quality['status']=='PARTIAL' and quality['analysis_only']
    assert quality['frames']['1m']['coverage']==199 and quality['frames']['1m']['consecutive']==2
    assert features['1m']['direction']=='UNKNOWN' and selected['1m']==[]
    assert 'ema20' not in features['1m'] and 'last_start' not in features['1m']
    assert len(selected['5m'])>=50 and len(features)==5
    assert len(raw['1m'])==199  # no input mutation/fabrication


@pytest.mark.parametrize('frame',['1m','1d','15m','1h'])
def test_non_core_frame_absence_is_labelled(frame):
    raw=data(); raw[frame]=[]
    selected,features,q=require_analysis_frames(raw,NOW,NSE)
    assert q['status']=='PARTIAL' and q['frames'][frame]['status']=='UNAVAILABLE'
    assert features[frame]['direction']=='UNKNOWN'


@pytest.mark.parametrize('frames',[['5m'],['15m','1h']])
def test_core_unavailable_blocks_before_ai(frames):
    raw=data()
    for frame in frames: raw[frame]=[]
    assert assess_analysis_frames(raw,NOW,NSE)[2]['status']=='INVALID'
    with pytest.raises(ValueError,match='Market data not ready'): require_analysis_frames(raw,NOW,NSE)


@pytest.mark.parametrize('frame,boundary',[('1m',(14,50)),('5m',(14,50)),('15m',(14,45)),('1h',(14,15)),('1d',(15,30))])
def test_publication_grace_is_bounded_and_never_trade_ready(frame,boundary):
    at=NOW.replace(hour=boundary[0],minute=boundary[1],second=5)
    original=bars(at,frame)
    rows=original[:-1]
    chosen,q=analysis_frame(rows,at,frame,NSE)
    assert q['status']=='PARTIAL' and chosen[-1]==rows[-1]
    assert len(chosen)>=50
    later=at+timedelta(seconds=PUBLICATION_GRACE_SECONDS[frame]+1)
    assert analysis_frame(rows,later,frame,NSE)[1]['status']=='UNAVAILABLE'
    assert analysis_frame(original,at,frame,NSE)[1]['status']=='FULL'


def test_missing_core_5m_recent_gap_not_stitched():
    raw=data(); del raw['5m'][-3]
    with pytest.raises(ValueError,match='usable 5m'): require_analysis_frames(raw,NOW,NSE)


def test_bad_newest_bar_not_given_publication_grace():
    at=NOW.replace(minute=50,second=5)
    rows=bars(at,'5m'); rows[-1]['high']=1
    assert analysis_frame(rows,at,'5m',NSE)[1]['status']=='UNAVAILABLE'


@pytest.mark.parametrize('verdict',['BUY CE','BUY PE','NO_TRADE'])
def test_partial_permanent_execution_gate_even_if_all_other_checks_pass(verdict):
    raw=data(); _,frames,_=require_analysis_frames(raw,NOW,NSE)
    snap=dict(timeframes=frames,data_status='cached',spot_fresh=True,session_active=True,spot_price=26000,
              vwap=25000,session_reference='VWAP',supertrend_direction='BULLISH')
    assert validate_direction(snap,'BUY CE',10)['eligible']
    snap['data_quality']={'status':'PARTIAL','analysis_only':True}
    assert is_analysis_only(snap)
    result=validate_direction(snap,verdict,10)
    assert not result['eligible'] and 'analysis only' in result['reasons'][0]
    assert not snapshot_frames_current(snap,NOW,NSE)


def test_full_and_legacy_compatibility():
    assert not is_analysis_only({})
    assert not is_analysis_only({'data_quality':{'status':'FULL','analysis_only':False}})
    assert is_analysis_only({'data_quality':{'status':'INVALID','analysis_only':False}})


def test_gap_recovery_returns_full_without_changing_strict_thresholds():
    raw=data(); gap=raw['1m'].pop(-3)
    assert require_analysis_frames(raw,NOW,NSE)[2]['status']=='PARTIAL'
    raw['1m'].append(gap); raw['1m'].sort(key=lambda r:r['time'])
    assert require_analysis_frames(raw,NOW,NSE)[2]['status']=='FULL'
