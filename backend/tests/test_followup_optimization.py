"""Offline regressions for the second-round free-tier and data-integrity fixes."""
from datetime import date, time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from database import init_db, async_session_factory, UserModel, PaperTradeModel, DebateRecordModel
from paper_engine import PaperEngine
from session_calendar import nse_holidays
from mcx_market import mcx_session_bounds
from debate_engine import DebateEngine
from debate_schemas import DebateSession, MarketSnapshot, BullAgentOutput, BearAgentOutput, JudgeAgentOutput


def test_verified_2027_exchange_calendar():
    assert date(2027, 1, 26) in nse_holidays()
    assert date(2027, 10, 29) in nse_holidays()
    assert mcx_session_bounds(date(2027, 1, 1)) == (time(9), time(17))
    assert mcx_session_bounds(date(2027, 1, 26)) is None
    assert mcx_session_bounds(date(2027, 3, 10)) == (time(17), time(23, 55))
    assert mcx_session_bounds(date(2027, 3, 15)) is None  # seasonal hours not yet verified


async def make_owner():
    async with async_session_factory() as db:
        key = uuid.uuid4().hex
        user = UserModel(username=f'qa_{key}', email=f'{key}@example.test', hashed_password='test-only')
        db.add(user)
        await db.flush()
        uid = user.id
        await db.commit()
        return uid


def trade(uid, suffix, closed, reason='MANUAL_EXIT', strike=25000):
    return PaperTradeModel(id='qa-'+uuid.uuid4().hex, user_id=uid, symbol=f'NIFTY-{suffix}', underlying='NIFTY',
        strike=strike, option_type='CE', side='BUY', quantity=1, entry_price=100,
        status='CLOSED', closed_at=closed, exit_reason=reason)


@pytest.mark.asyncio
async def test_history_filter_paging_retains_legacy_ist_and_isolates_owner():
    await init_db()
    uid, other = await make_owner(), await make_owner()
    async with async_session_factory() as db:
        a,b,c = trade(uid,'older','2026-12-23 10:00:00'),trade(uid,'target','2026-12-24 20:00:00+00:00','TARGET_HIT'),trade(uid,'latest','2026-12-25 10:00:00','STOP_LOSS_HIT')
        db.add_all([a,b,c,trade(other,'private','2026-12-25 12:00:00')]); await db.flush()
        bid,cid = b.id,c.id
        await db.commit()
    e = PaperEngine()
    page = await e.get_history(uid,limit=1,offset=0)
    assert [row['id'] for row in page] == [cid]
    page = await e.get_history(uid,limit=1,offset=1)
    assert [row['id'] for row in page] == [bid]
    assert len(await e.get_history(uid,from_date='2026-12-25',to_date='2026-12-25')) == 2
    assert [row['id'] for row in await e.get_history(uid,status_filter='TARGET_HIT',search='25000.0')] == [bid]
    assert len(await e.get_history(uid,status_filter='CLOSED')) == 1


@pytest.mark.asyncio
async def test_persisted_debate_pages_not_limited_by_global_memory():
    await init_db()
    uid, other = await make_owner(), await make_owner()
    snap=MarketSnapshot(spot_price=25000,ema_20=25000,ema_50=25000,vwap=None,rsi=50)
    bull=BullAgentOutput(confidence=5,strike=25000,thesis='test',arguments=['test'])
    bear=BearAgentOutput(confidence=5,strike=25000,thesis='test',arguments=['test'])
    judge=JudgeAgentOutput(confidence=5,verdict='NO_TRADE',reasoning='test')
    e = DebateEngine()
    # No in-memory sessions at all: persisted rows still available and scoped.
    ids=[]
    async with async_session_factory() as db:
        for i,owner in enumerate([uid,other,uid]):
            sess=DebateSession(id=uuid.uuid4().hex,user_id=owner,timestamp=f'2026-12-25 10:00:0{i}',spot_price=25000,market_snapshot=snap,bull=bull,bear=bear,judge=judge)
            if owner==uid: ids.append(sess.id)
            db.add(DebateRecordModel(id=sess.id,user_id=owner,created_at=sess.timestamp,payload=sess.model_dump_json()))
        await db.commit()
    assert [x['id'] for x in await e.get_history_with_outcomes(limit=1,user_id=uid)]==[ids[1]]
    assert [x['id'] for x in await e.get_history_with_outcomes(limit=1,user_id=uid,offset=1)]==[ids[0]]
    assert await e.get_history_with_outcomes(user_id=None) == []


@pytest.mark.asyncio
async def test_google_does_not_link_unverified_password_account(monkeypatch):
    import auth
    await init_db()
    uid=await make_owner()
    async with async_session_factory() as db:
        existing=await db.get(UserModel,uid)
        email=existing.email
    class Client:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *_a, **_kw):
            return SimpleNamespace(status_code=200,json=lambda:{'aud':auth.GOOGLE_CLIENT_ID,'email_verified':True,'email':email,'sub':'test-subject'})
    monkeypatch.setattr(auth.httpx,'AsyncClient',Client)
    async with async_session_factory() as db:
        with pytest.raises(HTTPException) as exc:
            await auth.google_auth(auth.GoogleLoginRequest(credential='mock-id-token'),db)
        assert exc.value.status_code==409
    async with async_session_factory() as db:
        assert (await db.get(UserModel,uid)).google_id is None


@pytest.mark.asyncio
async def test_order_change_signal_does_not_reload_history(monkeypatch):
    import main
    monkeypatch.setattr(main.ws_manager,'active_connections',{object():42})
    send=AsyncMock()
    monkeypatch.setattr(main.ws_manager,'broadcast',send)
    read=AsyncMock(side_effect=AssertionError('should not read history'))
    monkeypatch.setattr(main.paper_engine,'get_state',read)
    await main._on_paper_trading_change(42)
    send.assert_awaited_once_with({'type':'ORDER_UPDATE','user_id':42,'refresh':True})
    read.assert_not_awaited()


def test_inactive_quota_buckets_drop_only_expired_attempts():
    from api_quota import RollingQuota
    q=RollingQuota({'quote':((1,1),(60,10)), 'historical':((1,2),(3600,100))})
    state={'historical': {'attempts':[1,4000], 'cooldown':9000, 'denied':4, 'rate_errors':3}}
    assert q.reserve(state,'quote',5000,priority=True) == 0
    assert state['historical'] == {'attempts':[4000], 'cooldown':9000, 'denied':4, 'rate_errors':3}


@pytest.mark.asyncio
async def test_price_tick_batches_multiple_positions_for_one_owner(monkeypatch):
    await init_db()
    uid=await make_owner()
    e=PaperEngine()
    await e.reset_portfolio(1000000,user_id=uid)
    common=dict(underlying='NIFTY',option_type='CE',side='BUY',order_type='MARKET',lots=1,price=100,current_ltp=100,stop_loss=50,target=200)
    for strike in (25000,25100):
        result=await e.place_order(dict(common,symbol=f'NIFTY31DEC99{strike}CE',strike=strike),user_id=uid,enforce_hours=False)
        assert result['status']=='EXECUTED'
    lock=AsyncMock(wraps=e._lock_portfolio); monkeypatch.setattr(e,'_lock_portfolio',lock)
    await e.update_market_prices({pid:110 for pid in e.active_positions})
    assert lock.await_count == 1
    assert len(e.active_positions) == 2
    assert all(p['current_ltp']==110 for p in e.active_positions.values())
