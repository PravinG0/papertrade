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
    # Exact ₹2,000.00 all-in (premium 1950 + fee 50 = 2000) is allowed when risk gate passes
    assert guard(price=30.0, order={**ORDER, 'stop_loss': 22.0, 'target': 42.0}) is None
    # ₹2,000.65 all-in (premium 1950.65 + fee 50) exceeds ₹2,000 and is rejected
    assert '₹2,000' in guard(price=30.01, order={**ORDER, 'stop_loss': 22.0, 'target': 42.0})
    assert 'cash' in guard(cash=1300)
    assert 'one open' in guard([row('ACTIVE')])
    assert 'three entries' in guard([row(),row(),row()])
    assert '₹700' in guard([row(pnl=-500)])
    assert guard([row(pnl=-1000,day=NOW-timedelta(days=1))]) is None
    assert 'blocked' in guard(order={**ORDER,'stop_loss':None})


def test_nifty_2000_budget_boundary_coherence_and_mcx_unchanged():
    from small_capital import POSITION_MAX, POSITION_PREFERRED, MAX_DAILY_LOSS, affordable_contracts
    from mcx_market import MCX_SMALL_POSITION_MAX
    from agents.judge_agent import build_judge_entry_context
    from debate_schemas import MarketSnapshot

    assert POSITION_MAX == 2000.0
    assert POSITION_PREFERRED == 1000.0
    assert MAX_DAILY_LOSS == 700.0
    assert MCX_SMALL_POSITION_MAX == 1500.0  # MCX cap preserved

    # Exact ₹2,000.00 vs ₹2,000.01 via main_wallet_entry_rejection
    exact_ok = main_wallet_entry_rejection(
        order=dict(side='BUY', stop_loss=25.0, target=40.0, quantity=65),
        fill_price=30.0, cash=5000.0, existing_rows=(), now=NOW, fee_fn=lambda b, s: 50.0,
    )
    assert exact_ok is None
    over_rejected = main_wallet_entry_rejection(
        order=dict(side='BUY', stop_loss=25.0, target=40.0, quantity=65),
        fill_price=30.0, cash=5000.0, existing_rows=(), now=NOW, fee_fn=lambda b, s: 50.01,
    )
    assert over_rejected is not None and '₹2,000' in over_rejected

    # affordable_contracts agrees with ₹2,000 all-in cap (1950+50=2000 included; 1950+51=2001 excluded)
    chain = {
        'data_source': 'live',
        'atm_strike': 25000,
        'expiry': {'date': '2026-12-31'},
        'chain': [
            {
                'lot_size': 65,
                'ce': {
                    'token': '1', 'symbol': 'NIFTY31DEC2625000CE', 'strike': 25000,
                    'bid': 29.8, 'ask': 30.0, 'ltp': 29.9, 'exchange_timestamp': NOW.isoformat(),
                },
                'pe': {
                    'token': '2', 'symbol': 'NIFTY31DEC2625000PE', 'strike': 25000,
                    'bid': 30.8, 'ask': 31.0, 'ltp': 30.9, 'exchange_timestamp': NOW.isoformat(),
                },
            },
        ],
    }
    found = affordable_contracts(chain, NOW, lambda b, s: 50.0)
    assert [c['symbol'] for c in found] == ['NIFTY31DEC2625000CE']
    assert found[0]['estimated_total_cost'] == 2000.0

    # Judge compact entry context uses exact same POSITION_MAX / POSITION_PREFERRED
    snap = MarketSnapshot(
        symbol='NIFTY', spot_price=25000.0, atm_strike=25000.0,
        ema_20=24990.0, ema_50=24980.0, vwap=24995.0, rsi=55.0, atr=100.0,
        timestamp=NOW.isoformat(), option_expiry='2026-12-31',
        affordable_contracts=[
            {'symbol': 'A', 'option_type': 'CE', 'strike': 25000, 'bid': 14.0, 'ask': 14.1, 'estimated_total_cost': 1000.0},
            {'symbol': 'B', 'option_type': 'CE', 'strike': 25000, 'bid': 29.8, 'ask': 30.0, 'estimated_total_cost': 2000.0},
            {'symbol': 'C', 'option_type': 'CE', 'strike': 25000, 'bid': 30.8, 'ask': 31.0, 'estimated_total_cost': 2001.0},
        ],
    )
    ctx = build_judge_entry_context(snap)
    assert [c['budget_fit'] for c in ctx['contracts']] == ['within_preferred', 'within_max', 'over_max']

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
    spec=dict(symbol='NIFTYTEST25000CE',underlying='NIFTY',strike=25000,option_type='CE',lots=1,lot_size=65,side='BUY',order_type='MARKET',price=32,current_ltp=32,stop_loss=25,target=45)
    rejected=await e.place_order(spec,user_id=uid,enforce_hours=False)
    assert rejected['status']=='REJECTED' and '₹2,000' in rejected['reject_reason']
    state=await e.get_state(uid)
    assert state['wallet']['cash_balance']==5000 and not state['positions']
    accepted=await e.place_order({**spec,'price':28,'current_ltp':28,'stop_loss':22,'target':40},user_id=uid,enforce_hours=False)
    assert accepted['status']=='EXECUTED'
    again=await e.place_order({**spec,'price':28,'current_ltp':28,'stop_loss':22,'target':40},user_id=uid,enforce_hours=False)
    assert again['status']=='REJECTED' and 'one open' in again['reject_reason']

