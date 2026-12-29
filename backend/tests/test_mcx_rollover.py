"""Offline exact MCX option-expiry rollover; no live calls, settings or orders."""
import copy,json
from datetime import datetime,timedelta
from unittest.mock import AsyncMock
import pytest
import mcx_ai,mcx_market
from config import settings
from test_mcx_v61 import storage
from mcx_market import CommodityContract,IST

JAN='2027-01-15'; FEB='2027-02-17'; MAR='2027-03-17'
JANF='CRUDEOIL19JAN27FUT'; FEBF='CRUDEOIL19FEB27FUT'; MARF='CRUDEOIL19MAR27FUT'
NOW=datetime(2027,1,15,10,0,tzinfo=IST)
MAP={JAN:JANF,FEB:FEBF,MAR:MARF}
def future(exp,symbol,token):return CommodityContract('CRUDEOIL',exp,0,'FUT','MCX',token,symbol,100,.1)
def option(exp,kind,token,lot=100):return CommodityContract('CRUDEOIL',exp,7800,kind,'MCX',token,f'CRUDEOIL{exp}7800{kind}',lot,.1)
FEB_CE=option(FEB,'CE','201');FEB_PE=option(FEB,'PE','202')
CONTRACTS=[future('2027-01-19',JANF,'100'),future('2027-02-19',FEBF,'200'),future('2027-03-19',MARF,'300'),
           option(JAN,'CE','101'),option(JAN,'PE','102'),FEB_CE,FEB_PE,option(MAR,'CE','301'),option(MAR,'PE','302')]

def freeze(monkeypatch,now=NOW):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return cls.fromtimestamp(now.timestamp(),tz=tz or IST)
    monkeypatch.setattr(mcx_ai,'datetime',Clock)

def ready(monkeypatch,mapping=MAP):
    monkeypatch.setattr(settings,'MCX_AUTO_EXECUTION_ENABLED',True)
    monkeypatch.setattr(settings,'MCX_SPECIFICATIONS_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',True)
    monkeypatch.setattr(settings,'MCX_SHADOW_ENABLED',False)
    monkeypatch.setattr(settings,'MCX_OPTION_FUTURE_MAP',json.dumps(mapping))
    monkeypatch.setattr(mcx_ai,'automatic_execution_verified',lambda:True)

def state():
    d=mcx_market._empty_mcx_ledger()
    mcx_market.activate_small_mcx_wallet(d,NOW-timedelta(days=1))
    d['ai_config']={**mcx_ai.default_config(),'enabled':True,'auto_execute':True,'future':JANF,'expiry':JAN,
                    'generation':'previous','max_trades':3,'lots':1,'interval':5,'next_run':NOW.isoformat()}
    return d

def mock_master(monkeypatch,contracts=CONTRACTS,loaded=True):
    from angel_service import angel_service
    from scrip_master import scrip_master
    ensure=AsyncMock(return_value=True)
    monkeypatch.setattr(angel_service,'ensure_contracts',ensure)
    monkeypatch.setattr(scrip_master,'_loaded_on',NOW.date() if loaded else (NOW-timedelta(days=1)).date())
    monkeypatch.setattr(scrip_master,'mcx_contracts',lambda:contracts)
    return ensure

@pytest.mark.asyncio
async def test_rollover_on_option_expiry_day_not_future_expiry(storage,monkeypatch):
    freeze(monkeypatch);ready(monkeypatch);ensure=mock_master(monkeypatch)
    storage['mcx-paper:1']=state()
    cfg=await mcx_ai.claim(1,True)
    assert cfg['future']==FEBF and cfg['expiry']==FEB
    assert cfg['generation']!='previous' and cfg['auto_execute'] and cfg['enabled']
    assert cfg['lots']==1 and cfg['max_trades']==3
    assert cfg['last_rollover']['from']=={'future':JANF,'expiry':JAN}
    assert cfg['last_rollover']['to']['future_expiry']=='2027-02-19'
    assert await mcx_ai.claim(1,True) is None
    assert ensure.await_count==1
    assert storage['mcx-paper:1']['cash_balance']==5000

@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected',[
    ('mapping-missing','no operator-verified'),('wrong-mapping','does not match'),('master-stale','current-day'),
    ('open','open or pending'),('pending','open or pending'),('invalid-lot','lots'),('unverified','operator verification')])
