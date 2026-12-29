from types import SimpleNamespace
import uuid
import pytest
import httpx
from database import init_db, async_session_factory, UserModel, DebateRecordModel
from debate_schemas import DebateSession, MarketSnapshot, BullAgentOutput, BearAgentOutput, JudgeAgentOutput
from main import app, get_current_user
from debate_engine import debate_engine

@pytest.mark.asyncio
async def test_latest_and_history_share_persisted_current_owner_record(monkeypatch):
    await init_db()
    async with async_session_factory() as db:
        owners = [UserModel(username=f'qa_{uuid.uuid4().hex}', email=f'{uuid.uuid4().hex}@example.test',
                           hashed_password='test') for _ in range(2)]
        db.add_all(owners)
        await db.flush()
        uid, other = (u.id for u in owners)
        def make(owner, minute, symbol='NIFTY'):
            return DebateSession(id=uuid.uuid4().hex, user_id=owner, symbol=symbol,
                timestamp=f'2026-12-28 11:{minute}:00', spot_price=25000,
                market_snapshot=MarketSnapshot(spot_price=25000,ema_20=25000,ema_50=25000,vwap=None,rsi=50),
                bull=BullAgentOutput(confidence=5,strike=25000,thesis='test',arguments=['test']),
                bear=BearAgentOutput(confidence=5,strike=25000,thesis='test',arguments=['test']),
                judge=JudgeAgentOutput(confidence=5,verdict='NO_TRADE',reasoning='test'))
        old, latest, private, other_symbol = make(uid,'00'), make(uid,'06'), make(other,'07'), make(uid,'08','BANKNIFTY')
        for item in (old, latest, private, other_symbol):
            db.add(DebateRecordModel(id=item.id,user_id=item.user_id,symbol=item.symbol,
                   created_at=item.timestamp,payload=item.model_dump_json()))
        await db.commit()
    monkeypatch.setattr(debate_engine, '_history', [old])
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            reply = await client.get('/api/debate/latest',params={'symbol':'NIFTY'})
            assert reply.status_code == 200
            assert reply.json()['id'] == latest.id
            history = await client.get('/api/debate/history')
            assert history.status_code == 200
            assert next(item for item in history.json() if item['symbol']=='NIFTY')['id'] == latest.id
            assert private.id not in [item['id'] for item in history.json()]
            assert (await client.get('/api/debate/latest')).json()['id'] == other_symbol.id
            assert debate_engine._history == [old]  # no change to execution cache
    finally:
        app.dependency_overrides.pop(get_current_user,None)
