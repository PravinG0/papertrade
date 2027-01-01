"""
Judge (Chief Risk Officer & Head of Options Desk) agent for TradeLab AI Debate.

Impartial institutional risk manager that arbitrates between Bull and Bear arguments,
evaluates against live market data, and issues high-probability trade setups with
strict capital guardrails (₹700 Max SL, ₹1000 Max Target).

Outputs:
{ verdict: "BUY CE" | "BUY PE" | "NO_TRADE", confidence: int, recommended_strike: float,
  stop_loss: float, target: float, risk_reward_ratio: float, reasoning: str, key_risks: list[str] }
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from google import genai
from google.genai import types as genai_types

from config import compute_clamped_sl_target, gemini_models_for_role, settings
from adaptive_memory import prompt_with_memory
from debate_schemas import (
    BearAgentOutput,
    BullAgentOutput,
    JudgeAgentOutput,
    MarketSnapshot,
)

from gemini_gateway import can_use_model, generate as generate_gemini
from debate_runtime import (
    bounded, NIFTY_ATTEMPT_TIMEOUT_SECONDS, NIFTY_PROVIDER_TIMEOUT_SECONDS,
    NIFTY_ROLE_WORK_SECONDS,
)

logger = logging.getLogger("judge_agent")


def build_judge_entry_context(
    snapshot: MarketSnapshot,
    bull: Optional[BullAgentOutput] = None,
    bear: Optional[BearAgentOutput] = None,
) -> dict[str, Any]:
    """Build compact, deterministic NIFTY entry-quality context strictly from supplied inputs.

    No broker/network/DB/LLM calls, no synthetic quotes or Greeks, and no hard strategy vetoes.
    Missing values are explicitly None (never invented).
    """
    from datetime import date, datetime
    from adaptive_memory import number, parse_time
    from config import get_session_bounds
    from small_capital import POSITION_MAX, POSITION_PREFERRED

    spot = number(snapshot.spot_price)
    if spot is not None and spot <= 0:
        spot = None

    def _dist(level: Any) -> Optional[float]:
        lv = number(level)
        if spot is None or lv is None or lv <= 0:
            return None
        return round(spot - lv, 2)

    # 1. Multi-timeframe alignment counts
    tf_counts = {"BULLISH": 0, "BEARISH": 0, "NEUTRAL": 0, "UNKNOWN": 0}
    for frame in ("1m", "5m", "15m", "1h", "1d"):
        d = str((snapshot.timeframes or {}).get(frame, {}).get("direction") or "UNKNOWN").upper()
        tf_counts[d if d in tf_counts else "UNKNOWN"] += 1

    # 2. RSI / momentum relative to key averages & session reference
    ema20 = number(snapshot.ema_20)
    ema50 = number(snapshot.ema_50)
    vwap = number(snapshot.vwap)
    momentum = {
        "rsi": round(float(snapshot.rsi), 2) if number(snapshot.rsi) is not None else None,
        "spot_minus_ema20": _dist(ema20) if ema20 and ema20 > 0 else None,
        "spot_minus_ema50": _dist(ema50) if ema50 and ema50 > 0 else None,
        "spot_minus_session_ref": _dist(vwap) if vwap and vwap > 0 else None,
        "session_ref_kind": snapshot.session_reference or "UNKNOWN",
        "supertrend": snapshot.supertrend_direction or "UNAVAILABLE",
        "cpr_width_type": snapshot.cpr_width_type or "UNAVAILABLE",
        "atr": round(float(snapshot.atr), 2) if number(snapshot.atr) is not None else None,
    }

    # 3. Observed support/resistance proximity (signed spot - level; NOT confirmed S/R)
    levels = {
        "note": "observed_levels_not_proven_sr",
        "spot_minus_put_oi_wall": _dist(snapshot.put_oi_wall),
        "spot_minus_call_oi_wall": _dist(snapshot.call_oi_wall),
        "spot_minus_day_low": _dist(snapshot.day_low),
        "spot_minus_day_high": _dist(snapshot.day_high),
        "spot_minus_cpr_bc": _dist(snapshot.cpr_bc),
        "spot_minus_cpr_pivot": _dist(snapshot.cpr_pivot),
        "spot_minus_cpr_tc": _dist(snapshot.cpr_tc),
    }

    # 4. Expiry & time-to-close context for theta/delta awareness
    snap_dt = parse_time(snapshot.timestamp)
    days_to_expiry: Optional[int] = None
    mins_to_close: Optional[int] = None
    if snapshot.option_expiry and snap_dt is not None:
        try:
            exp_date = date.fromisoformat(str(snapshot.option_expiry)[:10])
            days_to_expiry = (exp_date - snap_dt.date()).days
        except ValueError:
            days_to_expiry = None
    if snap_dt is not None:
        bounds = get_session_bounds(snap_dt.date())
        if bounds:
            close_dt = datetime.combine(snap_dt.date(), bounds[1], snap_dt.tzinfo)
            delta_min = (close_dt - snap_dt).total_seconds() / 60.0
            if delta_min >= 0:
                mins_to_close = int(round(delta_min))
    expiry_ctx = {
        "option_expiry": snapshot.option_expiry or None,
        "calendar_days_to_expiry": days_to_expiry,
        "minutes_to_session_close": mins_to_close,
        "theta_delta_note": (
            "UNAVAILABLE" if days_to_expiry is None
            else ("same_day_expiry_high_theta_gamma" if days_to_expiry <= 0
                  else ("near_expiry_elevated_theta" if days_to_expiry <= 2 else "multi_day_expiry"))
        ),
    }

    # 5. Supplied affordable contract moneyness, spread, liquidity/depth & budget suitability
    contracts = []
    for c in (snapshot.affordable_contracts or [])[:8]:
        if not isinstance(c, dict):
            continue
        ot = str(c.get("option_type") or "").upper()
        strike = number(c.get("strike"))
        bid = number(c.get("bid"))
        ask = number(c.get("ask"))
        cost = number(c.get("estimated_total_cost"))
        spread = number(c.get("spread_pct"))
        if spread is None and bid is not None and ask is not None and 0 < bid <= ask:
            spread = round(100.0 * (ask - bid) / ((ask + bid) / 2.0), 3)
        otm_pts: Optional[float] = None
        otm_pct: Optional[float] = None
        if spot is not None and strike is not None and ot in ("CE", "PE"):
            otm_pts = round((strike - spot) if ot == "CE" else (spot - strike), 2)
            otm_pct = round(100.0 * otm_pts / spot, 3)
        depth_top = c.get("depth_top")
        has_depth = isinstance(depth_top, dict) and bool(depth_top.get("buy") or depth_top.get("sell"))
        ask_qty = number(c.get("ask_qty"))
        budget_fit = (
            None if cost is None
            else ("within_preferred" if cost <= POSITION_PREFERRED
                  else ("within_max" if cost <= POSITION_MAX else "over_max"))
        )
        contracts.append({
            "symbol": c.get("symbol"),
            "ot": ot or None,
            "strike": strike,
            "otm_pts": otm_pts,
            "otm_pct": otm_pct,
            "bid": bid,
            "ask": ask,
            "spread_pct": spread,
            "est_cost": round(cost, 2) if cost is not None else None,
            "budget_fit": budget_fit,
            "depth_supplied": has_depth,
            "ask_qty": int(ask_qty) if ask_qty is not None and ask_qty > 0 else None,
        })

    return {
        "mtf_alignment": {"regime": snapshot.market_regime or "UNKNOWN", **tf_counts},
        "momentum": momentum,
        "level_proximity": levels,
        "expiry_context": expiry_ctx,
        "contracts": contracts,
        "conviction_gap": (
            (bull.confidence - bear.confidence)
            if bull is not None and bear is not None
            else None
        ),
        "friction_note": "weigh_net_rr_after_round_trip_charges_and_bid_ask_spread",
    }

_JUDGE_SYSTEM_PROMPT = """\
You are the CHIEF RISK OFFICER (CRO) and HEAD OF DERIVATIVES DESK for an institutional Indian index options trading fund.
You are evaluating an adversarial debate between a BULL strategist (advocating Call CE) and a BEAR strategist (advocating Put PE) based on real-time market data for NIFTY / BANK NIFTY.

