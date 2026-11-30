"""Offline regressions; mock storage is not PostgreSQL concurrency certification."""
from datetime import datetime, date, time, timedelta
from types import SimpleNamespace
import asyncio
import pytest
from completed_cache import completed,current,retain,IST
from exit_monitor import trigger_reason,executable_side,exit_due
from mcx_exit_monitor import record_trigger,exact_contract
from mcx_market import place_mcx_paper_order,settle_mcx_positions
from token_budget import estimated_input,reserve,reconcile,summary
from market_push import selection,snapshot
from broker_stream import BrokerStream
from test_mcx_v61 import storage,CONTRACT,NOW

DAY=date(2026,11,27)
START=datetime.combine(DAY,time(9,15),IST)
def bounds(d):
    if isinstance(d,datetime): d=d.date()
    return (time(9,15),time(15,30)) if d.weekday()<5 else None

def bar(t,close=100):
    return {'time':int(t.timestamp()),'open':100,'high':101,'low':99,'close':close,'volume':10}

@pytest.mark.parametrize('sec,expected',[(59,0),(60,0),(61,0),(62,1),(63,1)])
def test_completed_publication_boundary(sec,expected):
    assert len(completed([bar(START)],START+timedelta(seconds=sec),'ONE_MINUTE',bounds))==expected

def test_cache_invalidates_at_next_completed_boundary():
    rows=[bar(START)]
    assert current(rows,START+timedelta(seconds=70),'ONE_MINUTE',bounds)
    assert not current(rows,START+timedelta(seconds=122),'ONE_MINUTE',bounds)

def test_completed_rejects_future_misaligned_and_invalid():
    rows=[bar(START),bar(START+timedelta(seconds=30)),bar(START+timedelta(minutes=3)),bar(START+timedelta(minutes=1),close=200)]
    assert completed(rows,START+timedelta(minutes=2,seconds=2),'ONE_MINUTE',bounds)==[bar(START)]

def test_daily_only_after_session_close():
    row=bar(START)
    assert not completed([row],START,'ONE_DAY',bounds)
    assert completed([row],START.replace(hour=15,minute=30,second=2),'ONE_DAY',bounds)==[row]

def test_derived_cache_bounded():
    data={}
    for i in range(20): retain(data,str(i),[bar(START)]*600,1)
    assert len(data)<=16 and sum(len(r['rows']) for r in data.values())<=8000 and '19' in data

@pytest.mark.parametrize('side,price,reason',[('BUY',80,'STOP_LOSS_HIT'),('BUY',130,'TARGET_HIT'),('BUY',100,None),('SELL',130,'STOP_LOSS_HIT'),('SELL',80,'TARGET_HIT')])
def test_executable_side_trigger(side,price,reason):
    assert trigger_reason({'side':side,'stop_loss':90 if side=='BUY' else 120,'target':120 if side=='BUY' else 90},price)==reason

def test_crossed_book_not_executable():
    assert executable_side({'depth':{'buy':[{'price':102}],'sell':[{'price':100}]}},'BUY') is None

def test_squareoff_survives_session_close():
    p={'created_at':START.isoformat()}
    assert exit_due(p,START+timedelta(days=1),None)
    assert exit_due(p,START.replace(hour=15,minute=20),bounds(DAY))
    assert not exit_due(p,START,bounds(DAY))

@pytest.mark.asyncio
async def test_mcx_concurrent_request_retries(storage):
    async def buy():return await place_mcx_paper_order(1,CONTRACT,1,100,90,130,NOW,request_id='stable-123',fingerprint='same')
    a,b=await asyncio.gather(buy(),buy())
    assert a==b and len(storage['mcx-paper:1']['positions'])==1
    with pytest.raises(ValueError,match='different'):await place_mcx_paper_order(1,CONTRACT,1,100,90,130,NOW,request_id='stable-123',fingerprint='different')
    await settle_mcx_positions(1,{'123':140},now=NOW)
    assert await buy()==a and not storage['mcx-paper:1']['positions']