@pytest.mark.asyncio
async def test_continuous_nifty_main_paper_wallet_keeps_losses_and_allows_negative_cash():
    from database import init_db, async_session_factory, UserModel
    from paper_engine import PaperEngine
    from small_capital import continuous_nifty_paper
    from uuid import uuid4
    await init_db()
    key=uuid4().hex
    async with async_session_factory() as session:
        user=UserModel(username=key,email=f'{key}@test.example',hashed_password='test')
        session.add(user);await session.flush();uid=user.id;await session.commit()
    e=PaperEngine()
    await e.reset_portfolio(5000,user_id=uid)
    assert continuous_nifty_paper(5000,'NIFTY','BUY')
    assert not continuous_nifty_paper(5000,'MCX','BUY')
    assert not continuous_nifty_paper(5000,'NIFTY','SELL')
    assert not continuous_nifty_paper(6000,'NIFTY','BUY')
    spec=dict(underlying='NIFTY',option_type='PE',lots=1,lot_size=65,side='BUY',order_type='MARKET',price=20,current_ltp=20,stop_loss=16,target=30)
    for i in range(11):
        strike=25000+i*50
        order={**spec,'strike':strike,'symbol':f'NIFTYTEST{strike}PE'}
        fill=await e.place_order(order,user_id=uid,enforce_hours=False)
        assert fill['status']=='EXECUTED',fill
        if i==8:
            state=await e.get_state(uid)
            assert state['wallet']['cash_balance']<0
            assert state['positions']
        await e.exit_position(fill['position_id'],exit_price=10,reason='MANUAL_EXIT',user_id=uid)
    state=await e.get_state(uid)
    wallet=state['wallet']
    assert wallet['initial_capital']==5000
    assert wallet['cash_balance']< -2000
    assert wallet['net_liquidation_value']==wallet['cash_balance']
    assert wallet['account_net_pnl']==round(wallet['cash_balance']-5000,2)
    assert wallet['current_cycle_trade_pnl']==wallet['account_net_pnl']
    # There is no top-up or reset; position budget and protection still apply.
    bad=await e.place_order({**spec,'strike':26000,'symbol':'NIFTYTEST26000PE','price':35,'current_ltp':35,'stop_loss':28,'target':45},user_id=uid,enforce_hours=False)
    assert bad['status']=='REJECTED' and '₹2,000' in bad['reject_reason']
    assert len(await e.get_history(user_id=uid))==11


def test_continuous_main_guard_retains_per_trade_limits_and_other_profiles():
    from risk_budget import budget_rejection
    rows=[row(pnl=-500)]*15
    assert main_wallet_entry_rejection(order=ORDER,fill_price=20,cash=-2000,existing_rows=rows,now=NOW,fee_fn=lambda b,s:50.,continuous_paper=True) is None
    assert 'one open' in main_wallet_entry_rejection(order=ORDER,fill_price=20,cash=-2000,existing_rows=[row('ACTIVE')],now=NOW,fee_fn=lambda b,s:50.,continuous_paper=True)
    assert 'per-trade' in main_wallet_entry_rejection(order={**ORDER,'stop_loss':1},fill_price=20,cash=-2000,existing_rows=rows,now=NOW,fee_fn=lambda b,s:50.,continuous_paper=True)
    cfg=dict(max_risk_per_trade_inr=700,max_open_risk_inr=700,max_daily_loss_inr=700,min_confidence=7,min_net_rr=1.5)
    assert budget_rejection(cfg,200,0,-7000,500,8,enforce_daily_loss=False) is None
    assert 'daily loss' in budget_rejection(cfg,200,0,-7000,500,8)
    assert 'Per-trade' in budget_rejection(cfg,701,0,-7000,1500,8,enforce_daily_loss=False)


def test_auto_count_removed_only_when_explicitly_unlimited():
    from adaptive_memory import execution_rejection
    entries=[dict(id=str(i),created_at=NOW.isoformat(),underlying='NIFTY',strike=25000+i*50,option_type='PE') for i in range(9)]
    ids={r['id'] for r in entries}
    assert 'Daily auto-trade cap' in execution_rejection(entries,ids,NOW,'NIFTY',25900,'PE',5,30)
    assert execution_rejection(entries,ids,NOW,'NIFTY',25900,'PE',None,30) is None
    entries.append(dict(id='stop',closed_at=NOW.isoformat(),exit_reason='STOP_LOSS_HIT',underlying='NIFTY',strike=25900,option_type='PE'))
    assert 'Repeat-strike' in execution_rejection(entries,ids,NOW,'NIFTY',25900,'PE',None,30)
