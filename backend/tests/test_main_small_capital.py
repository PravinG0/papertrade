from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from small_capital import main_wallet_entry_rejection

NOW=datetime(2026,12,28,13,0,tzinfo=ZoneInfo('Asia/Kolkata'))
ORDER=dict(side='BUY',stop_loss=16.,target=30.,quantity=65)
def guard(rows=(),price=20.,cash=5000.,order=None):
    return main_wallet_entry_rejection(order=order or ORDER,fill_price=price,cash=cash,existing_rows=rows,now=NOW,fee_fn=lambda b,s:50.)
def row(status='CLOSED',pnl=0,day=NOW):
    return SimpleNamespace(status=status,realized_pnl=pnl,created_at=day.isoformat(),closed_at=day.isoformat())

def test_small_main_position_and_loss_caps():
    assert guard() is None
    assert '₹1,500' in guard(price=23)
    assert 'cash' in guard(cash=1300)
    assert 'one open' in guard([row('ACTIVE')])
    assert 'three entries' in guard([row(),row(),row()])
    assert '₹700' in guard([row(pnl=-500)])
    assert guard([row(pnl=-1000,day=NOW-timedelta(days=1))]) is None
    assert 'blocked' in guard(order={**ORDER,'stop_loss':None})

@pytest.mark.asyncio
async def test_main_wallet_fill_uses_guard_and_isolated_entry_is_disabled():
    from database import init_db, async_session_factory, UserModel
    from paper_engine import PaperEngine
    from shadow_engine import primary_small_wallet_active, execute_small_capital_paper
    from uuid import uuid4
    await init_db()
    key=uuid4().hex
    async with async_session_factory() as session:
        user=UserModel(username=key,email=f'{key}@test.example',hashed_password='test')
        session.add(user);await session.flush();uid=user.id;await session.commit()
    e=PaperEngine()
    await e.reset_portfolio(5000,user_id=uid)
    assert await primary_small_wallet_active(uid)
    with pytest.raises(ValueError,match='main paper wallet is active'):
        await execute_small_capital_paper(uid,'deb-not-present')
    spec=dict(symbol='NIFTYTEST25000CE',underlying='NIFTY',strike=25000,option_type='CE',lots=1,lot_size=65,side='BUY',order_type='MARKET',price=25,current_ltp=25,stop_loss=20,target=35)
    rejected=await e.place_order(spec,user_id=uid,enforce_hours=False)
    assert rejected['status']=='REJECTED' and '₹1,500' in rejected['reject_reason']
    state=await e.get_state(uid)
    assert state['wallet']['cash_balance']==5000 and not state['positions']
    accepted=await e.place_order({**spec,'price':20,'current_ltp':20,'stop_loss':16,'target':30},user_id=uid,enforce_hours=False)
    assert accepted['status']=='EXECUTED'
    again=await e.place_order({**spec,'price':20,'current_ltp':20,'stop_loss':16,'target':30},user_id=uid,enforce_hours=False)
    assert again['status']=='REJECTED' and 'one open' in again['reject_reason']
