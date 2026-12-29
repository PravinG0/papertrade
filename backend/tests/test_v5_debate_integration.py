from datetime import datetime, timedelta
from unittest.mock import AsyncMock
import pytest
from debate_engine import DebateEngine
from debate_schemas import MarketSnapshot, BullAgentOutput, BearAgentOutput, JudgeAgentOutput
from quant_engine import IST, FRAMES
from config import settings


@pytest.mark.asyncio
async def test_quant_rejection_persists_original_ai_proposal(monkeypatch):
    engine=DebateEngine()
    snapshot=MarketSnapshot(symbol='NIFTY',spot_price=25000,ema_20=24990,ema_50=24900,vwap=24980,rsi=60,
        data_status='live',spot_fresh=True,session_active=True,session_reference='VWAP',supertrend_direction='BULLISH',
        data_quality={'status':'PARTIAL','analysis_only':True},
        timeframes={f:{'direction':'BULLISH'} for f in FRAMES})
    snapshot.timeframes['15m']={'direction':'UNKNOWN'}
    monkeypatch.setattr(engine,'build_snapshot',AsyncMock(return_value=snapshot))
    monkeypatch.setattr('debate_engine.retrieve_memory',AsyncMock(return_value='test evidence'))
    bull=BullAgentOutput(analysis_source='gemini',confidence=9,strike=25000,thesis='up',arguments=['up'])
    bear=BearAgentOutput(analysis_source='gemini',confidence=4,strike=25000,thesis='down',arguments=['down'])
    judge=JudgeAgentOutput(analysis_source='gemini',verdict='BUY CE',confidence=9,recommended_strike=25000,entry_price=100,stop_loss=95,target=115,reasoning='up')
    monkeypatch.setattr(engine.bull_agent,'analyze',AsyncMock(return_value=bull))
    monkeypatch.setattr(engine.bear_agent,'analyze',AsyncMock(return_value=bear))
    monkeypatch.setattr(engine.judge_agent,'evaluate',AsyncMock(return_value=judge))
    persist=AsyncMock(); monkeypatch.setattr(engine,'_persist',persist)
    result=await engine.run_debate('NIFTY',user_id=42)
    assert result.original_judge_verdict=='BUY CE' and result.judge.verdict=='NO_TRADE'
    assert result.original_judge_proposal['recommended_strike']==25000
    assert not result.quantitative_validation['eligible'] and 'Partial or invalid market data' in ' '.join(result.quantitative_validation['reasons'])
    persist.assert_awaited_once_with(result, strict=True)
    engine.bull_agent.analyze.assert_awaited_once_with(snapshot,memory='test evidence')
    engine.bear_agent.analyze.assert_awaited_once_with(snapshot,memory='test evidence')
    engine.judge_agent.evaluate.assert_awaited_once_with(snapshot,bull,bear,memory='test evidence')


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [False, True])
async def test_cloud_partial_snapshot_and_three_agent_result_are_analysis_only(monkeypatch, recorded):
    import debate_engine as module
    from quant_engine import expected_starts
    from config import get_session_bounds
    from datetime import time
    from debate_schemas import DebateSession
    now=datetime(2026,11,30,17,0,0,tzinfo=IST) if recorded else datetime(2026,11,30,14,50,40,tzinfo=IST)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None): return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(module,'datetime',Clock)
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',True)
    raw={}
    for frame in FRAMES:
        rows=[]
        for i,k in enumerate(expected_starts(now,frame,get_session_bounds,200)):
            t=datetime.combine(k,time(0),IST).timestamp() if frame=='1d' else k
            p=25000+i*2
            rows.append(dict(time=t,open=p,high=p+1,low=p-1,close=p,volume=100))
        raw[frame]=rows
    del raw['1m'][-3]
    svc=module.angel_service
    monkeypatch.setattr(svc,'is_configured',lambda:True)
    monkeypatch.setattr(svc,'analysis_market_frames',AsyncMock(return_value=raw))
    historical=AsyncMock(side_effect=AssertionError('REST not permitted during ready analysis'))
    monkeypatch.setattr(svc,'get_candles_with_meta',historical)
    monkeypatch.setattr(svc,'get_spot_indices',AsyncMock(return_value=[{'symbol':'NIFTY','source':'live','ltp':25400,'exchange_timestamp':now.isoformat(),'open':25000}]))
    monkeypatch.setattr(svc,'get_option_chain',AsyncMock(return_value={'data_source':'live','spot_price':25400,'expiry':{'date':'2026-12-01'},'chain':[]}))
    engine=DebateEngine()
    monkeypatch.setattr('gemini_gateway.check_debate_quota',AsyncMock())
    monkeypatch.setattr(module,'retrieve_memory',AsyncMock(return_value='test evidence'))
    bull=BullAgentOutput(analysis_source='gemini',confidence=9,strike=25400,thesis='up',arguments=['up'])
    bear=BearAgentOutput(analysis_source='gemini',confidence=5,strike=25400,thesis='down',arguments=['down'])
    judge=JudgeAgentOutput(analysis_source='gemini',verdict='BUY CE',confidence=9,recommended_strike=25400,entry_price=100,stop_loss=95,target=115,reasoning='test')
    monkeypatch.setattr(engine.bull_agent,'analyze',AsyncMock(return_value=bull))
    monkeypatch.setattr(engine.bear_agent,'analyze',AsyncMock(return_value=bear))
    monkeypatch.setattr(engine.judge_agent,'evaluate',AsyncMock(return_value=judge))
    persist=AsyncMock();monkeypatch.setattr(engine,'_persist',persist)
    result=await engine.run_debate('NIFTY',user_id=42)
    assert result.market_snapshot.data_quality['status']=='PARTIAL'
    if recorded:
        assert result.market_snapshot.data_quality['mode']=='RECORDED_TEST'
        assert result.market_snapshot.spot_fresh is False and result.market_snapshot.session_active is False
        svc.get_spot_indices.assert_not_awaited(); svc.get_option_chain.assert_not_awaited()
        assert result.market_snapshot.option_expiry is None
    assert result.market_snapshot.timeframes['1m']['direction']=='UNKNOWN'
    assert result.judge.verdict=='NO_TRADE' and result.original_judge_verdict=='BUY CE'
    assert not result.quantitative_validation['eligible']
    historical.assert_not_awaited();persist.assert_awaited_once_with(result,strict=True)
    engine.bull_agent.analyze.assert_awaited_once();engine.bear_agent.analyze.assert_awaited_once();engine.judge_agent.evaluate.assert_awaited_once()
    restored=DebateSession.model_validate_json(result.model_dump_json())
    assert restored.market_snapshot.data_quality['analysis_only']
    for auto in [False,True]:
        with pytest.raises(ValueError,match='analysis only'):
            await engine._execute_verdict_locked(result.id,1,None,42,auto)
