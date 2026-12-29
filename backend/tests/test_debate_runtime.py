"""Offline tests: fake provider and storage; no live credentials or DB."""
import asyncio
import time
from types import SimpleNamespace
from contextlib import asynccontextmanager
import pytest

from debate_runtime import bounded, debate_context, parallel_agents
import gemini_gateway as gw
from api_quota import QuotaExceeded, RollingQuota

@pytest.mark.asyncio
async def test_parallel_roles_and_job_local_timing():
    timings = {}
    both_started = asyncio.Event()
    count = 0
    async def role():
        nonlocal count
        count += 1
        if count == 2: both_started.set()
        await both_started.wait()
        return 'ok'
    with debate_context(timings):
        assert await parallel_agents(role, role) == ['ok', 'ok']
    assert set(timings) == {'bull_sec', 'bear_sec'}

@pytest.mark.asyncio
async def test_sibling_cancelled_after_error():
    cancelled = asyncio.Event()
    started = asyncio.Event()
    async def bull():
        await started.wait()
        raise ValueError('failed')
    async def bear():
        started.set()
        try: await asyncio.sleep(10)
        finally: cancelled.set()
    with pytest.raises(ValueError): await parallel_agents(bull,bear)
    assert cancelled.is_set()

@pytest.mark.asyncio
async def test_deadline_stops_before_next_attempt():
    timings = {}
    with debate_context(timings, timeout=0.01):
        with pytest.raises(asyncio.TimeoutError):
            await bounded(lambda: asyncio.sleep(1), 10, name='slow_sec')
        with pytest.raises(asyncio.TimeoutError):
            await bounded(lambda: pytest.fail('must not invoke'), 10, name='late_sec')
    assert 'slow_sec' in timings and 'late_sec' not in timings

@pytest.fixture
def fresh_gateway(monkeypatch):
    monkeypatch.setattr(gw.settings,'CLOUD_PRODUCTION',False)
    monkeypatch.setattr(gw,'_model_state',{})
    monkeypatch.setattr(gw,'quota',RollingQuota(gw._limits))
    monkeypatch.setattr(gw,'_gate',asyncio.Semaphore(2))
    monkeypatch.setattr(gw,'_model_lock',asyncio.Lock())
    return gw

@pytest.mark.asyncio
async def test_preflight_accounts_for_shared_model_capacity(fresh_gateway,monkeypatch):
    model='gemini-3.1-flash-lite'
    monkeypatch.setattr(gw,'gemini_models_for_role',lambda role:[model])
    monkeypatch.setattr(gw,'MODEL_LIMITS',{model:{'rpm':2,'tpm':100000,'rpd':2}})
    with pytest.raises(QuotaExceeded): await gw.check_debate_quota(('bull','bear','judge'))
    await gw.check_debate_quota(('bull','bear'))
    assert gw._model_state == {}  # preflight must not spend provider quota

@pytest.mark.asyncio
async def test_global_request_and_token_reservation_one_transaction(fresh_gateway):
    data={}; commits=[]
    @asynccontextmanager
    async def store():
        yield data
        commits.append(True)
    gw.quota.storage=store
    ident=await gw._reserve_request_and_tokens({'contents':'hello'})
    assert len(commits)==1
    assert len(data['gemini']['attempts'])==1 and data['input_tokens'][0]['id']==ident

@pytest.mark.asyncio
async def test_reconcile_correct_request_after_pruning(fresh_gateway):
    model='gemini-3.1-flash-lite'
    now=time.time()
    gw._model_state[model]={'tpm_hits':[{'t':now-59,'n':100,'id':'older'}]}
    class Response:
        usage_metadata=SimpleNamespace(prompt_token_count=42,total_token_count=99)
    async def generate_content(**kw):
        # simulate older row expiring while the new call is in flight
        gw._model_state[model]['tpm_hits'][0]['t']=now-61
        return Response()
    client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    await gw.generate(client,model=model,contents='hello')
    hits=gw._model_state[model]['tpm_hits']
    assert len(hits)==1 and hits[0]['n']==42 and hits[0]['id']!='older'

