"""
Bull (bullish) agent for TradeLab AI Debate.

Analyses live spot price, 20/50 EMA, RSI, and option chain through a strictly BULLISH lens.
Calls Google Gemini and returns structured BullAgentOutput with:
{ confidence: int, strike: float, thesis: str, arguments: list[str] }
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from google import genai
from google.genai import types as genai_types

from config import gemini_models_for_role, settings
from adaptive_memory import prompt_with_memory
from debate_schemas import BullAgentOutput, MarketSnapshot

from gemini_gateway import can_use_model, generate as generate_gemini
from debate_runtime import (
    bounded, NIFTY_ATTEMPT_TIMEOUT_SECONDS, NIFTY_PROVIDER_TIMEOUT_SECONDS,
    NIFTY_ROLE_WORK_SECONDS,
)

logger = logging.getLogger("bull_agent")

_BULL_SYSTEM_PROMPT = """\
You are an elite institutional BULLISH options strategist and derivatives quantitative analyst specialising in NIFTY 50 and BANK NIFTY index options.
Your mandate is to build the concise, evidence-based multi-dimensional BULLISH case for buying an At-The-Money (ATM) or near-ATM Call (CE) option.

## Comprehensive Multi-Dimensional Analysis Framework
You must debate and analyse across technical, structural, and derivatives angles:
1. **Trend & Moving Average Alignment**:
   - 20-EMA vs 50-EMA spread and slope. Quantify the gap.
   - Price position relative to key moving averages confirming bullish structure.
2. **Price Action & Key Levels**:
   - Defending intraday support / day low / CPR pivot.
   - Structure of higher-highs and higher-lows. Proximity to breakout velocity targets.
3. **VWAP & Institutional Order Flow**:
   - Spot price premium over VWAP confirming institutional buyer absorption.
4. **Momentum & Oscillators (RSI / MACD)**:
   - 14-period RSI trajectory, absence of negative divergence, room before extreme overbought levels.
5. **Option Chain, Open Interest (OI) & Put-Call Ratio (PCR)**:
   - Put OI additions at support strikes (Put writers providing cushion/floor).
   - PCR (> 1.0 or rising) showing aggressive Put selling by smart money.
   - Call short-covering / Call OI unwinding potential accelerating gamma.
6. **Volatility & Greeks (India VIX, Theta, Delta, Gamma)**:
   - Low/moderate India VIX providing reasonable entry premiums and asymmetric upside.

