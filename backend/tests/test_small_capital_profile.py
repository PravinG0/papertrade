from datetime import datetime,time
from zoneinfo import ZoneInfo
from small_capital import affordable_contracts,validate_candidate,portfolio_reasons
from quant_engine import expected_starts

NOW=datetime(2026,12,28,11,0,tzinfo=ZoneInfo('Asia/Kolkata'))
def bounds(d): return (time(9,15),time(15,30))
def fee(b,s): return 50
def contract():
    return dict(symbol="NIFTY123CE",token="1",strike=25000,option_type="CE",bid=19.9,ask=20,ltp=20,exchange_timestamp=NOW.isoformat())

def candidates():
    return affordable_contracts(dict(data_source='live',expiry={'date':'2026-12-29'},lot_size=65,atm_strike=25000,chain=[{'ce':contract()}]),NOW,fee)

def snapshot():
    return dict(data_status='live',spot_fresh=True,session_active=True,
                affordable_contracts=candidates(),
                timeframes={f:dict(quality='FULL',last_start=expected_starts(NOW,f,bounds,1)[0],direction='BEARISH')
                            for f in ('5m','15m')})
def proposal():
    return dict(verdict='BUY CE',recommended_strike=25000,entry_price=20.,stop_loss=17.,target=30.)
def quote():
    return dict(**contract(),expiry='2026-12-29',lot_size=65)

def test_affordable_and_opposing_trends_warning_only():
    assert candidates()[0]['estimated_total_cost']==1350
    result=validate_candidate(snapshot(),proposal(),quote(),NOW,bounds,fee,True)
    assert result['eligible'],result
    assert result['warnings']
    assert result['net_risk']<700

def test_wrong_quote_and_recorded_never_eligible():
    q=quote(); q['lot_size']=130
    assert not validate_candidate(snapshot(),proposal(),q,NOW,bounds,fee,True)['eligible']
    s=snapshot();s['data_status']='recorded_test'
    assert not validate_candidate(s,proposal(),quote(),NOW,bounds,fee,True)['eligible']

def test_daily_emergency_risk_and_trade_cap():
    v=dict(estimated_total_cost=1400,net_risk=250)
    rows=[dict(status='CLOSED',net_pnl=-500,entered_at=NOW.isoformat(),closed_at=NOW.isoformat())]
    assert any('emergency' in r for r in portfolio_reasons(rows,v,NOW))
    assert any('Three' in r for r in portfolio_reasons(rows*3,v,NOW))
    assert not portfolio_reasons([],v,NOW)

import pytest
from types import SimpleNamespace
from contextlib import asynccontextmanager

@pytest.mark.asyncio
async def test_explicit_entry_only_isolated_wallet_and_no_duplicate(monkeypatch):
    import shadow_engine,debate_engine,mcx_storage,config
    from unittest.mock import AsyncMock
    monkeypatch.setattr(shadow_engine, 'primary_small_wallet_active', AsyncMock(return_value=False))
    from angel_service import angel_service
    from replay_engine import replay_engine
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return NOW
    monkeypatch.setattr(shadow_engine,'datetime',Frozen)
    monkeypatch.setattr(config,'get_session_bounds',lambda n:bounds(n))
    monkeypatch.setattr(config.settings,'NSE_SHADOW_ENABLED',False)
    sess=SimpleNamespace(id='owned',user_id=1,symbol='NIFTY',timestamp=NOW.isoformat(),
        market_snapshot=SimpleNamespace(model_dump=snapshot),original_judge_proposal=proposal(),
        bull=SimpleNamespace(analysis_source='gemini'),bear=SimpleNamespace(analysis_source='gemini'),
        judge=SimpleNamespace(analysis_source='gemini'))
    monkeypatch.setattr(debate_engine.DebateEngine,'get_instance',classmethod(lambda cls:SimpleNamespace(get_debate_history=lambda n:[sess])))
    async def fake_quote(*args,**kwargs): return quote()
    monkeypatch.setattr(angel_service,'get_option_quote',fake_quote)
    ledgers={}
    @asynccontextmanager
    async def edit(key,default):
        yield ledgers.setdefault(key,default())
    monkeypatch.setattr(mcx_storage,'edit',edit)
    assert not replay_engine.is_replaying
    with pytest.raises(ValueError,match='owned'): await shadow_engine.execute_small_capital_paper(2,'owned')
    result=await shadow_engine.execute_small_capital_paper(1,'owned')
    assert result['paper_only']
    assert result['trade']['quantity']==65
    assert result['small_capital']['initial_capital']==5000
    assert result['small_capital']['available_cash']<5000
    assert set(ledgers)=={'shadow-ledger:1'}
    assert not ledgers['shadow-ledger:1']['champion_trades']
    assert not ledgers['shadow-ledger:1']['challenger_trades']
    with pytest.raises(ValueError,match='already'): await shadow_engine.execute_small_capital_paper(1,'owned')
    # Actual verified exit price qualifies stop settlement even with legacy flag off.
    count=await shadow_engine.update_shadow_positions(1,{result['trade']['id']:16.5})
    assert count==1
    assert ledgers['shadow-ledger:1']['small_capital_trades'][0]['status']=='CLOSED'