## Your Mandate:
1. Compare the Bull and Bear arguments against observed evidence. Choose the materially stronger side or NO_TRADE when evidence is weak or balanced. Do not require every timeframe or indicator to agree; contradictory evidence should reduce conviction and be explained, not independently veto a trade.
2. Separate directional judgment from portfolio risk. Do not invent market data or use confidence as a probability. Note missing data.
3. For a trade select an actual affordable contract from the supplied list, using its observed ask as entry. Provide a market-based positive stop below entry and target above entry. Do not force an arbitrary loss or profit target. The independent validation layer checks current executable quotes, lot budget, fees and portfolio risk.
4. If no affordable contract is supplied, give NO_TRADE with a research_direction of BUY CE, BUY PE, or NO_TRADE based only on the evidence. Do not invent a contract or option price. In recorded analysis always use research_direction and NO_TRADE.
5. Entry-quality review (advisory, not a hard veto — you retain final BUY CE / BUY PE / NO_TRADE authority): weigh (a) multi-timeframe alignment vs conflict across available frames, (b) RSI/momentum and chase/exhaustion context relative to EMA/VWAP, (c) proximity to observed OI walls, day high/low, and CPR levels with confirmation/bounce risk (levels are observed, not proven S/R), (d) days to expiry and minutes to close for theta decay and delta responsiveness, (e) contract moneyness (deep OTM risk), bid/ask spread, displayed depth/liquidity (UNAVAILABLE if missing), and ₹1,000 preferred / ₹1,500 max budget suitability, and (f) expected net reward/risk after round-trip charges and spread drag. Avoid assuming hard universal RSI or OTM cutoffs; explain trade-offs briefly and choose NO_TRADE when risks outweigh edge.
## Output Requirements
Use only supplied evidence; acknowledge missing or contradictory metrics. Keep each argument to one short sentence and avoid repetition. Return ONLY a valid JSON object matching this schema (no markdown fences, no text outside JSON):
{
  "verdict": "BUY CE" | "BUY PE" | "NO_TRADE",
  "research_direction": "BUY CE" | "BUY PE" | "NO_TRADE",
  "confidence": <integer between 1 and 10 reflecting judge conviction>,
  "recommended_strike": <float - strike price e.g. 24500.0, or 0.0 for NO_TRADE>,
  "entry_price": <float - estimated option entry premium e.g. 120.0, or 0.0 for NO_TRADE>,
  "stop_loss": <float - stop loss option premium level, or 0.0 for NO_TRADE>,
  "target": <float - target option premium level, or 0.0 for NO_TRADE>,
  "risk_reward_ratio": <float - reward divided by risk e.g. 1.5, or 0.0 for NO_TRADE>,
  "reasoning": "<Comprehensive paragraph detailing why the winning side was chosen or why NO_TRADE was mandated>",
  "key_risks": [
    "<Key risk 1: e.g. Overhead Call OI Wall at 24600>",
    "<Key risk 2: e.g. India VIX expansion or upcoming macroeconomic data>"
  ]
}
"""

_LEGACY_JUDGE_SYSTEM_PROMPT = """\
You are the CHIEF RISK OFFICER (CRO) and HEAD OF DERIVATIVES DESK for an institutional Indian index options trading fund.
You are evaluating an adversarial debate between a BULL strategist (advocating Call CE) and a BEAR strategist (advocating Put PE) based on real-time market data for NIFTY / BANK NIFTY.