@pytest.mark.asyncio
async def test_success_does_not_clear_concurrent_circuit(fresh_gateway):
    model='gemini-3.1-flash-lite'
    async def generate_content(**kw):
        gw._model_state[model]['cooldown_until']=time.time()+45
        return SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=12))
    client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    await gw.generate(client,model=model,contents='hello')
    assert not await gw.can_use_model(model)

@pytest.mark.asyncio
async def test_legacy_global_request_cap_and_cooldown_do_not_block_healthy_models(fresh_gateway, monkeypatch):
    monkeypatch.setattr(gw,'quota',RollingQuota({'gemini':((60,2),(86400,100))}))
    now=time.time()
    gw.quota.state['gemini']={'attempts':[now-1,now-2]*100,'cooldown':now+60,'denied':1,'rate_errors':1}
    before=list(gw.quota.state['gemini']['attempts'])
    await gw.check_debate_quota(('bull','bear','judge'))
    assert gw.quota.state['gemini']['attempts']==before
    client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content=lambda **kw: asyncio.sleep(0,result=SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=12))))))
    await gw.generate(client,model='gemini-3.1-flash-lite',contents='hello')
    assert gw._model_state['gemini-3.1-flash-lite']['rpd_used']==1


@pytest.mark.asyncio
async def test_shared_input_token_cap_is_still_enforced(fresh_gateway,monkeypatch):
    monkeypatch.setattr(gw.settings,'GEMINI_MAX_INPUT_TOKENS_PER_MINUTE',100)
    with pytest.raises(QuotaExceeded,match='application-wide input token'):
        await gw.check_debate_quota(('bull','bear','judge'))
    with pytest.raises(QuotaExceeded,match='input-token'):
        await gw._reserve_request_and_tokens({'contents':'hello'})


@pytest.mark.asyncio
async def test_actual_429_preserves_model_cooldown_and_allows_healthy_fallback(fresh_gateway):
    class Provider429(RuntimeError):
        code=429
        response=SimpleNamespace(headers={'Retry-After':'120'})
    async def generate_content(**kwargs):
        if kwargs['model']=='gemini-3.1-flash-lite':
            raise Provider429('RESOURCE_EXHAUSTED')
        return SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=12))
    client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    with pytest.raises(Provider429):
        await gw.generate(client,model='gemini-3.1-flash-lite',contents='hello')
    assert gw._model_state['gemini-3.1-flash-lite']['cooldown_until']-time.time()>115
    assert not await gw.can_use_model('gemini-3.1-flash-lite')
    assert await gw.can_use_model('gemini-3.5-flash-lite')
    await gw.check_debate_quota(('bull','bear','judge'))
    await gw.generate(client,is_fallback=True,model='gemini-3.5-flash-lite',contents='hello')
    assert gw._model_state['gemini-3.5-flash-lite']['rpd_used']==1


