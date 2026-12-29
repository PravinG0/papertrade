"""A genuine complete Judge decides NIFTY strategy; actual paper safety remains."""
from datetime import datetime,time,timedelta
from unittest.mock import AsyncMock
from copy import deepcopy
import uuid,json
import pytest
from quant_engine import IST,FRAMES,expected_starts,validate_paper_judge,validate_direction,NIFTY_JUDGE_PAPER_POLICY
from config import get_session_bounds,settings
from debate_schemas import MarketSnapshot,BullAgentOutput,BearAgentOutput,JudgeAgentOutput
from risk_budget import budget_rejection

NOW=datetime(2026,11,30,11,10,40,tzinfo=IST)
EXP='2026-12-01'
def data():
    frames={}
    for f in FRAMES:
        k=expected_starts(NOW,f,get_session_bounds,1)[0]
        start=datetime.combine(k,time(0),IST).timestamp() if f=='1d' else k
        frames[f]=dict(direction='BULLISH' if f!='5m' else 'NEUTRAL',quality='FULL',count=200,last_start=start)
    return dict(symbol='NIFTY',spot_price=25300,ema_20=25280,ema_50=25250,vwap=25275,rsi=60,
        day_open=25000,session_reference='VWAP',supertrend_direction='BULLISH',timestamp=NOW.isoformat(),
        data_status='live',candle_provenance='broker_history',spot_fresh=True,session_active=True,
        spot_exchange_timestamp=NOW.isoformat(),option_expiry=EXP,timeframes=frames,
        data_quality={'status':'FULL','analysis_only':False},
        affordable_contracts=[dict(strike=25250,option_type='PE',symbol='NIFTY01DEC2625250PE',
            expiry=EXP,lot_size=65,ask=20,bid=19.9,ltp=20,estimated_total_cost=1349)])
def quote():
    return dict(symbol='NIFTY01DEC2625250PE',expiry=EXP,lot_size=65,ask=20.,bid=19.9,ltp=20.,
        exchange_timestamp=NOW.isoformat())
def roles(source='gemini',verdict='BUY PE'):
    return (BullAgentOutput(analysis_source=source,confidence=9,strike=25300,thesis='up',arguments=['up']),
            BearAgentOutput(analysis_source='gemini',confidence=6,strike=25250,thesis='down',arguments=['down']),
            JudgeAgentOutput(analysis_source='gemini',verdict=verdict,confidence=6,recommended_strike=25250,
                entry_price=20,stop_loss=18.5,target=34,reasoning='Independent Judge weighs the whole evidence and chooses PE.'))
class Clock(datetime):
    @classmethod
    def now(cls,tz=None):
        return cls.fromtimestamp(NOW.timestamp(),tz=tz or IST)

def test_every_direction_conflict_is_not_second_nifty_strategy():
    snap=data()
    result=validate_paper_judge(snap,'BUY PE',5,10)
    assert result['eligible'] and result['policy']==NIFTY_JUDGE_PAPER_POLICY
    assert not validate_direction(snap,'BUY PE',5,10)['eligible']
    assert not validate_paper_judge({**snap,'symbol':'BANKNIFTY'},'BUY PE',5,10)['eligible']
    assert not validate_paper_judge({**snap,'symbol':'MCX'},'BUY PE',5,10)['eligible']

@pytest.mark.parametrize('update',[
    {'spot_fresh':False},{'session_active':False},{'data_status':'stale'},
    {'data_quality':{'status':'PARTIAL','analysis_only':True}},
    {'data_quality':{'status':'FULL','mode':'RECORDED_TEST'}},
    {'timeframes':{}},{'spot_price':0},
    {'candle_provenance':'mixed_observed_websocket','data_quality':{'status':'FULL','websocket_research_only':True}},
])
def test_operational_data_safety_preserved(update):
    assert not validate_paper_judge({**data(),**update},'BUY PE',5)['eligible']

def test_no_trade_and_invalid_score_metadata_do_not_execute():
    assert not validate_paper_judge(data(),'NO_TRADE',5)['eligible']
    assert not validate_paper_judge(data(),'BUY PE',None)['eligible']
    assert not validate_paper_judge(data(),'BUY PE',11)['eligible']

def test_risk_budget_removes_only_explicit_minimum_confidence():
    cfg=dict(max_risk_per_trade_inr=400,max_open_risk_inr=400,max_daily_loss_inr=700,min_confidence=8,min_net_rr=1.5)
    assert budget_rejection(cfg,200,0,0,400,5)=='Configured minimum confidence not met.'
    assert budget_rejection(cfg,200,0,0,400,5,require_min_confidence=False) is None
    assert 'Per-trade' in budget_rejection(cfg,450,0,0,900,5,require_min_confidence=False)
    assert 'daily loss' in budget_rejection(cfg,300,0,-450,600,5,require_min_confidence=False)
    assert 'reward/risk' in budget_rejection(cfg,200,0,0,100,5,require_min_confidence=False)