## Your Mandate & Institutional Principles:
1. **Disciplined Conviction**: Approve a directional trade (BUY CE or BUY PE) whenever the 5m and 15m trend, VWAP/EMA confluence, and OI/PCR structure align with a clear risk-reward setup and higher timeframes do not oppose. Return **NO_TRADE** only when indicators genuinely conflict, price is trapped flat inside CPR, or conviction is low (< 6/10).
2. **Cross-Examination**: Verify the Bull and Bear claims against the raw market snapshot numbers (Moving Averages, VWAP, RSI, PCR, CPR, and OI walls). Reject hallucinated or weak claims.
3. **Institutional Risk Guardrails**:
   - Propose a valid positive stop-loss below entry and target above entry. Actual fill uses broker lot size and total quantity; the backend clamps gross stop risk to ₹700 and target gain to ₹1000 before fees and gaps.
   - Option premium estimate: ATM premium is roughly 0.5% to 0.7% of spot (or ~₹90 - ₹160 for Nifty, ~₹200 - ₹350 for Bank Nifty).
4. **Decisive Verdict**:
   - "BUY CE" when bullish confluence is dominant (e.g. 5m/15m bullish, spot > VWAP/EMA20, supportive Put OI / PCR >= 0.95).
   - "BUY PE" when bearish confluence is dominant (e.g. 5m/15m bearish, spot < VWAP/EMA20, heavy Call OI / PCR <= 1.05).
   - "NO_TRADE" when market is genuinely choppy inside CPR range, higher timeframes directly oppose, or conviction is below 6/10.