@pytest.mark.asyncio
async def test_scheduler_slot_outcomes_and_stale_recovery(monkeypatch):
    import json, time
    import scheduler as sched_mod
    from database import AppKVModel, async_session_factory

    s = sched_mod.DebateScheduler(user_id=901)
    now = sched_mod.datetime(2026, 11, 30, 14, 40, 0, tzinfo=sched_mod.IST)
    slot_key = s._slot_key()
    slot_val = s._slot_value(now, s.interval_minutes)

    # Clear any prior slot
    async with async_session_factory() as db:
        row = await db.get(AppKVModel, slot_key)
        if row:
            await db.delete(row)
            await db.commit()

    # 1. Fresh claim -> CLAIMED
    assert await s._claim_slot_status(now) == sched_mod.SLOT_CLAIMED

    # 2. Same active process -> ALREADY_CLAIMED
    assert await s._claim_slot_status(now) == sched_mod.SLOT_ALREADY_CLAIMED

    # 3. Completed slot -> ALREADY_CLAIMED
    await s._mark_slot_completed(now)
    assert await s._claim_slot_status(now) == sched_mod.SLOT_ALREADY_CLAIMED

    # 4. Stale RUNNING slot from crashed previous process -> reclaimed (CLAIMED)
    async with async_session_factory() as db:
        row = await db.get(AppKVModel, slot_key)
        row.value = json.dumps({
            "slot": slot_val,
            "owner": "dead-worker-01",
            "claimed_at": sched_mod._PROCESS_START_TS - 120.0,
            "expires_at": time.time() + 60.0,
            "status": "RUNNING",
        })
        await db.commit()
    assert await s._claim_slot_status(now) == sched_mod.SLOT_CLAIMED

    # 5. DB error -> DATABASE_UNAVAILABLE (not ALREADY_CLAIMED)
    def broken_factory():
        raise RuntimeError("pool exhausted")
    monkeypatch.setattr(sched_mod, "async_session_factory", broken_factory)
    assert await s._claim_slot_status(now) == sched_mod.SLOT_DATABASE_UNAVAILABLE
    await s._run_cycle()
    assert "Database unavailable" in s.status_text
    assert "DATABASE_UNAVAILABLE" in (s.last_error or "")

    # 6. Timeout -> CLAIM_TIMEOUT
    async def slow_wait(coro, timeout=None):
        coro.close()
        raise asyncio.TimeoutError("db timed out")
    monkeypatch.setattr(sched_mod.asyncio, "wait_for", slow_wait)
    assert await s._claim_slot_status(now) == sched_mod.SLOT_CLAIM_TIMEOUT


@pytest.mark.asyncio
async def test_debate_job_idempotency_and_restart_recovery(monkeypatch):
    from debate_engine import DebateEngine
    from types import SimpleNamespace

    eng = DebateEngine()
    gate = asyncio.Event()

    async def slow_debate(symbol, user_id=None, progress_cb=None):
        await gate.wait()
        return SimpleNamespace(
            id="deb-rec-1",
            symbol=symbol,
            bull=SimpleNamespace(analysis_source="gemini"),
            bear=SimpleNamespace(analysis_source="gemini"),
            judge=SimpleNamespace(analysis_source="gemini", verdict="NO_TRADE"),
        )

    monkeypatch.setattr(eng, "run_debate", slow_debate)
    monkeypatch.setattr(eng, "_persist_job_meta", lambda job: asyncio.sleep(0))

    j1 = await eng.start_debate_job("NIFTY", user_id=77, source="manual", request_id="req-abc")
    j2 = await eng.start_debate_job("NIFTY", user_id=77, source="scheduled", request_id="req-abc")
    assert j1["job_id"] == j2["job_id"]
    assert eng.get_active_or_recent_job("NIFTY", user_id=77, request_id="req-abc")["job_id"] == j1["job_id"]

    gate.set()
    sess = await eng.wait_debate_job(j1["job_id"], user_id=77)
    assert sess.judge.verdict == "NO_TRADE"

    # Simulate restart: job not in _jobs, persisted in debate-jobs-v1 as RUNNING from old owner
    eng._jobs.clear()
    import mcx_storage
    async def fake_read(key, default_cls):
        return {
            "job-old": {
                "job_id": "job-old",
                "user_id": 77,
                "symbol": "NIFTY",
                "status": "RUNNING",
                "stage": "BULL_ANALYZING",
                "owner": "old-render-pod",
            }
        }
    monkeypatch.setattr(mcx_storage, "read", fake_read)
    rec = await eng.get_debate_job_with_recovery("job-old", user_id=77)
    assert rec["status"] == "FAILED"
    assert "restart" in rec["error"].lower()