@pytest.mark.asyncio
async def test_mcx_first_crossing_persisted_through_rebound(storage):
    a=await place_mcx_paper_order(1,CONTRACT,1,100,90,130,NOW)
    p=a['position'];d=storage['mcx-paper:1']; evidence={'reason':'STOP_LOSS_HIT','observed_price':80,'observed_at':(NOW+timedelta(seconds=1)).isoformat(),'symbol':p['symbol']}
    assert record_trigger(d,p['id'],evidence)
    assert record_trigger(d,p['id'],{**evidence,'reason':'TARGET_HIT','observed_price':140})
    await settle_mcx_positions(1,{'123':105},now=NOW+timedelta(seconds=2))
    t=d # storage fixture replaces dict on edit; reread
    trade=storage['mcx-paper:1']['trades'][0]
    assert trade['exit_reason']=='STOP_LOSS_HIT' and trade['exit_price']==105

def test_mcx_contract_identity():
    p={'symbol':CONTRACT.symbol,'token':CONTRACT.token,'expiry':CONTRACT.expiry,'lot_size':CONTRACT.lot_size,'option_type':CONTRACT.option_type}
    assert exact_contract(p,[CONTRACT],NOW)==CONTRACT
    assert not exact_contract({**p,'token':'987'},[CONTRACT],NOW)
    assert not exact_contract(p,[CONTRACT],NOW+timedelta(days=90))

def test_token_weight_and_window():
    d={};a=reserve(d,100,600,1000);assert a
    assert not reserve(d,101,401,1000)
    reconcile(d,a,200)
    assert reserve(d,102,800,1000)
    assert summary(d,1000,102)['used_or_reserved']==1000
    assert summary(d,1000,163)['used_or_reserved']==0

def test_text_token_estimate_refuses_unknown_input():
    assert estimated_input('abc',{'system_instruction':'xyz'})==262
    with pytest.raises(ValueError):estimated_input([{'text':'abc'}],{})

def test_push_exact_symbol_token_and_expiry():
    m=SimpleNamespace(mcx_contracts=lambda:[CONTRACT],by_symbol=lambda s:None)
    row={'exchange':'MCX','symbol':CONTRACT.symbol,'token':CONTRACT.token}
    assert selection([row],m,DAY.isoformat())=={('MCX','123'):CONTRACT.symbol}
    assert not selection([{**row,'token':'999'}],m,DAY.isoformat())
    assert not selection([row],m,'2027-01-01')
    with pytest.raises(ValueError):selection([row]*126,m,DAY.isoformat())

def test_push_rejects_stale_and_closed_market():
    now=START+timedelta(minutes=10)
    q={'_feed_epoch':now.timestamp()-1,'ltp':100,'exchFeedTime':now.isoformat()}
    stream=SimpleNamespace(connected=True,get=lambda *a,**k:q)
    wanted={('NFO','123'):'TEST'}
    assert len(snapshot(stream,wanted,now,bounds,bounds,10))==1
    q['_feed_epoch']-=20
    assert not snapshot(stream,wanted,now,bounds,bounds,10)
    assert not snapshot(stream,wanted,now,lambda _:None,bounds,10)

def test_observed_candle_reconciliation_never_promotes():
    stream=BrokerStream(None,False)
    k=(('NSE','123'),'1m')
    stream.observed_completed[k]=[bar(START,100)]
    stream.reconcile_completed('NSE','123','ONE_MINUTE',[bar(START,101)])
    assert stream.reconciled_bars==1 and stream.observed_mismatches==1 and k not in stream.observed_completed


@pytest.mark.asyncio
async def test_scheduler_releases_slot_when_debate_fails(monkeypatch):
    from database import init_db
    from scheduler import DebateScheduler
    import debate_engine as de_mod

    await init_db()
    sched = DebateScheduler(user_id=9876)
    sched.symbol = "NIFTY"
    sched.interval_minutes = 5

    calls = 0
    async def fake_run_debate(symbol="NIFTY", user_id=None, progress_cb=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("Invalid Token")
        return SimpleNamespace(id="deb-ok", bull=SimpleNamespace(analysis_source="gemini"), bear=SimpleNamespace(analysis_source="gemini"), judge=SimpleNamespace(verdict="NO_TRADE", analysis_source="gemini"))

    monkeypatch.setattr(de_mod.debate_engine, "run_debate", fake_run_debate)

    # First run fails -> slot must be released
    await sched._run_cycle()
    assert sched.run_count == 0
    assert "failed" in sched.status_text.lower()

    # Second run in the same interval bucket must NOT say "Slot already claimed"
    await sched._run_cycle()
    assert sched.run_count == 1
    assert "Slot already claimed" not in sched.status_text

    # Third run in the same interval bucket after SUCCESS must be guarded
    await sched._run_cycle()
    assert sched.run_count == 1
    assert "Slot already claimed" in sched.status_text


def test_gemini_role_model_config():
    from config import gemini_models_for_role
    assert gemini_models_for_role("bull") == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert gemini_models_for_role("bear") == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert gemini_models_for_role("judge") == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert gemini_models_for_role("review") == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert gemini_models_for_role("report") == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]


