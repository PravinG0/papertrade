"""Offline regressions for V6.2 pure controls; no broker or database access."""
import asyncio
from contextlib import asynccontextmanager
import pytest
from api_quota import RollingQuota, QuotaExceeded, retry_after
from order_integrity import request_identity
from risk_budget import long_risk, budget_rejection
from config import require_active_index

@pytest.mark.parametrize('symbol',['BANKNIFTY','FINNIFTY','SENSEX','CRUDEOIL','UNKNOWN'])
def test_retired_instruments_rejected(symbol):
    with pytest.raises(ValueError): require_active_index(symbol)

def test_nifty_active():
    assert require_active_index('NIFTY')=='NIFTY'

def test_second_window():
    q=RollingQuota({'historical':((1,2),(60,20),(3600,100))}); d={}
    assert q.reserve(d,'historical',100)==0
    assert q.reserve(d,'historical',100.1)==0
    assert q.reserve(d,'historical',100.2)>0
    assert q.reserve(d,'historical',101.2)==0

def test_minute_window():
    q=RollingQuota({'historical':((1,2),(60,3),(3600,100))}); d={}
    for n in (100,102,104): assert q.reserve(d,'historical',n)==0
    assert q.reserve(d,'historical',106)==54
    assert q.reserve(d,'historical',161)==0

def test_hour_window():
    q=RollingQuota({'historical':((1,2),(60,3),(3600,3))});d={}
    for n in (100,200,300): assert q.reserve(d,'historical',n)==0
    assert q.reserve(d,'historical',400)==3300
    assert q.reserve(d,'historical',3701)==0

def test_priority_reservation():
    q=RollingQuota({'quote':((1,1),(60,5),(3600,50))}); d={}
    for n in (100,102,104,106): assert q.reserve(d,'quote',n)==0
    assert q.reserve(d,'quote',108)>0
    assert q.reserve(d,'quote',108,True)==0
    assert q.reserve(d,'quote',110,True)>0

def test_retry_after_not_truncated():
    assert retry_after({'Retry-After':'600'})==600
    assert retry_after({'Retry-After':'bad'},default=45)==45
    assert retry_after({'Retry-After':'Thu, 01 Jan 1970 00:10:00 GMT'},now=100)==500

def test_persistent_state_and_cooldown():
    state={}; now=[100.]
    @asynccontextmanager
    async def storage(): yield state
    async def run():
        q=RollingQuota({'quote':((1,1),(60,10))},storage=storage,clock=lambda:now[0]); await q.acquire('quote')
        await q.penalize('quote',600)
        restarted=RollingQuota(q.limits,storage=storage,clock=lambda:now[0]); now[0]=200
        with pytest.raises(QuotaExceeded): await restarted.acquire('quote',max_wait=0)
        assert restarted.summary(state)['quote']['cooldown_seconds']==500
        now[0]=701; await restarted.acquire('quote',max_wait=0)
    asyncio.run(run())

def test_order_identity_account_scope():
    a,fp=request_identity(1,'abc',{'lots':1,'symbol':'NIFTY'})
    assert request_identity(1,'abc',{'symbol':'NIFTY','lots':1})==(a,fp)
    assert request_identity(2,'abc',{'lots':1,'symbol':'NIFTY'})[0]!=a
    assert request_identity(1,'abc',{'lots':2,'symbol':'NIFTY'})==(a,request_identity(1,'abc',{'lots':2,'symbol':'NIFTY'})[1])
    assert request_identity(1,'abc',{'lots':2,'symbol':'NIFTY'})[1]!=fp
    assert len(a)<=64

@pytest.mark.parametrize('stop,expected',[(0,1005),(80,205),(110,5)])
def test_long_risk(stop,expected):
    assert long_risk(100,stop,10,lambda x,y:5)==expected

CFG={'max_risk_per_trade_inr':1000,'max_open_risk_inr':2500,'max_daily_loss_inr':3500,'min_confidence':8,'min_net_rr':1.5}
@pytest.mark.parametrize('risk,opened,pnl,reward,confidence,reason',[(1001,0,0,2000,9,'Per-trade'),(800,1800,0,1600,9,'Aggregate'),(800,200,-2600,1600,9,'Projected'),(800,0,0,1600,7,'confidence'),(800,0,0,1000,9,'reward/risk'),(800,0,0,1600,9,None)])
def test_all_risk_limits(risk,opened,pnl,reward,confidence,reason):
    out=budget_rejection(CFG,risk,opened,pnl,reward,confidence)
    assert (reason in out) if reason else out is None
