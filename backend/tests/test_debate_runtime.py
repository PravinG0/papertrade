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
async def test_preflight_global_request_budget(fresh_gateway, monkeypatch):
    monkeypatch.setattr(gw,'quota',RollingQuota({'gemini':((60,2),(86400,100))}))
    with pytest.raises(QuotaExceeded,match='application-wide'):
        await gw.check_debate_quota(('bull','bear','judge'))
    assert gw.quota.state=={}