@pytest.mark.asyncio
async def test_gemini_503_fallback_and_429_circuit_breaker(monkeypatch):
    import gemini_gateway
    from api_quota import QuotaExceeded

    gemini_gateway._model_state.clear()
    gemini_gateway.quota.state.clear()
    monkeypatch.setattr(gemini_gateway.settings, "GEMINI_API_KEY", "test-key")

    class FakeResp:
        text = '{"ok": true}'
        usage_metadata = SimpleNamespace(prompt_token_count=120, candidates_token_count=30, total_token_count=150)

    def fake_gen_503(**kwargs):
        if kwargs["model"] == "gemini-3.1-flash-lite":
            raise RuntimeError("503 UNAVAILABLE")
        return FakeResp()

    fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_gen_503))

    # Primary 503 opens circuit & fallback succeeds
    with pytest.raises(RuntimeError, match="503"):
        await gemini_gateway.generate(fake_client, model="gemini-3.1-flash-lite", contents="hello")
    assert await gemini_gateway.can_use_model("gemini-3.1-flash-lite") is False

    resp = await gemini_gateway.generate(fake_client, is_fallback=True, model="gemini-3.5-flash-lite", contents="hello")
    assert resp.text == '{"ok": true}'

    # 429 on 3.5-flash-lite opens 60s circuit & penalizes quota
    def fake_gen_429(**kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    fake_client_429 = SimpleNamespace(models=SimpleNamespace(generate_content=fake_gen_429))
    with pytest.raises(RuntimeError, match="429"):
        await gemini_gateway.generate(fake_client_429, model="gemini-3.5-flash-lite", contents="hello")

    # Now both Bull candidates (3.1-flash-lite and 3.5-flash-lite) are in cooldown -> check_debate_quota rejects
    with pytest.raises(QuotaExceeded, match="Insufficient Gemini quota"):
        await gemini_gateway.check_debate_quota(("bull",))

    statuses = {row["model"]: row for row in await gemini_gateway.models_status()}
    assert statuses["gemini-3.1-flash-lite"]["circuit_open"] is True
    assert statuses["gemini-3.5-flash-lite"]["fallback_count"] == 1
    assert statuses["gemini-3.5-flash-lite"]["success_count"] == 1
    assert statuses["gemini-3.5-flash-lite"]["failure_count"] == 1


@pytest.mark.asyncio
async def test_gemini_pt_daily_rollover_and_debate_job_dedup(monkeypatch):
    import gemini_gateway
    from debate_engine import DebateEngine

    assert gemini_gateway.PT.key == "America/Los_Angeles"
    row = gemini_gateway._prune_model_row({"day_date": "1999-01-01", "rpd_used": 99}, 1000.0, gemini_gateway._today_pt())
    assert row["rpd_used"] == 0

    engine = DebateEngine()
    engine._jobs = {}

    async def fake_run(symbol="NIFTY", user_id=None, progress_cb=None):
        if progress_cb:
            progress_cb("FETCHING_MARKET_DATA", {"snapshot_sec": 0.1})
            progress_cb("BULL_ANALYZING", {})
        await asyncio.sleep(0.05)
        return SimpleNamespace(id="deb-job-1", symbol=symbol, user_id=user_id)

    monkeypatch.setattr(engine, "run_debate", fake_run)
    j1 = await engine.start_debate_job("NIFTY", user_id=42)
    j2 = await engine.start_debate_job("NIFTY", user_id=42)
    assert j1["job_id"] == j2["job_id"]  # duplicate active request returns same job
    assert engine.get_debate_job(j1["job_id"], user_id=99) is None  # user isolation

    await asyncio.sleep(0.12)
    done = engine.get_debate_job(j1["job_id"], user_id=42)
    assert done["status"] == "COMPLETED"
    assert done["stage"] == "COMPLETED"
    assert done["session"].id == "deb-job-1"


def test_aggregate_candles_from_5m():
    from completed_cache import aggregate_candles

    # Build 12 consecutive 5m bars from 09:15 to 10:15 (1 full 1h bar = 12 bars; 4 full 15m bars = 3 each)
    bars_5m = []
    for i in range(12):
        dt = START + timedelta(minutes=5 * i)
        bars_5m.append({
            "time": int(dt.timestamp()),
            "open": 25000.0 + i,
            "high": 25010.0 + i,
            "low": 24990.0 + i,
            "close": 25005.0 + i,
            "volume": 100.0,
        })

    agg_15m = aggregate_candles(bars_5m, 15, bounds)
    assert len(agg_15m) == 4
    assert agg_15m[0]["open"] == 25000.0
    assert agg_15m[0]["high"] == 25012.0
    assert agg_15m[0]["low"] == 24990.0
    assert agg_15m[0]["close"] == 25007.0
    assert agg_15m[0]["volume"] == 300.0

    agg_1h = aggregate_candles(bars_5m, 60, bounds)
    assert len(agg_1h) == 1
    assert agg_1h[0]["volume"] == 1200.0

    # Drop one 5m bar -> incomplete 1h bucket must NOT be fabricated
    incomplete = bars_5m[:-1]
    assert len(aggregate_candles(incomplete, 60, bounds)) == 0
    assert len(aggregate_candles(incomplete, 15, bounds)) == 3


def test_historical_readiness_states():
    import time as _time
    from angel_service import AngelService
    svc = AngelService()
    svc._candle_cooldown_until = _time.time() + 10.0
    svc._last_candle_error = "HTTP_403"
    rows = svc.historical_readiness("NIFTY")
    assert [r["timeframe"] for r in rows] == ["1m", "5m", "15m", "1h", "1d"]
    assert all(r["status"] == "BROKER COOLDOWN" for r in rows)
    assert all(r["required"] == 50 for r in rows)

@pytest.mark.asyncio
async def test_scheduler_and_manual_share_one_job(monkeypatch):
    from debate_engine import DebateEngine
    engine=DebateEngine()
    engine._jobs={}
    release=asyncio.Event()
    calls=[]
    async def fake_run(symbol='NIFTY', user_id=None, progress_cb=None):
        calls.append(symbol)
        await release.wait()
        return SimpleNamespace(id='shared')
    monkeypatch.setattr(engine,'run_debate',fake_run)
    manual=await engine.start_debate_job('NIFTY',user_id=42)
    auto=await engine.start_debate_job('NIFTY',user_id=42,source='scheduled')
    assert manual['job_id']==auto['job_id'] and auto['source']=='manual'
    waiter=asyncio.create_task(engine.wait_debate_job(manual['job_id'],42))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError): await waiter
    release.set()
    assert (await engine.wait_debate_job(auto['job_id'],42)).id=='shared'
    assert calls==['NIFTY']
    with pytest.raises(ValueError): await engine.wait_debate_job(auto['job_id'],99)

@pytest.mark.asyncio
async def test_job_timeout_retains_stage(monkeypatch):
    import debate_engine as module
    engine=module.DebateEngine()
    engine._jobs={}
    monkeypatch.setattr(module,'DEBATE_TIMEOUT_SECONDS',.01)
    async def fake_run(symbol='NIFTY',user_id=None,progress_cb=None):
        progress_cb('JUDGE_EVALUATING',{})
        await asyncio.sleep(10)
    monkeypatch.setattr(engine,'run_debate',fake_run)
    job=await engine.start_debate_job('NIFTY',user_id=42)
    with pytest.raises(ValueError,match='JUDGE_EVALUATING'):
        await engine.wait_debate_job(job['job_id'],42)
    assert engine.get_debate_job(job['job_id'],42)['failed_stage']=='JUDGE_EVALUATING'
