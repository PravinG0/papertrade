"""NIFTY paper-fill freshness diagnostics and bounded, WS-only retry."""
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock
import uuid

import pytest
from sqlalchemy import select
from config import settings, get_session_bounds
from database import AITradeEvidenceModel, PaperTradeModel, PortfolioModel, UserModel, async_session_factory, init_db
from debate_engine import DebateEngine
from debate_schemas import MarketSnapshot, BullAgentOutput, BearAgentOutput, JudgeAgentOutput, DebateSession
from quant_engine import IST, FRAMES, expected_starts, fill_freshness_errors, validate_paper_judge
from paper_engine import PaperEngine

AT=datetime(2026,12,29,14,15,59,tzinfo=IST)
AFTER=AT+timedelta(seconds=2)
EXPIRY='2026-12-29'


def snapshot(now=AT):
    frames={}
    for frame in FRAMES:
        start=expected_starts(now,frame,get_session_bounds,1)[0]
        if frame=='1d':
            start=datetime.combine(start,time(),IST).timestamp()
        frames[frame]={'last_start':start,'count':200,'quality':'FULL','direction':'BEARISH'}
    return MarketSnapshot(symbol='NIFTY',spot_price=25200,ema_20=25220,ema_50=25250,vwap=25220,rsi=40,
        data_status='live',data_quality={'status':'FULL','analysis_only':False},spot_fresh=True,session_active=True,
        timestamp=now.isoformat(),spot_exchange_timestamp=now.isoformat(),timeframes=frames,option_expiry=EXPIRY,
        atm_strike=25200,session_reference='VWAP')


def evidence(now=AT):
    snap=snapshot(now).model_dump()
    snap.update(quant_version='quant-v1',quant_policy='nifty-judge-paper-v1',all_agents_gemini=True,
                execution_validation={'eligible':True,'quote_exchange_timestamp':now.isoformat()})
    return snap


def test_differentiate_stale_spot_option_and_rollover():
    snap=evidence()
    assert not fill_freshness_errors(snap,AT,get_session_bounds)
    assert any('1m completed candle mismatch' in reason for reason in fill_freshness_errors(snap,AFTER,get_session_bounds))
    assert not fill_freshness_errors(evidence(AFTER),AFTER,get_session_bounds)
    snap=evidence(AFTER)
    snap['spot_exchange_timestamp']=(AFTER-timedelta(seconds=31)).isoformat()
    snap['execution_validation']['quote_exchange_timestamp']=None
    reasons=fill_freshness_errors(snap,AFTER,get_session_bounds)
    assert any('spot quote exchange timestamp outside' in reason for reason in reasons)
    assert any('option quote exchange timestamp missing' in reason for reason in reasons)
    assert not any('candle' in reason for reason in reasons)


