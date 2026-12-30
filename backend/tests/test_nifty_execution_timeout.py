"""No provider calls: scheduler timeout, atomic wallet/AI evidence, and recovery."""
import asyncio
import uuid
from datetime import datetime,timedelta
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from config import settings
from database import init_db,async_session_factory,UserModel,PaperTradeModel,AITradeEvidenceModel,PortfolioModel
from test_nifty_judge_policy import setup_debate,Clock
from test_fill_freshness_retry import evidence
from quant_engine import IST


async def owner():
    await init_db()
    async with async_session_factory() as db:
        u=UserModel(username='timeout-'+uuid.uuid4().hex,email=uuid.uuid4().hex+'@example.invalid',hashed_password='test')
        db.add(u);await db.flush();uid=u.id;await db.commit()
    return uid


async def setup(monkeypatch):
    import debate_engine as mod,scheduler as sched,paper_engine as paper
    uid=await owner()
    engine=await setup_debate(monkeypatch)
    persist=mod.DebateEngine._persist.__get__(engine)
    monkeypatch.setattr(engine,'_persist',persist)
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
    sess=await engine.run_debate('NIFTY',uid)
    return uid,engine,wallet,sched.DebateScheduler(user_id=uid),sess,persist


@pytest.mark.asyncio
@pytest.mark.parametrize('delay_at',['commit_ack','debate_link'])
async def test_scheduler_timeout_committed_fill_never_reported_as_skip(monkeypatch,delay_at):
    import scheduler as sched
    uid,engine,wallet,s,sess,persist=await setup(monkeypatch)
    reached=asyncio.Event()
    if delay_at=='commit_ack':
        real_commit=AsyncSession.commit
        async def delayed_commit(db):
            await real_commit(db)
            if (sess.execution_attempt or {}).get('stage')=='COMMITTING_FILL' and not reached.is_set():
                reached.set()
                await asyncio.sleep(1.5)
        monkeypatch.setattr(AsyncSession,'commit',delayed_commit)
    else:
        async def delayed_link(row,**kw):
            if (row.execution_attempt or {}).get('stage')=='SAVING_DEBATE_LINK' and not reached.is_set():
                reached.set();await asyncio.sleep(1.5)
            return await persist(row,**kw)
        monkeypatch.setattr(engine,'_persist',delayed_link)
    monkeypatch.setattr(sched,'EXEC_TIMEOUT_SECONDS',.8)
    await s._maybe_execute(sess)
    assert reached.is_set()
    assert sess.executed and sess.skip_reason is None and 'fill confirmed' in s.status_text
    assert sess.execution_attempt['status']=='EXECUTED'
    assert sess.position_id in wallet.active_positions
    async with async_session_factory() as db:
        row=await db.get(AITradeEvidenceModel,sess.id)
        assert row.position_id==sess.position_id
        assert len((await db.scalars(select(PaperTradeModel).where(PaperTradeModel.user_id==uid))).all())==1
    # A stale debate payload after crash/restart must also display the durable
    # position; the paper fill's unique evidence prevents a duplicate.
    stale=sess.model_copy(deep=True,update={'executed':False,'position_id':None,'order_id':None,
        'skip_reason':'execution timed out','execution_attempt':{'status':'OUTCOME_UNCONFIRMED'}})
    await persist(stale)
    latest=await engine.get_latest_saved_debate(user_id=uid)
    assert latest.executed and latest.skip_reason is None and latest.position_id==sess.position_id
    history=await engine.get_history_with_outcomes(user_id=uid)
    assert history[0]['executed'] and history[0]['outcome']['status'] in ('OPEN','ACTIVE')
    with pytest.raises(ValueError,match='already executed'):
        await engine.execute_verdict(sess.id,user_id=uid,auto=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage,status',[('RISK_AND_DUPLICATE_CHECKS','NOT_EXECUTED'),('COMMITTING_FILL','OUTCOME_UNCONFIRMED')])
async def test_timeout_without_durable_proof_reports_specific_stage_no_retry(monkeypatch,stage,status):
    uid,engine,wallet,s,sess,persist=await setup(monkeypatch)
    async def fail(*args,**kwargs):
        kwargs['ai_evidence']['progress'](stage)
        raise asyncio.TimeoutError('test DB delay')
    fill=AsyncMock(side_effect=fail)
    monkeypatch.setattr(wallet,'place_order',fill)
    await s._maybe_execute(sess)
    assert fill.await_count==1
    assert not sess.executed and sess.execution_attempt['status']==status
    if status=='NOT_EXECUTED': assert stage in sess.skip_reason
    else: assert sess.skip_reason is None and 'no retry' in s.status_text
    async with async_session_factory() as db:
        assert await db.get(AITradeEvidenceModel,sess.id) is None


@pytest.mark.asyncio
async def test_automatic_cutoff_rechecked_after_risk_read(monkeypatch):
    import paper_engine as pe,adaptive_store
    uid=await owner()
    now=[datetime(2026,12,30,14,59,59,tzinfo=IST)]
    class LocalClock(datetime):
        @classmethod
        def now(cls,tz=None): return now[0] if tz else now[0].replace(tzinfo=None)
    monkeypatch.setattr(pe,'datetime',LocalClock)
    monkeypatch.setattr(settings,'ALLOW_OFFHOURS_TRADING',False)
    wallet=pe.PaperEngine()
    monkeypatch.setattr(wallet,'entry_window_open',lambda:True)
    async def risk(*a,**kw):
        now[0]+=timedelta(seconds=2)
        return None
    monkeypatch.setattr(adaptive_store,'guard_auto_fill',risk)
    stamp=now[0]
    order=dict(symbol='NIFTY31DEC2625200PE',underlying='NIFTY',strike=25200,option_type='PE',
        side='BUY',order_type='MARKET',lots=1,lot_size=65,price=12,current_ltp=12,stop_loss=7,target=30)
    deb_id=uuid.uuid4().hex
    result=await wallet.place_order(order,user_id=uid,ai_evidence=dict(debate_id=deb_id,auto_executed=True,
        snapshot=evidence(stamp),confidence=8,verdict_timestamp=stamp.isoformat()))
    assert result['status']=='REJECTED' and 'automatic-entry cutoff' in result['reject_reason']
    async with async_session_factory() as db:
        assert await db.get(AITradeEvidenceModel,deb_id) is None
