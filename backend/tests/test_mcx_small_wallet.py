"""Offline MCX-only capital profile, migration and scheduler entry integration."""
from datetime import datetime,timedelta
import copy,json
from unittest.mock import AsyncMock
import pytest
import mcx_ai, mcx_market
from config import settings
from test_mcx_v61 import storage,NOW,CONTRACT

PROFILE=mcx_market.MCX_SMALL_PROFILE
FUTURE='CRUDEOIL18DEC26FUT'

def old_wallet():
    return {**mcx_market._empty_mcx_ledger(),'cash_balance':999850.,
            'trades':[{'id':'old','entered_at':(NOW-timedelta(days=1)).isoformat(),
                       'closed_at':(NOW-timedelta(days=1)).isoformat(),'net_pnl':-150.,'source':'MANUAL'}],
            'debates':[{'id':'historic-debate'}], 'wallet_events':[{'event':'OLD'}]}

def freeze(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None): return cls.fromtimestamp(NOW.timestamp(),tz=tz or mcx_market.IST)
    monkeypatch.setattr(mcx_ai,'datetime',Clock)

def operator(monkeypatch):
    monkeypatch.setattr(settings,'MCX_AUTO_EXECUTION_ENABLED',True)
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_SHADOW_ENABLED',False)
    monkeypatch.setattr(settings,'MCX_OPTION_FUTURE_MAP',json.dumps({CONTRACT.expiry:FUTURE}))
    monkeypatch.setattr(mcx_ai,'automatic_execution_verified',lambda:True)

@pytest.mark.asyncio
async def test_explicit_idempotent_migration_retains_all_history(storage,monkeypatch):
    freeze(monkeypatch)
    before=old_wallet()
    storage['mcx-paper:1']=copy.deepcopy(before)
    status=await mcx_ai.configure(1,{'wallet_profile':PROFILE,'enabled':False,'auto_execute':False})
    state=await mcx_market.get_mcx_paper_state(1)
    assert state['initial_capital']==state['cash_balance']==5000
    assert state['realized_pnl']==0 and state['historical_realized_pnl']==-150
    assert state['trades']==before['trades']
    migrated=storage['mcx-paper:1']
    assert migrated['debates']==before['debates']
    assert migrated['wallet_events'][:-1]==before['wallet_events']
    assert migrated['wallet_profile']['prior_cash_balance']==999850
    assert not status['enabled'] and not status['auto_execute']
    await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    assert len(storage['mcx-paper:1']['wallet_events'])==2
    assert 'mcx-paper:2' not in storage

@pytest.mark.asyncio
@pytest.mark.parametrize('block',['position','enabled','lease'])
async def test_migration_refuses_existing_open_or_active_scheduler(storage,monkeypatch,block):
    freeze(monkeypatch)
    old=old_wallet()
    if block=='position': old['positions']=[{'id':'preserve-open'}]
    if block=='enabled': old['ai_config']={**mcx_ai.default_config(),'enabled':True}
    if block=='lease': old['ai_config']={**mcx_ai.default_config(),'lease_until':(NOW+timedelta(minutes=4)).isoformat()}
    storage['mcx-paper:1']=copy.deepcopy(old)
    with pytest.raises(ValueError,match='before activating'):
        await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    assert storage['mcx-paper:1']==old

@pytest.mark.asyncio
async def test_auto_config_requires_activation_verification_mapping_and_caps(storage,monkeypatch):
    freeze(monkeypatch);operator(monkeypatch)
    config={'enabled':True,'auto_execute':True,'future':FUTURE,'expiry':CONTRACT.expiry}
    with pytest.raises(ValueError,match='profile is activated'):
        await mcx_ai.configure(1,config)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',False)
    with pytest.raises(ValueError,match='commodity verification'): await mcx_ai.configure(1,config)
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',True)
    with pytest.raises(ValueError,match='exact operator'): await mcx_ai.configure(1,{**config,'future':'WRONG'})
    with pytest.raises(ValueError,match='exactly one'): await mcx_ai.configure(1,{**config,'lots':2})
    with pytest.raises(ValueError,match='maximum three'): await mcx_ai.configure(1,{**config,'max_trades':0})
    state=await mcx_ai.configure(1,config)
    assert state['enabled'] and state['auto_execute'] and state['execution_available']
    assert state['max_trades']==3

@pytest.mark.asyncio
async def test_real_paper_fill_and_cash_history_strict_caps(storage,monkeypatch):
    freeze(monkeypatch)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    # Standard CRUDEOIL lot 100. Premium ₹15 alone uses ₹1,500, fees put it over.
    with pytest.raises(ValueError,match='₹1,500'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,15,13,20,NOW,projected_risk=300)
    with pytest.raises(ValueError,match='exactly one'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,2,5,4,7,NOW,projected_risk=250)
    with pytest.raises(ValueError,match='contract tick'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,9.05,15,NOW,projected_risk=200)
    with pytest.raises(ValueError,match='₹700'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,3,15,NOW,projected_risk=750)
    fill=await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,8,16,NOW,projected_risk=260)
    assert fill['status']=='FILLED' and fill['position']['wallet_profile']==PROFILE
    assert fill['position']['quantity']==100 and fill['cash_balance']==4000
    with pytest.raises(ValueError,match='one open'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,8,16,NOW,projected_risk=260)
    result=await mcx_market.settle_mcx_positions(1,{CONTRACT.token:8},now=NOW)
    assert result['settled']==1
    with pytest.raises(ValueError,match='₹700'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,5,20,NOW,projected_risk=560)
    state=await mcx_market.get_mcx_paper_state(1)
    assert state['cash_balance']==pytest.approx(5000+state['realized_pnl'],abs=.01)
    assert len(state['trades'])==1 and not state['positions']