@pytest.mark.asyncio
@pytest.mark.parametrize('rollover_at',['risk_read','staged_trade_margin_read'])
async def test_after_db_risk_read_rollover_rejects_without_fill_then_fresh_retry(monkeypatch,rollover_at):
    import paper_engine as module
    import adaptive_store
    await init_db()
    now=[AT]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now[0] if tz else now[0].replace(tzinfo=None)
    monkeypatch.setattr(module,'datetime',Clock)
    engine=PaperEngine()
    monkeypatch.setattr(engine,'entry_window_open',lambda:True)
    monkeypatch.setattr(settings,'CLOUD_PRODUCTION',False)
    # Simulate a real asynchronous DB risk query crossing the next minute.
    async def risk(*a,**kw):
        if rollover_at=='risk_read':
            now[0]=AFTER
        return None
    monkeypatch.setattr(adaptive_store,'guard_auto_fill',risk)
    original_margin=engine._active_margin
    async def after_margin(*a,**kw):
        margin=await original_margin(*a,**kw)
        if rollover_at=='staged_trade_margin_read':
            now[0]=AFTER
        return margin
    monkeypatch.setattr(engine,'_active_margin',after_margin)
    async with async_session_factory() as db:
        name='freshness-'+uuid.uuid4().hex[:12]
        user=UserModel(username=name,email=name+'@example.invalid',hashed_password='unused')
        db.add(user); await db.flush(); uid=user.id; await db.commit()
    order=dict(symbol='NIFTY29DEC2625200PE',underlying='NIFTY',strike=25200,option_type='PE',
        side='BUY',order_type='MARKET',quantity=65,lot_size=65,lots=1,price=12,current_ltp=12,
        stop_loss=7,target=30)
    deb_id=uuid.uuid4().hex
    a=dict(debate_id=deb_id,auto_executed=True,snapshot=evidence(),confidence=8,verdict_timestamp=AT.isoformat())
    result=await engine.place_order(order,user_id=uid,ai_evidence=a)
    assert result['status']=='REJECTED' and result['reject_code']=='FILL_FRESHNESS_EXPIRED'
    assert '1m completed candle mismatch' in result['reject_reason']
    async with async_session_factory() as db:
        assert not await db.get(AITradeEvidenceModel,deb_id)
        assert not (await db.scalars(select(PaperTradeModel).where(PaperTradeModel.user_id==uid))).all()
        port=(await db.scalars(select(PortfolioModel).where(PortfolioModel.user_id==uid))).one()
        assert port.cash_balance==port.initial_capital
    a['snapshot']=evidence(AFTER)
    second=await engine.place_order(order,user_id=uid,ai_evidence=a)
    assert second['status']=='EXECUTED'
    async with async_session_factory() as db:
        assert (await db.get(AITradeEvidenceModel,deb_id)).position_id==second['position_id']
        assert len((await db.scalars(select(PaperTradeModel).where(PaperTradeModel.user_id==uid))).all())==1


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome',['successful','still_stale','risk_block'])
async def test_debate_execute_entrypoint_one_ws_retry_only(monkeypatch,outcome):
    import debate_engine as module
    import config
    now=[AT]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return now[0] if tz else now[0].replace(tzinfo=None)
    monkeypatch.setattr(module,'datetime',Clock)
    monkeypatch.setattr(config,'automatic_execution_verified',lambda:True)
    monkeypatch.setattr(module.angel_service,'is_configured',lambda:True)
    engine=DebateEngine()
    snap=snapshot()
    session=DebateSession(id='retry-'+uuid.uuid4().hex,symbol='NIFTY',spot_price=snap.spot_price,
        market_snapshot=snap,user_id=42,
        bull=BullAgentOutput(analysis_source='gemini',confidence=3,strike=25200,thesis='up',arguments=['x']),
        bear=BearAgentOutput(analysis_source='gemini',confidence=9,strike=25200,thesis='down',arguments=['y']),
        judge=JudgeAgentOutput(analysis_source='gemini',confidence=8,verdict='BUY PE',recommended_strike=25200,
            entry_price=12,stop_loss=7,target=30,reasoning='down'),
        quantitative_validation=validate_paper_judge(snap.model_dump(),'BUY PE',8))
    engine._history.append(session)
    builds=AsyncMock(side_effect=lambda *a,**kw: snapshot(now[0]))
    monkeypatch.setattr(engine,'build_snapshot',builds)
    async def quote(*args,**kwargs):
        ask=12 if not kwargs.get('websocket_only') else 12.2
        return {'symbol':'NIFTY29DEC2625200PE','expiry':EXPIRY,'ask':ask,'bid':ask-.05,'ltp':ask,
                'lot_size':65,'exchange_timestamp':now[0].isoformat()}
    quote_lookup=AsyncMock(side_effect=quote)
    monkeypatch.setattr(module.angel_service,'get_option_quote',quote_lookup)
    attempts=[]
    async def place(order,**kwargs):
        attempts.append((order,kwargs['ai_evidence']))
        if outcome=='risk_block':
            return {'status':'REJECTED','reject_reason':'Repeat-strike cooldown'}
        if len(attempts)==1:
            now[0]=AFTER
            return {'status':'REJECTED','reject_code':'FILL_FRESHNESS_EXPIRED','reject_reason':'1m stale'}
        if outcome=='still_stale':
            return {'status':'REJECTED','reject_code':'FILL_FRESHNESS_EXPIRED','reject_reason':'option stale'}
        return {'status':'EXECUTED','position_id':'pos1','order_id':'ord1'}
    monkeypatch.setattr(module.paper_engine,'place_order',place)
    monkeypatch.setattr(engine,'_persist',AsyncMock())
    if outcome=='successful':
        res=await engine.execute_verdict(session.id,user_id=42,auto=True)
        assert session.executed and res['entry_price']==12.2
        assert attempts[1][1]['snapshot']['spot_exchange_timestamp']==AFTER.isoformat()
        assert attempts[1][1]['snapshot']['execution_validation']['quote_exchange_timestamp']==AFTER.isoformat()
        assert attempts[1][0]['stop_loss']!=attempts[0][0]['stop_loss']
    else:
        expected='one WebSocket-only revalidation failed' if outcome=='still_stale' else 'Repeat-strike cooldown'
        with pytest.raises(ValueError,match=expected):
            await engine.execute_verdict(session.id,user_id=42,auto=True)
        assert not session.executed
    assert len(attempts)==(1 if outcome=='risk_block' else 2)
    if outcome!='risk_block':
        assert builds.call_args_list[1].kwargs=={'websocket_only':True}
        assert quote_lookup.call_args_list[1].kwargs['websocket_only'] is True