async def test_rollover_blocked_preserves_preferences(storage,monkeypatch,case,expected):
    freeze(monkeypatch);ready(monkeypatch)
    d=state();contracts=list(CONTRACTS);loaded=True
    if case=='mapping-missing': ready(monkeypatch,{JAN:JANF,MAR:MARF})
    if case=='wrong-mapping': ready(monkeypatch,{JAN:JANF,FEB:MARF})
    if case=='master-stale':loaded=False
    if case=='open':d['positions']=[{'id':'still-open'}]
    if case=='pending':d['pending_orders']=[{'id':'unresolved'}]
    if case=='invalid-lot':contracts=[c for c in contracts if c!=FEB_CE]+[option(FEB,'CE','201',10)]
    if case=='unverified':monkeypatch.setattr(settings,'MCX_CALENDAR_VERIFIED',False)
    ensure=mock_master(monkeypatch,contracts,loaded)
    storage['mcx-paper:1']=d
    assert await mcx_ai.claim(1,True) is None
    cfg=storage['mcx-paper:1']['ai_config']
    assert expected in cfg['rollover_wait_reason']
    assert cfg['enabled'] and cfg['auto_execute'] and cfg['future']==JANF and cfg['expiry']==JAN
    assert cfg['next_run']>NOW.isoformat()
    assert not cfg['lease_until']
    if case in ('open','pending','unverified'):ensure.assert_not_awaited()
    assert await mcx_ai.claim(1,True) is None  # cooldown prevents repeated requests

@pytest.mark.asyncio
async def test_inflight_lease_prevents_rollover_and_manual_selection_not_changed(storage,monkeypatch):
    freeze(monkeypatch);ready(monkeypatch);ensure=mock_master(monkeypatch)
    d=state();d['ai_config']['lease_until']=(NOW+timedelta(minutes=1)).isoformat()
    storage['mcx-paper:1']=d
    assert await mcx_ai.claim(1,True) is None
    ensure.assert_not_awaited()
    storage['mcx-paper:1']['ai_config']['lease_until']=None
    cfg=await mcx_ai.claim(1,False)
    assert cfg['future']==JANF and cfg['expiry']==JAN
    ensure.assert_not_awaited()

@pytest.mark.asyncio
async def test_configuration_race_never_overwrites_new_selection(storage,monkeypatch):
    freeze(monkeypatch);ready(monkeypatch)
    storage['mcx-paper:1']=state()
    async def race(cfg,now):
        live=storage['mcx-paper:1']['ai_config']
        live.update(generation='new-user-selection',future=MARF,expiry=MAR)
        return {'future':FEBF,'expiry':FEB}
    monkeypatch.setattr(mcx_ai,'_rollover_preflight',race)
    cfg=await mcx_ai.claim(1,True)
    assert cfg['future']==MARF and cfg['expiry']==MAR
    assert cfg['generation']=='new-user-selection' and not cfg.get('last_rollover')

@pytest.mark.asyncio
async def test_missing_mapping_retries_after_operator_verifies_next_series(storage,monkeypatch):
    freeze(monkeypatch);ready(monkeypatch,{JAN:JANF})
    mock_master(monkeypatch)
    storage['mcx-paper:1']=state()
    assert await mcx_ai.claim(1,True) is None
    ready(monkeypatch)
    freeze(monkeypatch,NOW+timedelta(minutes=6))
    cfg=await mcx_ai.claim(1,True)
    assert cfg['expiry']==FEB and cfg['rollover_wait_reason'] is None

@pytest.mark.asyncio
async def test_calendar_cutoff_preserves_preferences_and_blocks_schedule(storage,monkeypatch):
    freeze(monkeypatch,datetime(2027,3,15,10,0,tzinfo=IST));ready(monkeypatch)
    ensure=mock_master(monkeypatch)
    storage['mcx-paper:1']=state()
    assert await mcx_ai.claim(1,True) is None
    ensure.assert_not_awaited()
    status=await mcx_ai.status(1)
    assert not status['session_active'] and not status['execution_available']
    assert status['enabled'] and status['auto_execute']
    assert 'calendar validity' in status['rollover_wait_reason']

@pytest.mark.asyncio
async def test_actual_scheduled_paper_fill_after_rollover_preserves_caps(storage,monkeypatch):
    freeze(monkeypatch);ready(monkeypatch);mock_master(monkeypatch)
    storage['mcx-paper:1']=state()
    cfg=await mcx_ai.claim(1,True)
    build=AsyncMock(return_value={'id':'rolled-debate','timestamp':NOW.isoformat(),'verdict':'BUY CE','future':FEBF,'expiry':FEB,
        'market_snapshot':{},'quantitative_validation':{'eligible':True,'reasons':[]}})
    monkeypatch.setattr(mcx_ai,'build_debate',build)
    monkeypatch.setattr(mcx_ai,'execution_candidate',AsyncMock(return_value=(FEB_CE,10,8,16,
        {'eligible':True,'reasons':[],'metrics':{'net_risk':260},
         'quote_exchange_timestamp':NOW.isoformat(),'futures_exchange_timestamp':NOW.isoformat()})))
    monkeypatch.setattr('quant_engine.snapshot_frames_current',lambda *args: True)
    result=await mcx_ai.run(1,scheduled=True,claimed=cfg,future=JANF,expiry=JAN)
    build.assert_awaited_once_with(1,FEBF,FEB)
    assert result['execution']['status']=='FILLED'
    p=storage['mcx-paper:1']['positions'][0]
    assert p['expiry']==FEB and p['quantity']==100 and p['wallet_profile']==mcx_market.MCX_SMALL_PROFILE
    assert storage['mcx-paper:1']['cash_balance']==4000
