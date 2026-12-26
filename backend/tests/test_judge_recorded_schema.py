import json
from types import SimpleNamespace
import pytest
from agents import judge_agent as mod
from debate_schemas import MarketSnapshot, BullAgentOutput, BearAgentOutput

@pytest.mark.asyncio
async def test_recorded_judge_requests_structured_output_and_retains_direction(monkeypatch):
    agent = mod.JudgeAgent(api_key='')
    agent._client = object()
    monkeypatch.setattr(mod, 'gemini_models_for_role', lambda role: ['test-model'])
    async def eligible(model): return True
    monkeypatch.setattr(mod, 'can_use_model', eligible)
    async def generate(client, **kwargs):
        cfg = kwargs['config'].model_dump(mode='json')
        assert cfg['response_schema']['properties']['research_direction']['enum'] == ['BUY CE','BUY PE','NO_TRADE']
        assert 'ANALYSIS ONLY' in kwargs['contents']
        return SimpleNamespace(text=json.dumps(dict(verdict='NO_TRADE',research_direction='BUY PE',confidence=8,
            recommended_strike=0,entry_price=0,stop_loss=0,target=0,risk_reward_ratio=0,
            reasoning='Bear evidence stronger; historical only.',key_risks=['Live price unavailable'])))
    monkeypatch.setattr(mod, 'generate_gemini', generate)
    snap=MarketSnapshot(spot_price=25250,ema_20=25300,ema_50=25400,vwap=None,rsi=38,
        data_status='recorded_test',data_quality={'analysis_only':True})
    bull=BullAgentOutput(confidence=2,strike=25250,thesis='Weak bullish',arguments=['Weak momentum'])
    bear=BearAgentOutput(confidence=8,strike=25250,thesis='Bearish',arguments=['Below averages'])
    result=await agent.evaluate(snap,bull,bear)
    assert result.analysis_source=='gemini'
    assert result.research_direction=='BUY PE'
    assert result.verdict=='NO_TRADE'
    assert not result.entry_price and not result.selected_strike
