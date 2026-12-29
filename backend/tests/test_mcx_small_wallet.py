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
    state=await mcx_ai.configure(1,{**config,'max_trades':0})
    assert state['enabled'] and state['auto_execute'] and state['execution_available']
    assert state['max_trades']==0 and state['profile_limits']['max_trade_risk']==700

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
    # Cumulative loss no longer blocks an independently valid paper risk.
    await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,5,20,NOW,projected_risk=560)
    await mcx_market.settle_mcx_positions(1,{CONTRACT.token:5},now=NOW)
    state=await mcx_market.get_mcx_paper_state(1)
    assert state['cash_balance']==pytest.approx(5000+state['realized_pnl'],abs=.01)
    assert len(state['trades'])==2 and not state['positions']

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
    fake={'id':'fresh-debate','timestamp':NOW.isoformat(),'verdict':'BUY PE','future':FUTURE,'expiry':CONTRACT.expiry,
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
    await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,5,20,NOW,projected_risk=560)
    await mcx_market.settle_mcx_positions(1,{CONTRACT.token:5},now=NOW)
    for step in range(3):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,9,15,NOW,projected_risk=160)
        await mcx_market.settle_mcx_positions(1,{CONTRACT.token:16},now=NOW)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE,'clear_closed_trade_history':True})
    assert len(storage['mcx-paper:1']['trades'])==4

@pytest.mark.asyncio
async def test_reset_refuses_unclosed_history(storage,monkeypatch):
    freeze(monkeypatch); previous=old_wallet();previous['trades'][0].pop('closed_at')
    storage['mcx-paper:1']=copy.deepcopy(previous)
    with pytest.raises(ValueError,match='unresolved'):
        await mcx_ai.configure(1,{'wallet_profile':PROFILE,'clear_closed_trade_history':True})
    assert storage['mcx-paper:1']==previous

@pytest.mark.asyncio
async def test_mcx_continuous_virtual_balance_preserves_risk_and_legacy_cash(storage,monkeypatch):
    freeze(monkeypatch)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    for i in range(12):
        fill=await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,4,20,NOW,projected_risk=650)
        assert fill['status']=='FILLED'
        await mcx_market.settle_mcx_positions(1,{CONTRACT.token:4},now=NOW)
    state=await mcx_market.get_mcx_paper_state(1)
    assert len(state['trades'])==12 and state['cash_balance']<0
    assert state['cash_balance']==pytest.approx(5000+state['realized_pnl'],abs=.01)
    with pytest.raises(ValueError,match='₹700'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,3,20,NOW,projected_risk=750)
    assert len((await mcx_market.get_mcx_paper_state(1))['trades'])==12
    legacy={**mcx_market._empty_mcx_ledger(),'cash_balance':0}
    storage['mcx-paper:2']=legacy
    with pytest.raises(ValueError,match='Insufficient MCX paper cash'):
        await mcx_market.place_mcx_paper_order(2,CONTRACT,1,10,4,20,NOW,projected_risk=650)
    storage['mcx-champion:1']=legacy
    with pytest.raises(ValueError,match='Insufficient MCX paper cash'):
        await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,4,20,NOW,ledger='champion',projected_risk=650)

def test_primary_judge_keeps_data_and_mapping_checks_not_direction_votes():
    snap={'data_quality':{'status':'FULL'}, 'timeframes':{f:{'direction':'BEARISH','count':200,'last_start':100} for f in mcx_ai.FRAMES},
          'spot_fresh':True,'session_active':True,'data_status':'cached','spot_price':100,'option_mapping_verified':True,
          'supertrend_direction':'BEARISH'}
    assert mcx_ai.validate_primary_judge(snap,'BUY CE',6)['eligible']
    assert not mcx_ai.validate_direction(snap,'BUY CE',6)['eligible']
    for override in ({'option_mapping_verified':False},{'data_quality':{'status':'PARTIAL'}},{'spot_fresh':False},{'timeframes':{}},{'session_active':False}):
        assert not mcx_ai.validate_primary_judge({**snap,**override},'BUY CE',6)['eligible']
    assert not mcx_ai.validate_primary_judge(snap,'NO_TRADE',6)['eligible']

