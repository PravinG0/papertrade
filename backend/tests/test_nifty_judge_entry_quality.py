"""Focused offline tests for NIFTY Judge compact entry-quality context and prompt integration.

No live broker, Gemini, DB, or network calls.
"""
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.judge_agent import JudgeAgent, build_judge_entry_context, _JUDGE_SYSTEM_PROMPT
from completed_cache import IST
from debate_schemas import BearAgentOutput, BullAgentOutput, MarketSnapshot


def _snapshot(**overrides):
    base = dict(
        symbol="NIFTY",
        spot_price=25300.0,
        atm_strike=25300.0,
        ema_20=25280.0,
        ema_50=25250.0,
        vwap=25275.0,
        rsi=31.5,
        atr=120.0,
        day_open=25350.0,
        day_high=25380.0,
        day_low=25285.0,
        put_oi_wall=25250.0,
        call_oi_wall=25400.0,
        cpr_bc=25290.0,
        cpr_pivot=25310.0,
        cpr_tc=25330.0,
        cpr_width_type="WIDE_RANGEBOUND",
        supertrend_direction="BEARISH",
        session_reference="VWAP",
        timestamp=datetime(2026, 11, 30, 14, 0, 0, tzinfo=IST).isoformat(),
        option_expiry="2026-11-30",
        data_status="live",
        spot_fresh=True,
        session_active=True,
        market_regime="RANGE_OR_TRANSITION",
        timeframes={
            "1m": {"direction": "BEARISH", "quality": "FULL", "count": 200},
            "5m": {"direction": "NEUTRAL", "quality": "FULL", "count": 200},
            "15m": {"direction": "BULLISH", "quality": "FULL", "count": 200},
            "1h": {"direction": "BULLISH", "quality": "FULL", "count": 200},
            "1d": {"direction": "UNKNOWN", "quality": "UNAVAILABLE", "count": 0},
        },
        data_quality={"status": "FULL", "analysis_only": False},
        affordable_contracts=[
            {
                "symbol": "NIFTY30NOV2624900PE",
                "strike": 24900.0,
                "option_type": "PE",
                "expiry": "2026-11-30",
                "lot_size": 65,
                "bid": 14.50,
                "ask": 14.80,
                "ltp": 14.65,
                "estimated_total_cost": 1005.0,
            },
            {
                "symbol": "NIFTY30NOV2625600CE",
                "strike": 25600.0,
                "option_type": "CE",
                "expiry": "2026-11-30",
                "lot_size": 65,
                "bid": 12.00,
                "ask": 12.20,
                "ltp": 12.10,
                "estimated_total_cost": 825.0,
                "depth_top": {"buy": [{"price": 12.0, "quantity": 130}], "sell": [{"price": 12.2, "quantity": 65}]},
                "ask_qty": 65,
            },
        ],
    )
    base.update(overrides)
    return MarketSnapshot(**base)


def _bull_bear(b_conf=7, r_conf=6):
    bull = BullAgentOutput(analysis_source="gemini", confidence=b_conf, strike=25300.0, thesis="up", arguments=["up"])
    bear = BearAgentOutput(analysis_source="gemini", confidence=r_conf, strike=25250.0, thesis="down", arguments=["down"])
    return bull, bear


def test_context_mixed_signals_support_proximity_deep_otm_and_expiry():
    snap = _snapshot()
    bull, bear = _bull_bear(7, 6)
    ctx = build_judge_entry_context(snap, bull, bear)

    assert ctx["mtf_alignment"] == {
        "regime": "RANGE_OR_TRANSITION",
        "BULLISH": 2,
        "BEARISH": 1,
        "NEUTRAL": 1,
        "UNKNOWN": 1,
    }
    assert ctx["momentum"]["rsi"] == 31.5
    assert ctx["momentum"]["spot_minus_ema20"] == 20.0
    assert ctx["momentum"]["spot_minus_session_ref"] == 25.0
    assert ctx["level_proximity"]["note"] == "observed_levels_not_proven_sr"
    assert ctx["level_proximity"]["spot_minus_put_oi_wall"] == 50.0
    assert ctx["level_proximity"]["spot_minus_day_low"] == 15.0
    assert ctx["expiry_context"]["calendar_days_to_expiry"] == 0
    assert ctx["expiry_context"]["minutes_to_session_close"] == 90
    assert ctx["expiry_context"]["theta_delta_note"] == "same_day_expiry_high_theta_gamma"
    assert ctx["conviction_gap"] == 1
    assert ctx["friction_note"] == "weigh_net_rr_after_round_trip_charges_and_bid_ask_spread"

    pe, ce = ctx["contracts"]
    # PE 24900 at spot 25300 is 400 pts OTM
    assert pe["otm_pts"] == 400.0
    assert pe["budget_fit"] == "within_max"
    assert pe["depth_supplied"] is False
    assert pe["ask_qty"] is None
    assert pe["spread_pct"] == round(100.0 * 0.30 / 14.65, 3)

    # CE 25600 at spot 25300 is 300 pts OTM with supplied depth
    assert ce["otm_pts"] == 300.0
    assert ce["budget_fit"] == "within_preferred"
    assert ce["depth_supplied"] is True
    assert ce["ask_qty"] == 65

    # Compactness check to avoid token inflation
    assert len(json.dumps(ctx, separators=(",", ":"))) < 1500