@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['allowed','stale','expired-futures','wrong-map','partial','unaffordable','stopped','legacy'])
async def test_scheduled_mcx_uses_actual_locked_paper_entry(storage,monkeypatch,case):
    freeze(monkeypatch);operator(monkeypatch)
    if case!='legacy':
        await mcx_ai.configure(1,{'wallet_profile':PROFILE})
        await mcx_ai.configure(1,{'enabled':True,'auto_execute':True,'future':FUTURE,'expiry':CONTRACT.expiry})
    else:
        storage['mcx-paper:1']={**mcx_market._empty_mcx_ledger(),'ai_config':{**mcx_ai.default_config(),
            'enabled':True,'auto_execute':True,'future':FUTURE,'expiry':CONTRACT.expiry}}
    cfg=await mcx_ai.claim(1,True); assert cfg
    if case=='stopped': await mcx_ai.configure(1,{'enabled':False,'auto_execute':False})
    if case=='wrong-map': monkeypatch.setattr(settings,'MCX_OPTION_FUTURE_MAP','{}')
    quote_stamp=(NOW-timedelta(seconds=60) if case=='stale' else NOW).isoformat()
    future_stamp=(NOW-timedelta(seconds=60) if case=='expired-futures' else NOW).isoformat()
    fake={'id':'fresh-debate','verdict':'BUY PE','future':FUTURE,'expiry':CONTRACT.expiry,
          'market_snapshot':{'data_quality':{'status':'PARTIAL','analysis_only':True}} if case=='partial' else {},
          'quantitative_validation':{'eligible':True,'reasons':[]}}
    monkeypatch.setattr(mcx_ai,'build_debate',AsyncMock(return_value=fake))
    candidate=AsyncMock(return_value=(CONTRACT,15 if case=='unaffordable' else 10,8,16,
        {'eligible':True,'reasons':[],'metrics':{'net_risk':260},'quote_exchange_timestamp':quote_stamp,'futures_exchange_timestamp':future_stamp}))
    monkeypatch.setattr(mcx_ai,'execution_candidate',candidate)
    monkeypatch.setattr('quant_engine.snapshot_frames_current',lambda *args:True)
    result=await mcx_ai.run(1,scheduled=True,claimed=cfg)
    if case=='allowed':
        assert result['execution']['status']=='FILLED'
        assert storage['mcx-paper:1']['positions'][0]['quantity']==100
        assert storage['mcx-paper:1']['cash_balance']==4000
    else:
        assert result['execution']['status']=='BLOCKED',result
        assert not storage['mcx-paper:1']['positions']
        if case=='partial': candidate.assert_not_awaited()
    assert storage['mcx-paper:1']['debates'][0]['id']=='fresh-debate'


@pytest.mark.asyncio
async def test_confirmed_closed_history_reset_is_idempotent_and_preserves_safety(storage,monkeypatch):
    freeze(monkeypatch)
    previous=old_wallet()
    previous['trades'][0].update(entered_at=NOW.isoformat(),closed_at=NOW.isoformat())
    storage['mcx-paper:1']=copy.deepcopy(previous)
    storage['mcx-paper:2']=copy.deepcopy(previous)
    storage['mcx-champion:1']=copy.deepcopy(previous)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE,'clear_closed_trade_history':True})
    wallet=storage['mcx-paper:1']
    assert wallet['trades']==[] and wallet['cash_balance']==5000
    assert wallet['debates']==previous['debates']
    assert wallet['wallet_profile']['prior_trade_count']==1
    assert wallet['wallet_profile']['prior_day_entries']==1
    assert wallet['wallet_profile']['prior_day_losses']==150
    assert storage['mcx-paper:2']==storage['mcx-champion:1']==previous
    with pytest.raises(ValueError,match='₹700'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,5,20,NOW,projected_risk=560)
    for step in range(2):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,9,15,NOW,projected_risk=160)
        await mcx_market.settle_mcx_positions(1,{CONTRACT.token:16},now=NOW)
    with pytest.raises(ValueError,match='maximum three'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,9,15,NOW,projected_risk=160)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE,'clear_closed_trade_history':True})
    assert len(storage['mcx-paper:1']['trades'])==2

@pytest.mark.asyncio
async def test_reset_refuses_unclosed_history(storage,monkeypatch):
    freeze(monkeypatch); previous=old_wallet();previous['trades'][0].pop('closed_at')
    storage['mcx-paper:1']=copy.deepcopy(previous)
    with pytest.raises(ValueError,match='unresolved'):
        await mcx_ai.configure(1,{'wallet_profile':PROFILE,'clear_closed_trade_history':True})
    assert storage['mcx-paper:1']==previous
