"""Offline regression checks for NIFTY-only Gemini attempt and role budgets."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import debate_runtime as timing
from debate_schemas import MarketSnapshot, BullAgentOutput, BearAgentOutput
from agents import bull_agent, bear_agent, judge_agent
import gemini_gateway as gateway
from api_quota import RollingQuota


def test_nifty_deadlines_allow_two_complete_attempts_and_preserve_mcx():
    assert timing.NIFTY_PROVIDER_TIMEOUT_SECONDS == 26
    assert timing.NIFTY_ATTEMPT_TIMEOUT_SECONDS > timing.NIFTY_PROVIDER_TIMEOUT_SECONDS
    assert timing.NIFTY_ROLE_WORK_SECONDS >= 2 * (3 + timing.NIFTY_ATTEMPT_TIMEOUT_SECONDS)
    assert timing.NIFTY_ROLE_TIMEOUT_SECONDS > timing.NIFTY_ROLE_WORK_SECONDS
    assert timing.NIFTY_DEBATE_TIMEOUT_SECONDS >= 25 + 10 + 2 * timing.NIFTY_ROLE_TIMEOUT_SECONDS + 6 + 20 + 3
    assert timing.NIFTY_DEBATE_TIMEOUT_SECONDS < 300
    assert (timing.DEBATE_TIMEOUT_SECONDS, timing.ROLE_TIMEOUT_SECONDS, timing.ATTEMPT_TIMEOUT_SECONDS) == (120, 34, 20)


@pytest.mark.asyncio
@pytest.mark.parametrize("mod,cls,method", [
    (bull_agent, bull_agent.BullAgent, 'analyze'),
    (bear_agent, bear_agent.BearAgent, 'analyze'),
    (judge_agent, judge_agent.JudgeAgent, 'evaluate'),
])
@pytest.mark.parametrize("both_fail", [False, True])
async def test_slow_primary_gives_second_model_full_attempt(monkeypatch,mod,cls,method,both_fail):
    agent=cls(api_key='')
    agent._client=object()
    timestamp=[0.]
    attempts=[]
    monkeypatch.setattr(mod,"time",SimpleNamespace(monotonic=lambda:timestamp[0]))
    monkeypatch.setattr(mod,"gemini_models_for_role",lambda role:['primary','secondary'])
    async def eligible(model): return True
    monkeypatch.setattr(mod,"can_use_model",eligible)
    payload=({'verdict':'NO_TRADE','research_direction':'NO_TRADE','confidence':6,
              'recommended_strike':0,'entry_price':0,'stop_loss':0,'target':0,
              'risk_reward_ratio':0,'reasoning':'No eligible trade','key_risks':[]}
             if method=='evaluate' else
             {'confidence':6,'strike':25000,'thesis':'Evidence','arguments':['Evidence']})
    async def generate(client, **kwargs):
        assert kwargs['provider_timeout_seconds']==timing.NIFTY_PROVIDER_TIMEOUT_SECONDS
        attempts.append((kwargs['model'],kwargs['is_fallback']))
        if kwargs['model']=='primary' or both_fail: raise TimeoutError('mock')
        return SimpleNamespace(text=json.dumps(payload))
    monkeypatch.setattr(mod,"generate_gemini",generate)
    async def simulate_bound(factory,seconds,*,name):
        if name.endswith('eligibility_sec'):
            timestamp[0]+=3
        else:
            # Both the failed primary and secondary can consume the allowed
            # duration; this reproduces the old clipped fallback without sleeping.
            assert seconds==timing.NIFTY_ATTEMPT_TIMEOUT_SECONDS
            timestamp[0]+=seconds
        return await factory()
    monkeypatch.setattr(mod,"bounded",simulate_bound)
    snapshot=MarketSnapshot(spot_price=25000,ema_20=25001,ema_50=25002,vwap=25010,rsi=50)
    args=[snapshot]
    if method=='evaluate':
        args.extend([BullAgentOutput(confidence=6,strike=25000,thesis='Bull',arguments=['B']),
                     BearAgentOutput(confidence=6,strike=25000,thesis='Bear',arguments=['B'])])
    outcome=await getattr(agent,method)(*args)
    assert attempts==[('primary',False),('secondary',True)]
    assert outcome.analysis_source==('fallback' if both_fail else 'gemini')


@pytest.mark.asyncio
async def test_provider_timeout_is_separate_and_not_sent_as_sdk_argument(monkeypatch):
    monkeypatch.setattr(gateway.settings,'CLOUD_PRODUCTION',False)
    monkeypatch.setattr(gateway,'quota',RollingQuota(gateway._limits))
    monkeypatch.setattr(gateway,'_model_state',{})
    monkeypatch.setattr(gateway,'_gate',asyncio.Semaphore(2))
    monkeypatch.setattr(gateway,'_model_lock',asyncio.Lock())
    calls=[]
    async def request(**kw):
        calls.append(kw)
        await asyncio.sleep(.025)
        return SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=10))
    client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=request)))
    with pytest.raises(TimeoutError):
        await gateway.generate(client,model='gemini-3.1-flash-lite',contents='test',provider_timeout_seconds=.005)
    answer=await gateway.generate(client,model='gemini-3.5-flash-lite',contents='test',is_fallback=True,provider_timeout_seconds=.1)
    assert answer.usage_metadata.prompt_token_count==10
    assert len(calls)==2 and all('provider_timeout_seconds' not in c for c in calls)
    assert not await gateway.can_use_model('gemini-3.1-flash-lite')
    assert await gateway.can_use_model('gemini-3.5-flash-lite')