def test_context_labels_missing_data_without_fabrication():
    snap = _snapshot(
        put_oi_wall=None,
        call_oi_wall=None,
        day_low=None,
        day_high=None,
        vwap=None,
        session_reference="UNKNOWN",
        option_expiry=None,
        affordable_contracts=[],
    )
    ctx = build_judge_entry_context(snap)
    assert ctx["level_proximity"]["spot_minus_put_oi_wall"] is None
    assert ctx["level_proximity"]["spot_minus_call_oi_wall"] is None
    assert ctx["level_proximity"]["spot_minus_day_low"] is None
    assert ctx["momentum"]["spot_minus_session_ref"] is None
    assert ctx["expiry_context"]["calendar_days_to_expiry"] is None
    assert ctx["expiry_context"]["theta_delta_note"] == "UNAVAILABLE"
    assert ctx["contracts"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_verdict,strike,entry,sl,tgt", [
    ("BUY PE", 24900.0, 14.80, 11.80, 22.80),
    ("NO_TRADE", 0.0, 0.0, 0.0, 0.0),
])
async def test_judge_evaluate_uses_compact_context_once_and_retains_final_authority(monkeypatch, model_verdict, strike, entry, sl, tgt):
    import agents.judge_agent as ja

    captured = {}

    async def _fake_generate(client, **kwargs):
        captured["contents"] = kwargs["contents"]
        captured["system_instruction"] = kwargs["config"].system_instruction
        payload = {
            "verdict": model_verdict,
            "research_direction": "BUY PE" if model_verdict == "BUY PE" else "NO_TRADE",
            "confidence": 6,
            "recommended_strike": strike,
            "entry_price": entry,
            "stop_loss": sl,
            "target": tgt,
            "risk_reward_ratio": 2.67 if model_verdict == "BUY PE" else 0.0,
            "reasoning": "Model retains strategic authority after weighing mixed signals, OTM distance, and same-day theta.",
            "key_risks": ["Same-day expiry theta", "Near observed day low"],
        }
        return SimpleNamespace(text=json.dumps(payload))

    gen_mock = AsyncMock(side_effect=_fake_generate)
    monkeypatch.setattr(ja, "can_use_model", AsyncMock(return_value=True))
    monkeypatch.setattr(ja, "generate_gemini", gen_mock)
    monkeypatch.setattr(ja, "gemini_models_for_role", lambda role: ["mock-judge-model"])

    agent = JudgeAgent(api_key="test-only-not-real")
    agent._client = object()  # prevent real genai.Client usage
    bull, bear = _bull_bear(7, 6)
    snap = _snapshot()

    out = await agent.evaluate(snap, bull, bear)

    # Exactly ONE Judge model call (no extra Gemini requests)
    assert gen_mock.await_count == 1
    assert "Compact entry-quality context" in captured["contents"]
    assert "same_day_expiry_high_theta_gamma" in captured["contents"]
    assert "advisory, not a hard veto" in captured["system_instruction"]
    assert "no hard universal RSI or OTM cutoffs" in _JUDGE_SYSTEM_PROMPT.lower() or "avoid assuming hard universal rsi or otm cutoffs" in _JUDGE_SYSTEM_PROMPT.lower()

    # Model remains final decision owner even under mixed signals & deep OTM
    assert out.verdict == model_verdict
    assert out.analysis_source == "gemini"