async def setup_debate(monkeypatch,source='gemini',verdict='BUY PE',q=None):
    import debate_engine as mod
    from debate_engine import DebateEngine
    engine=DebateEngine()
    monkeypatch.setattr(mod,'datetime',Clock)
    monkeypatch.setattr(engine,'build_snapshot',AsyncMock(return_value=MarketSnapshot(**data())))
    monkeypatch.setattr('gemini_gateway.check_debate_quota',AsyncMock())
    monkeypatch.setattr(mod,'retrieve_memory',AsyncMock(return_value='recorded test memory'))
    monkeypatch.setattr('shadow_engine.record_debate_opportunity',AsyncMock())
    bull,bear,judge=roles(source,verdict)
    monkeypatch.setattr(engine.bull_agent,'analyze',AsyncMock(return_value=bull))
    monkeypatch.setattr(engine.bear_agent,'analyze',AsyncMock(return_value=bear))
    monkeypatch.setattr(engine.judge_agent,'evaluate',AsyncMock(return_value=judge))
    monkeypatch.setattr(engine,'_persist',AsyncMock())
    monkeypatch.setattr(mod.angel_service,'get_option_quote',AsyncMock(return_value=quote() if q is None else q))
    return engine

@pytest.mark.asyncio
async def test_original_buy_survives_neutral_5m_opposing_frames_and_low_score(monkeypatch):
    engine=await setup_debate(monkeypatch)
    session=await engine.run_debate('NIFTY',42)
    assert session.original_judge_verdict==session.judge.verdict=='BUY PE'
    assert session.judge.confidence==6
    assert session.quantitative_validation['eligible']
    assert session.quantitative_validation['policy']==NIFTY_JUDGE_PAPER_POLICY
    assert session.quantitative_validation['option']['eligible']

@pytest.mark.asyncio
@pytest.mark.parametrize('source,verdict', [('fallback','BUY PE'),('gemini','NO_TRADE')])
async def test_fallback_and_judge_discretion_remain_no_trade(monkeypatch,source,verdict):
    engine=await setup_debate(monkeypatch,source,verdict)
    session=await engine.run_debate('NIFTY',42)
    assert session.judge.verdict=='NO_TRADE' and not session.quantitative_validation['eligible']
    if source=='fallback':
        assert 'All three agents must complete Gemini analysis.' in session.quantitative_validation['reasons']

@pytest.mark.asyncio
@pytest.mark.parametrize('bad,reason',[
    ({'bid':15},'spread'),({'exchange_timestamp':(NOW-timedelta(minutes=2)).isoformat()},'stale'),
    ({'expiry':'2026-12-08'},'expiry mismatch'),
])
async def test_option_independent_safety_still_blocks_bad_quotes(monkeypatch,bad,reason):
    engine=await setup_debate(monkeypatch,q={**quote(),**bad})
    session=await engine.run_debate('NIFTY',42)
    assert session.original_judge_verdict=='BUY PE' and session.judge.verdict=='NO_TRADE'
    assert reason.lower() in ' '.join(session.quantitative_validation['reasons']).lower()

@pytest.mark.asyncio
async def test_scheduler_actual_database_paper_fill_at_sixty_percent_conviction(monkeypatch):
    import debate_engine as mod,scheduler as sched,paper_engine as paper
    from database import init_db,async_session_factory,UserModel,PaperTradeModel,AITradeEvidenceModel
    from sqlalchemy import select
    await init_db()
    async with async_session_factory() as db:
        u=UserModel(username='judge-'+uuid.uuid4().hex,email=uuid.uuid4().hex+'@example.invalid',hashed_password='test')
        db.add(u);await db.flush();uid=u.id;await db.commit()
    engine=await setup_debate(monkeypatch)
    wallet=paper.PaperEngine();wallet.initial_capital=5000
    monkeypatch.setattr(wallet,'entry_window_open',lambda:True)
    monkeypatch.setattr(mod,'paper_engine',wallet)
    monkeypatch.setattr(sched,'paper_engine',wallet)
    monkeypatch.setattr(sched,'debate_engine',engine)
    monkeypatch.setattr(sched,'datetime',Clock)
    monkeypatch.setattr(paper,'datetime',Clock)
    monkeypatch.setattr(settings,'V6_AUTO_EXECUTION_ENABLED',True)
    monkeypatch.setattr('config.automatic_execution_verified',lambda:True)
    monkeypatch.setattr(mod.angel_service,'is_configured',lambda:True)
    session=await engine.run_debate('NIFTY',uid)
    assert session.judge.verdict=='BUY PE' and session.judge.confidence==6
    s=sched.DebateScheduler(user_id=uid)
    await s._maybe_execute(session)
    assert session.executed,s.status_text
    async with async_session_factory() as db:
        row=await db.get(AITradeEvidenceModel,session.id)
        assert row and row.auto_executed
        evidence=json.loads(row.snapshot)
        assert evidence['quant_policy']==NIFTY_JUDGE_PAPER_POLICY and evidence['all_agents_gemini']
        pos=await db.get(PaperTradeModel,row.position_id)
        assert pos.quantity==65 and pos.side=='BUY' and pos.stop_loss<pos.entry_price<pos.target
    # Existing exposure still blocks a second new debate, even if Judge says BUY.
    second=await engine.run_debate('NIFTY',uid)
    await s._maybe_execute(second)
    assert not second.executed and 'position' in s.status_text