## Output Requirements
Use only supplied evidence; acknowledge missing or contradictory metrics. Keep each argument to one short sentence and avoid repetition. Return ONLY a valid JSON object matching this schema (no markdown fences, no text outside JSON):
{
  "confidence": <integer between 1 and 10 reflecting conviction>,
  "strike": <float - exact strike price recommendation, e.g. 24500.0>,
  "thesis": "<One punchy, authoritative sentence stating the core bullish premise>",
  "arguments": [
    "<Argument 1: Trend & Moving Averages citing exact numbers>",
    "<Argument 2: VWAP & Order Flow citing exact numbers>",
    "<Argument 3: Option Chain, PCR & Put OI floor citing exact numbers>",
    "<Argument 4: Momentum, RSI & Volatility citing exact numbers>"
  ],
  "key_levels": {
    "support_1": <float>,
    "support_2": <float>,
    "immediate_resistance": <float>,
    "breakout_target": <float>
  }
}
"""


class BullAgent:
    """Generates a bullish derivatives analysis using Gemini."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self._api_key = api_key or settings.GEMINI_API_KEY
        self._client: Optional[genai.Client] = None
        if self._api_key:
            try:
                self._client = genai.Client(api_key=self._api_key)
            except Exception as exc:
                logger.warning("Could not initialize Gemini Client for BullAgent: %s", exc)

    async def analyze(self, snapshot: MarketSnapshot, memory: str = "") -> BullAgentOutput:
        """Run bull analysis and return structured BullAgentOutput."""
        user_prompt = self._build_prompt(snapshot)
        user_prompt += "\nIndependent completed-bar multi-timeframe data (UNKNOWN means unavailable; do not invent). Regime: " + snapshot.market_regime + "; frames: " + json.dumps(snapshot.timeframes, separators=(",", ":"))
        if getattr(snapshot, "data_quality", {}).get('analysis_only'):
            user_prompt += "\nANALYSIS ONLY. For RECORDED_TEST, spot is the recorded candle close, not a current price; discuss historical evidence only. Do not invent unavailable indicators or treat missing evidence as confirmation. No executable trade. Judge must return NO_TRADE. Quality: " + json.dumps(snapshot.data_quality, default=str, separators=(",", ":"))
        user_prompt += f"\nSession open: {snapshot.day_open}; session price reference: {snapshot.session_reference}. If not VWAP, do not call it true VWAP."

        models_to_try = gemini_models_for_role("bull")

        if self._client:
            role_deadline = time.monotonic() + NIFTY_ROLE_WORK_SECONDS
            for idx, model_name in enumerate(models_to_try):
                try:
                    if role_deadline - time.monotonic() < 3:
                        break
                    if not await bounded(lambda: can_use_model(model_name), 3, name="bull_eligibility_sec"):
                        continue
                    remaining = role_deadline - time.monotonic()
                    if remaining < 3:
                        break
                    response = await bounded(
                        lambda: generate_gemini(self._client,
                            is_fallback=(idx > 0),
                            provider_timeout_seconds=NIFTY_PROVIDER_TIMEOUT_SECONDS,
                            model=model_name,
                            contents=user_prompt,
                            config=genai_types.GenerateContentConfig(
                                system_instruction=prompt_with_memory(_BULL_SYSTEM_PROMPT, memory),
                                response_mime_type="application/json",
                                temperature=0.2,
                                max_output_tokens=2048,
                            ),
                        ),
                        min(NIFTY_ATTEMPT_TIMEOUT_SECONDS, remaining),
                        name=f"bull_{'fallback' if idx else 'primary'}_sec",
                    )
                    raw_text = response.text.strip()
                    if raw_text.startswith("```"):
                        raw_text = raw_text.split("```")[1]
                        if raw_text.startswith("json"):
                            raw_text = raw_text[4:]
                        raw_text = raw_text.strip()

                    data = json.loads(raw_text)
                    if not isinstance(data, dict) or type(data.get("confidence")) is not int or not isinstance(data.get("thesis"), str) or not data["thesis"].strip() or not isinstance(data.get("arguments"), list) or not data["arguments"] or not all(isinstance(arg, str) and arg.strip() for arg in data["arguments"]):
                        raise ValueError("Incomplete structured Gemini agent response")
                    strike_val = float(data["strike"])
                    if not 0 < strike_val < float("inf"):
                        raise ValueError("Invalid Gemini strike")
                    output = BullAgentOutput(
                        bias="BULLISH",
                        confidence=data["confidence"],
                        strike=strike_val,
                        thesis=data["thesis"],
                        arguments=list(data.get("arguments") or []),
                        recommended_strike=f"{int(strike_val)}CE",
                        key_levels=dict(data.get("key_levels") or {}),
                    )
                    logger.info("BullAgent generated output with %s: confidence=%d, strike=%.1f", model_name, output.confidence, output.strike)
                    return output.model_copy(update={"analysis_source": "gemini"})
                except Exception as exc:
                    logger.warning("BullAgent attempt with %s failed: %s", model_name, type(exc).__name__)
                    continue

        # A synthetic fallback cannot supply missing evidence in partial analysis.
        if getattr(snapshot, "data_quality", {}).get("analysis_only"):
            raise ValueError("Bull Gemini analysis unavailable; partial data cannot use mathematical fallback.")
        # Fallback when LLM is unavailable
        logger.info("BullAgent utilizing institutional mathematical fallback")
        return self._fallback_output(snapshot).model_copy(update={"analysis_source": "fallback"})

    def _build_prompt(self, s: MarketSnapshot) -> str:
        return (
            f"Analyse the following {s.symbol} market data through a strictly BULLISH lens:\n\n"
            f"Symbol: {s.symbol}\n"
            f"Spot Price: {s.spot_price:.2f}\n"
            f"ATM Strike: {s.atm_strike:.0f}\n"
            f"EMA-20: {s.ema_20:.2f} | EMA-50: {s.ema_50:.2f}\n"
            f"VWAP: {format(s.vwap, '.2f') if s.vwap is not None else 'UNAVAILABLE'}\n"
            f"RSI (14): {s.rsi:.2f}\n"
            f"ATR (14): {s.atr:.2f}\n"
            f"India VIX: {format(s.vix, '.2f') if s.vix is not None else 'UNAVAILABLE'}\n"
            f"PCR: {format(s.pcr, '.2f') if s.pcr is not None else 'UNAVAILABLE'}\n"
            f"CE OI Change: {format(s.ce_oi_change, '+,.0f') if s.ce_oi_change is not None else 'UNAVAILABLE'} | PE OI Change: {format(s.pe_oi_change, '+,.0f') if s.pe_oi_change is not None else 'UNAVAILABLE'}\n"
            f"Higher TF Trend: {s.higher_tf_trend}\n"
            f"Max Pain: {s.max_pain or 'N/A'}\n"
            f"Call OI Wall (Resistance): {s.call_oi_wall or 'N/A'}\n"
            f"Put OI Wall (Support): {s.put_oi_wall or 'N/A'}\n"
            f"CPR Pivot: {s.cpr_pivot or 'N/A'} (TC: {s.cpr_tc or 'N/A'}, BC: {s.cpr_bc or 'N/A'}, Regime: {s.cpr_width_type})\n"
            f"Supertrend: {s.supertrend_direction} ({s.supertrend_value or 'N/A'})\n"
        )

    def _fallback_output(self, s: MarketSnapshot) -> BullAgentOutput:
        strike_val = float(s.atm_strike)
        confidence = 7 if s.spot_price >= s.ema_20 and s.pcr is not None and s.pcr >= 0.95 else 5
        return BullAgentOutput(
            bias="BULLISH",
            confidence=confidence,
            strike=strike_val,
            thesis=f"Institutional accumulation is defending {s.symbol} spot above EMA-20 with aggressive Put writing cushion at {strike_val:.0f}.",
            arguments=[
                f"Trend Alignment: Spot (₹{s.spot_price:.2f}) is positioned above short-term support with EMA-20 at ₹{s.ema_20:.2f} providing active dynamic demand.",
                f"VWAP & Order Flow: Price action relative to VWAP (₹{format(s.vwap, '.2f') if s.vwap is not None else 'UNAVAILABLE'}) indicates buyer absorption on dips and refusal to break intraday value.",
                f"Option Chain & PCR: Put-Call Ratio of {format(s.pcr, '.2f') if s.pcr is not None else 'UNAVAILABLE'} with strong Put writing (+{format(s.pe_oi_change, '+,.0f') if s.pe_oi_change is not None else 'UNAVAILABLE'} PE OI) establishes a fortified institutional floor at {strike_val:.0f}.",
                f"Volatility & Greeks: India VIX at {format(s.vix, '.1f') if s.vix is not None else 'UNAVAILABLE'} maintains manageable implied volatility, providing favorable delta expansion for ATM CE calls against intraday theta.",
            ],
            recommended_strike=f"{int(strike_val)}CE",
            key_levels={
                "support_1": round(s.ema_20, 2),
                "support_2": round(s.ema_50, 2),
                "immediate_resistance": round(s.spot_price + s.atr, 2),
                "breakout_target": round(s.spot_price + (2 * s.atr), 2),
            },
        )