@pytest.mark.asyncio
async def test_mcx_monitor_uses_only_ws_mtm_and_rest_for_due_exit(storage,monkeypatch):
    freeze(monkeypatch);operator(monkeypatch)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    fill=await mcx_market.place_mcx_paper_order(1,CONTRACT,1,10,4,20,NOW,projected_risk=650)
    pid=fill['position']['id']
    import angel_service,scrip_master
    from unittest.mock import Mock
    service=angel_service.angel_service
    monkeypatch.setattr(service,'ensure_contracts',AsyncMock(return_value=True))
    monkeypatch.setattr(scrip_master.scrip_master,'mcx_contracts',lambda:[CONTRACT])
    monkeypatch.setattr(mcx_ai,'keys',AsyncMock(side_effect=lambda prefix:[k for k in storage if k.startswith(prefix)]))
    monkeypatch.setattr(service.stream,'watch',Mock())
    quotes=AsyncMock(return_value={})
    monkeypatch.setattr(service,'get_token_quotes',quotes)
    monkeypatch.setattr(service,'_quote_is_current',lambda q,age:True)
    monkeypatch.setattr(service,'_parse_exchange_quote_time',lambda q:NOW)
    await mcx_ai.monitor_once()
    assert quotes.await_count==1 and quotes.call_args.kwargs['websocket_only'] is True
    state=await mcx_market.get_mcx_paper_state(1)
    assert state['positions'][0]['quote_stale'] is True and state['positions'][0]['ltp']==10
    p=storage['mcx-paper:1']['positions'][0]
    p['exit_intent']={'reason':'STOP_LOSS_HIT','observed_at':NOW.isoformat(),'observed_price':4.,'symbol':CONTRACT.symbol}
    quote={'ltp':4.,'depth':{'buy':[{'price':4.}],'sell':[{'price':4.1}]}}
    quotes.reset_mock(side_effect=True)
    quotes.side_effect=[{}, {str(CONTRACT.token):quote}]
    await mcx_ai.monitor_once()
    assert quotes.await_count==2
    assert quotes.await_args_list[0].kwargs['websocket_only'] is True
    assert not quotes.await_args_list[1].kwargs.get('websocket_only',False)
    assert quotes.await_args_list[1].args[0]==[('MCX',str(CONTRACT.token))]
    state=await mcx_market.get_mcx_paper_state(1)
    assert not state['positions'] and state['trades'][0]['id']==pid


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario',['stale_lock','stale_commit','stale_retry','risk','expired_verdict'])
async def test_scheduled_freshness_retry_is_once_and_uncommitted(storage,monkeypatch,scenario):
    freeze(monkeypatch);operator(monkeypatch)
    await mcx_ai.configure(1,{'wallet_profile':PROFILE})
    await mcx_ai.configure(1,{'enabled':True,'auto_execute':True,'future':FUTURE,'expiry':CONTRACT.expiry})
    cfg=await mcx_ai.claim(1,True)
    fake={'id':'retry-debate','timestamp':(NOW-timedelta(seconds=181 if scenario=='expired_verdict' else 0)).isoformat(),
          'verdict':'BUY PE','future':FUTURE,'expiry':CONTRACT.expiry,
          'market_snapshot':{'small_capital_affordability':{'required_for_primary':True}},
          'quantitative_validation':{'eligible':True,'reasons':[]}}
    monkeypatch.setattr(mcx_ai,'build_debate',AsyncMock(return_value=fake))
    seen=[]
    def candidate(stale=False,entry=10):
        return (CONTRACT,entry,8,16,{'eligible':True,'reasons':[],'metrics':{'net_risk':750 if scenario=='risk' else 260},
              'quote_exchange_timestamp':(NOW-timedelta(seconds=60) if stale else NOW).isoformat(),
              'futures_exchange_timestamp':NOW.isoformat()})
    async def execute_candidate(result,lots,**kwargs):
        seen.append(kwargs)
        return candidate(stale=(scenario=='stale_retry' or scenario=='stale_lock' and not kwargs),
                         entry=10.1 if kwargs.get('websocket_only') else 10)
    monkeypatch.setattr(mcx_ai,'execution_candidate',execute_candidate)
    calls=0
    def current(*args):
        nonlocal calls
        calls+=1
        return calls != 2 if scenario=='stale_commit' else True
    monkeypatch.setattr('quant_engine.snapshot_frames_current',current)
    result=await mcx_ai.run(1,scheduled=True,claimed=cfg)
    state=await mcx_market.get_mcx_paper_state(1)
    if scenario in ('stale_lock','stale_commit'):
        assert result['execution']['status']=='FILLED'
        assert result['fill_freshness']['retry_count']==1
        assert result['fill_freshness']['outcome']=='FILLED'
        assert seen==[{}, {'websocket_only':True}]
        assert len(state['positions'])==1 and state['positions'][0]['entry_price']==10.1
        assert state['cash_balance']==3990.
        assert len([e for e in storage['mcx-paper:1']['wallet_events'] if e['event']=='ENTRY'])==1
    else:
        assert result['execution']['status']=='BLOCKED'
        assert not state['positions'] and state['cash_balance']==5000.
        assert seen==([{}, {'websocket_only':True}] if scenario=='stale_retry' else [{}])
        assert not [e for e in storage['mcx-paper:1']['wallet_events'] if e['event']=='ENTRY']
        if scenario=='stale_retry':
            assert result['fill_freshness']['outcome']=='BLOCKED'