## Output Requirements
Use only supplied evidence; acknowledge missing or contradictory metrics. Keep each argument to one short sentence and avoid repetition. Return ONLY a valid JSON object matching this schema (no markdown fences, no text outside JSON):
{
  "verdict": "BUY CE" | "BUY PE" | "NO_TRADE",
  "confidence": <integer between 1 and 10 reflecting judge conviction>,
  "recommended_strike": <float - strike price e.g. 24500.0, or 0.0 for NO_TRADE>,
  "entry_price": <float - estimated option entry premium e.g. 120.0, or 0.0 for NO_TRADE>,
  "stop_loss": <float - stop loss option premium level, or 0.0 for NO_TRADE>,
  "target": <float - target option premium level, or 0.0 for NO_TRADE>,
  "risk_reward_ratio": <float - reward divided by risk e.g. 1.5, or 0.0 for NO_TRADE>,
  "reasoning": "<Comprehensive paragraph detailing why the winning side was chosen or why NO_TRADE was mandated>",
  "key_risks": [
    "<Key risk 1: e.g. Overhead Call OI Wall at 24600>",
    "<Key risk 2: e.g. India VIX expansion or upcoming macroeconomic data>"
  ]
}
"""


# Constrain provider JSON to the same contract already validated server-side.
# Use a serializable schema so request deduplication continues to work.
_JUDGE_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": ["BUY CE", "BUY PE", "NO_TRADE"]},
        "research_direction": {"type": "STRING", "enum": ["BUY CE", "BUY PE", "NO_TRADE"]},
        "confidence": {"type": "INTEGER"},
        "recommended_strike": {"type": "NUMBER"},
        "entry_price": {"type": "NUMBER"},
        "stop_loss": {"type": "NUMBER"},
        "target": {"type": "NUMBER"},
        "risk_reward_ratio": {"type": "NUMBER"},
        "reasoning": {"type": "STRING"},
        "key_risks": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["verdict", "research_direction", "confidence", "recommended_strike",
                 "entry_price", "stop_loss", "target", "risk_reward_ratio", "reasoning", "key_risks"],
}


class JudgeAgent:
    """Impartial judge agent evaluating Bull vs Bear arguments."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self._api_key = api_key or settings.GEMINI_API_KEY
        self._client: Optional[genai.Client] = None
        if self._api_key:
            try:
                self._client = genai.Client(api_key=self._api_key)
            except Exception as exc:
                logger.warning("Could not initialize Gemini Client for JudgeAgent: %s", exc)

    async def evaluate(
        self,
        snapshot: MarketSnapshot,
        bull: BullAgentOutput,
        bear: BearAgentOutput,
        memory: str = "",
    ) -> JudgeAgentOutput:
        """Arbitrate between Bull and Bear, applying institutional risk guardrails."""
        user_prompt = self._build_prompt(snapshot, bull, bear)
        user_prompt += "\nIndependent completed-bar multi-timeframe data (UNKNOWN means unavailable; do not invent). Regime: " + snapshot.market_regime + "; frames: " + json.dumps(snapshot.timeframes, separators=(",", ":"))
        from small_capital import core_ready
        if getattr(snapshot, "data_quality", {}).get('analysis_only') and (snapshot.symbol != "NIFTY" or not core_ready(snapshot.model_dump())):
            user_prompt += "\nANALYSIS ONLY. For RECORDED_TEST, spot is the recorded candle close, not a current price; discuss historical evidence only. Do not invent unavailable indicators or treat missing evidence as confirmation. No executable trade. Judge must return NO_TRADE. Quality: " + json.dumps(snapshot.data_quality, default=str, separators=(",", ":"))
        if getattr(snapshot, "data_quality", {}).get("websocket_research_only"):
            user_prompt += "\nObserved WebSocket candles are valid research evidence, but not REST-confirmed: return NO_TRADE with a directional research_direction and clear reasoning; do not propose an executable contract."
        if snapshot.symbol == "NIFTY":
            user_prompt += "\nCompact entry-quality context (derived from supplied inputs only; null=UNAVAILABLE; advisory, not a hard veto): " + json.dumps(build_judge_entry_context(snapshot, bull, bear), separators=(",", ":"))
        user_prompt += "\nObserved affordable one-lot contracts (no invented prices): " + json.dumps(snapshot.affordable_contracts, separators=(",", ":"))
        user_prompt += f"\nSession open: {snapshot.day_open}; session price reference: {snapshot.session_reference}. If not VWAP, do not call it true VWAP."

        models_to_try = gemini_models_for_role("judge")

        if self._client:
            role_deadline = time.monotonic() + NIFTY_ROLE_WORK_SECONDS
            for idx, model_name in enumerate(models_to_try):
                try:
                    if role_deadline - time.monotonic() < 3:
                        break
                    if not await bounded(lambda: can_use_model(model_name), 3, name="judge_eligibility_sec"):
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
                                system_instruction=prompt_with_memory(_JUDGE_SYSTEM_PROMPT if snapshot.symbol == "NIFTY" else _LEGACY_JUDGE_SYSTEM_PROMPT, memory),
                                response_mime_type="application/json",
                                response_schema=_JUDGE_RESPONSE_SCHEMA if snapshot.symbol == "NIFTY" else None,
                                temperature=0.2,
                                max_output_tokens=3072,
                            ),
                        ),
                        min(NIFTY_ATTEMPT_TIMEOUT_SECONDS, remaining),
                        name=f"judge_{'fallback' if idx else 'primary'}_sec",
                    )
                    raw_text = (response.text or "").strip()
                    if raw_text.startswith("```"):
                        raw_text = raw_text.split("```")[1]
                        if raw_text.startswith("json"):
                            raw_text = raw_text[4:]
                        raw_text = raw_text.strip()

                    data = json.loads(raw_text)
                    if not isinstance(data, dict) or data.get("verdict") not in ("BUY CE", "BUY PE", "NO_TRADE") or type(data.get("confidence")) is not int or not 1 <= data["confidence"] <= 10 or not isinstance(data.get("reasoning"), str) or not data["reasoning"].strip():
                        raise ValueError("Incomplete structured Gemini Judge response")
                    output = self._parse_and_guardrail(data, snapshot)
                    if snapshot.symbol == "NIFTY" and output.verdict in ("BUY CE", "BUY PE"):
                        from small_capital import selected_candidate
                        if not selected_candidate(snapshot.model_dump(), output.model_dump()):
                            output = output.model_copy(update={
                                "research_direction":output.research_direction or output.verdict,
                                "verdict":"NO_TRADE","recommended_strike":0.,"selected_strike":None,
                                "entry_price":0.,"stop_loss":0.,"target":0.,"risk_reward_ratio":"N/A",
                                "reasoning":"No observed affordable exact contract selected. " + output.reasoning,
                            })
                    logger.info("JudgeAgent rendered verdict: %s (model=%s)", output.verdict, model_name)
                    return output.model_copy(update={"analysis_source": "gemini"})
                except Exception as exc:
                    # Log the failure category, never raw prompts or provider payloads.
                    category = "invalid JSON" if isinstance(exc, json.JSONDecodeError) else (
                        "incomplete structured verdict" if str(exc) == "Incomplete structured Gemini Judge response" else type(exc).__name__
                    )
                    logger.warning("JudgeAgent attempt with %s failed: %s", model_name, category)
                    continue

        # A synthetic fallback cannot supply missing evidence in partial analysis.
        if getattr(snapshot, "data_quality", {}).get("analysis_only"):
            raise ValueError("Judge Gemini analysis unavailable; partial data cannot use mathematical fallback.")
        # Fallback when LLM is unavailable
        logger.info("JudgeAgent utilizing institutional quantitative fallback")
        return self._fallback_output(snapshot, bull, bear).model_copy(update={"analysis_source": "fallback"})

    def _build_prompt(
        self,
        s: MarketSnapshot,
        bull: BullAgentOutput,
        bear: BearAgentOutput,
    ) -> str:
        return (
            f"Adjudicate this options trade decision for {s.symbol}:\n\n"
            f"=== 1. MARKET GROUND TRUTH ===\n"
            f"Spot Price: {s.spot_price:.2f} | ATM Strike: {s.atm_strike:.0f}\n"
            f"EMA-20: {s.ema_20:.2f} | EMA-50: {s.ema_50:.2f} | VWAP: {format(s.vwap, '.2f') if s.vwap is not None else 'UNAVAILABLE'}\n"
            f"RSI: {s.rsi:.2f} | VIX: {format(s.vix, '.2f') if s.vix is not None else 'UNAVAILABLE'} | PCR: {format(s.pcr, '.2f') if s.pcr is not None else 'UNAVAILABLE'}\n"
            f"CE OI Change: {format(s.ce_oi_change, '+,.0f') if s.ce_oi_change is not None else 'UNAVAILABLE'} | PE OI Change: {format(s.pe_oi_change, '+,.0f') if s.pe_oi_change is not None else 'UNAVAILABLE'}\n"
            f"Higher TF Trend: {s.higher_tf_trend} | CPR Regime: {s.cpr_width_type}\n"
            f"Call OI Wall: {s.call_oi_wall or 'N/A'} | Put OI Wall: {s.put_oi_wall or 'N/A'}\n\n"
            f"=== 2. BULL AGENT (Advocating Call CE) ===\n"
            f"Conviction: {bull.confidence}/10 | Strike: {bull.strike}\n"
            f"Thesis: {bull.thesis}\n"
            f"Arguments: {json.dumps(bull.arguments)}\n\n"
            f"=== 3. BEAR AGENT (Advocating Put PE) ===\n"
            f"Conviction: {bear.confidence}/10 | Strike: {bear.strike}\n"
            f"Thesis: {bear.thesis}\n"
            f"Arguments: {json.dumps(bear.arguments)}\n"
        )

    def _parse_and_guardrail(self, data: dict[str, Any], snapshot: MarketSnapshot) -> JudgeAgentOutput:
        from verdict_validation import validated_verdict
        verdict, confidence, strike_val, entry, sl, tgt = validated_verdict(data)
        data = data if isinstance(data, dict) else {}

        # Legacy non-candidate path retains clamps; the small-capital route validates separately.
        if verdict != "NO_TRADE" and entry > 0:
            try:
                if not snapshot.affordable_contracts:
                    sl, tgt = compute_clamped_sl_target(
                        symbol=snapshot.symbol,
                        entry_price=entry,
                        stop_loss=sl,
                        target=tgt,
                        max_loss_inr=700.0,
                        max_gain_inr=1000.0,
                    )
            except ValueError as exc:
                verdict = "NO_TRADE"
                strike_val, entry, sl, tgt = 0.0, 0.0, 0.0, 0.0
                rr_val = 0.0
                rr_str = "N/A"
                selected_strike = None
                data = {**data, "reasoning": f"Risk guardrail rejected trade geometry ({exc}). " + str(data.get("reasoning") or "")}
            else:
                risk = entry - sl
                reward = tgt - entry
                rr_val = round(reward / risk, 2)
                rr_str = f"1:{rr_val}"
                selected_strike = f"{int(strike_val)}{'CE' if verdict == 'BUY CE' else 'PE'}"
        else:
            entry, sl, tgt = 0.0, 0.0, 0.0
            rr_val = 0.0
            rr_str = "N/A"
            selected_strike = None

        reasoning = str(data.get("reasoning") or "Institutional risk evaluation complete.")
        key_risks = [str(v) for v in data.get("key_risks", [])] if isinstance(data.get("key_risks"), list) else []
        risk_warning = "; ".join(key_risks) if key_risks else "Manage risk strictly."

        return JudgeAgentOutput(
            verdict=verdict,
            confidence=confidence,
            research_direction=data.get("research_direction") if data.get("research_direction") in ("BUY CE", "BUY PE", "NO_TRADE") else verdict,
            recommended_strike=strike_val,
            selected_strike=selected_strike,
            entry_price=round(entry, 2),
            stop_loss=round(sl, 2),
            target=round(tgt, 2),
            risk_reward_ratio=rr_str,
            reasoning=reasoning,
            key_risks=key_risks,
            risk_warning=risk_warning,
        )

    def _fallback_output(
        self,
        snapshot: MarketSnapshot,
        bull: BullAgentOutput,
        bear: BearAgentOutput,
    ) -> JudgeAgentOutput:
        """Deterministic institutional CRO decision rule."""
        diff = bull.confidence - bear.confidence
        is_bank = "BANK" in snapshot.symbol.upper()
        strike_val = float(snapshot.atm_strike)

        if diff >= 2 and bull.confidence >= 6:
            verdict = "BUY CE"
            entry = 240.0 if is_bank else 125.0
            sl, tgt = compute_clamped_sl_target(snapshot.symbol, entry, entry - 25.0, entry + 38.0)
            risk = entry - sl
            reward = tgt - entry
            rr_str = f"1:{round(reward / risk, 2)}"
            return JudgeAgentOutput(
                verdict=verdict,
                confidence=bull.confidence,
                recommended_strike=strike_val,
                selected_strike=f"{int(strike_val)}CE",
                entry_price=entry,
                stop_loss=sl,
                target=tgt,
                risk_reward_ratio=rr_str,
                reasoning=(
                    f"CRO Decision: Bullish confluence dominates ({bull.confidence}/10 vs {bear.confidence}/10). "
                    f"Spot is defending EMA-20 and VWAP with Put OI cushion. Recommending BUY {int(strike_val)} CE "
                    f"with disciplined ₹700 max risk stop loss."
                ),
                key_risks=[
                    f"Overhead resistance at {snapshot.spot_price + snapshot.atr:.0f}",
                    "Potential IV contraction on slow consolidation",
                ],
                risk_warning=f"Watch resistance at {snapshot.spot_price + snapshot.atr:.0f}. Keep hard stop loss.",
            )
        elif diff <= -2 and bear.confidence >= 6:
            verdict = "BUY PE"
            entry = 240.0 if is_bank else 125.0
            sl, tgt = compute_clamped_sl_target(snapshot.symbol, entry, entry - 25.0, entry + 38.0)
            risk = entry - sl
            reward = tgt - entry
            rr_str = f"1:{round(reward / risk, 2)}"
            return JudgeAgentOutput(
                verdict=verdict,
                confidence=bear.confidence,
                recommended_strike=strike_val,
                selected_strike=f"{int(strike_val)}PE",
                entry_price=entry,
                stop_loss=sl,
                target=tgt,
                risk_reward_ratio=rr_str,
                reasoning=(
                    f"CRO Decision: Bearish exhaustion confirmed ({bear.confidence}/10 vs {bull.confidence}/10). "
                    f"Spot trading under pressure with Call writing resistance overhead. Recommending BUY {int(strike_val)} PE "
                    f"with strict ₹700 capital protection."
                ),
                key_risks=[
                    f"Support floor near {snapshot.spot_price - snapshot.atr:.0f}",
                    "Short-covering bounce risk if day low holds",
                ],
                risk_warning=f"Support cushion at {snapshot.spot_price - snapshot.atr:.0f}. Exit immediately if SL breached.",
            )
        else:
            return JudgeAgentOutput(
                verdict="NO_TRADE",
                confidence=5,
                recommended_strike=0.0,
                selected_strike=None,
                entry_price=0.0,
                stop_loss=0.0,
                target=0.0,
                risk_reward_ratio="N/A",
                reasoning=(
                    f"CRO Decision: NO TRADE. Market exhibits balanced/conflicting signals "
                    f"(Bull: {bull.confidence}/10, Bear: {bear.confidence}/10). Risk of choppy whip-saw "
                    f"or theta decay inside CPR range is elevated. Capital preservation mandated."
                ),
                key_risks=[
                    "Rangebound sideways chop eroding option premiums",
                    "Conflicting technical indicators lacking directional confluence",
                ],
                risk_warning="Market is rangebound. Wait for a clear directional breakout.",
            )
