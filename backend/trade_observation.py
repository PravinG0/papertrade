"""Deterministic, observation-only review of already saved primary paper fills.

No broker/LLM calls, execution decisions, risk mutations or new storage. Missing
evidence is null; an earlier proposal quote or model Greek is never presented
as the actual entry quote, and a planned stop is not the observed trigger.
"""
from datetime import date
from adaptive_memory import number, object_json, parse_time
from sqlalchemy import or_, select

NOTE = ("Recorded paper fills and point-in-time evidence only. Null means unknown. "
        "Earlier debate data is explicitly labelled; outcome correlation does not establish causation. "
        "No additional broker/AI calls or changes to trading decisions.")


def _num(value):
    return number(value) if value is not None and not isinstance(value, bool) else None


def _first(*values):
    return next((v for v in values if v is not None), None)


def _stamp(value):
    return str(value) if parse_time(value) else None


def _distance(spot, level):
    return round(spot - level, 4) if spot is not None and level is not None else None


def _exact_option(snapshot, symbol, token=None):
    rows = (snapshot.get("options") or []) + (snapshot.get("affordable_contracts") or [])
    return next((r for r in rows if isinstance(r, dict) and r.get("symbol") == symbol
                 and (token is None or r.get("token") is not None and str(r["token"]) == str(token))), {})


def cached_5m_observation(rows):
    """Describe already validated completed bars; no external calls or prompt changes."""
    values=[]
    for r in rows[-200:]:
        o,h,l,c,t=(_num(r.get(k)) for k in ("open","high","low","close","time"))
        if not all(v is not None and v>0 for v in (o,h,l,c,t)) or l>min(o,c) or h<max(o,c) or h<l:
            return {}
        if values and t<=values[-1][4]:
            return {}
        values.append((o,h,l,c,t))
    if len(values)<21:
        return {}
    closes=[v[3] for v in values]
    gains=[max(0,b-a) for a,b in zip(closes,closes[1:])]
    losses=[max(0,a-b) for a,b in zip(closes,closes[1:])]
    ag,al=sum(gains[:14])/14,sum(losses[:14])/14
    for gain,loss in zip(gains[14:],losses[14:]):
        ag,al=(13*ag+gain)/14,(13*al+loss)/14
    rsi=100. if al==0 and ag>0 else (50. if al==0 else 100-100/(1+ag/al))
    low=min(v[2] for v in values[-21:-1])
    high=max(v[1] for v in values[-21:-1])
    last=closes[-1]
    return {"source":"already_validated_completed_5m_bars",
            "last_completed_start":values[-1][4], "rsi_14":round(rsi,4),
            "prior_20_completed_low":low, "prior_20_completed_high":high,
            "last_close_vs_prior_20_range":"ABOVE" if last>high else ("BELOW" if last<low else "WITHIN")}


def _market(snapshot, stage, debate):
    # A manual or malformed legacy row cannot borrow the latest market readings.
    quality = snapshot.get("data_quality") or {}
    observed = bool(stage != "unavailable" and snapshot.get("data_status") in ("live", "cached")
                    and snapshot.get("spot_fresh") is True)
    spot = _num(snapshot.get("spot_price")) if observed else None
    frame_data = snapshot.get("timeframes") or {}
    frames = {}
    if observed:
        for label in ("1m", "5m", "15m", "1h", "1d"):
            f = frame_data.get(label) or {}
            frames[label] = {
                "direction": f.get("direction"),
                "ema20": _num(f.get("ema20")),
                "ema50": _num(f.get("ema50")),
                "close": _num(f.get("close")),
                "atr_pct": _num(f.get("atr_pct")),
                "ema_separation_atr": _num(f.get("separation_atr")),
                "supertrend": f.get("supertrend"),
                "last_completed_start": _num(f.get("last_start")),
            }
    five = frame_data.get("5m") or {}
    extras = debate.get("observation_cached_5m") or {}
    # Cached post-debate metadata belongs only to the debate (never the later
    # entry-snapshot stage). No inferred level from a recommended option strike.
    if stage != "debate_snapshot" or not observed:
        extras = {}
    support = _num(snapshot.get("put_oi_wall")) if observed else None
    resistance = _num(snapshot.get("call_oi_wall")) if observed else None
    day_low = _num(snapshot.get("day_low")) if observed else None
    day_high = _num(snapshot.get("day_high")) if observed else None
    prior_low = _num(extras.get("prior_20_completed_low"))
    prior_high = _num(extras.get("prior_20_completed_high"))
    # Agent-stated levels are useful research context, not independently
    # verified support/resistance or proof that a breakout occurred.
    agent_levels=[]
    if observed:
        for role in ("bull","bear"):
            for key,val in ((debate.get(role) or {}).get("key_levels") or {}).items():
                level=_num(val)
                kind=next((kind for kind in ("support","resistance") if kind in str(key).lower()),None)
                if kind and level is not None and level>0:
                    agent_levels.append({"source":role+"_reported_level","kind":kind,
                                         "level":level,"spot_minus_level":_distance(spot,level)})
    return {
        "source": stage,
        "snapshot_timestamp": _stamp(snapshot.get("timestamp") or (debate.get("timestamp") if stage == "debate_snapshot" else None)),
        "spot_exchange_timestamp": _stamp(snapshot.get("spot_exchange_timestamp")),
        "data_status": snapshot.get("data_status"),
        "data_quality": quality.get("status"),
        "underlying_price": spot,
        "rsi_5m": _num(_first(snapshot.get("rsi"), five.get("rsi"), extras.get("rsi_14"))) if observed else None,
        "vwap_or_session_reference": _num(snapshot.get("vwap")) if observed else None,
        "session_reference_kind": snapshot.get("session_reference") if observed else None,
        "ema20_5m": _num(_first(snapshot.get("ema_20"), five.get("ema20"))) if observed else None,
        "ema50_5m": _num(_first(snapshot.get("ema_50"), five.get("ema50"))) if observed else None,
        "vix": _num(snapshot.get("vix")) if observed else None,
        "pcr": _num(snapshot.get("pcr")) if observed else None,
        "market_regime": snapshot.get("market_regime") if observed else None,
        "timeframes": frames,
        "levels": {
            "semantics":"Stored OI walls, range observations and separately agent-reported levels; not independently confirmed support/resistance.",
            "agent_reported_levels":agent_levels,
            "put_oi_wall": support,
            "spot_minus_put_oi_wall": _distance(spot, support),
            "call_oi_wall": resistance,
            "spot_minus_call_oi_wall": _distance(spot, resistance),
            "day_low": day_low,
            "spot_minus_day_low": _distance(spot, day_low),
            "day_high": day_high,
            "spot_minus_day_high": _distance(spot, day_high),
            "prior_20_completed_low": prior_low,
            "spot_minus_prior_20_low": _distance(spot, prior_low),
            "prior_20_completed_high": prior_high,
            "spot_minus_prior_20_high": _distance(spot, prior_high),
            "completed_5m_breakout_context": extras.get("last_close_vs_prior_20_range"),
        },
    }


def _option(trade, snapshot, debate, stage, market):
    earlier = debate.get("market_snapshot") or {}
    token = trade.get("token") if market == "MCX" else None
    quote = _exact_option(snapshot, trade.get("symbol"), token)
    quote_stage = stage if quote else None
    if not quote:
        quote = _exact_option(earlier, trade.get("symbol"), token)
        quote_stage = "debate_snapshot" if quote else None
    # Snapshot chain quote is distinct from the separately fetched validated ask.
    bid, ask = _num(quote.get("bid")), _num(quote.get("ask"))
    preview_option = (debate.get("quantitative_validation") or {}).get("option") or {}
    preview = preview_option.get("one_lot_preview") or {}
    exact_preview = preview.get("symbol") == trade.get("symbol")
    greeks = preview_option.get("greeks_estimate") if exact_preview else None
    estimate = greeks if isinstance(greeks, dict) else {}
    validation = snapshot.get("execution_validation") if stage == "entry_execution_snapshot" else None
    if market == "MCX":
        validation = debate.get("option_validation") if debate.get("id")==trade.get("debate_id") else None
    validation = validation or {}
    metrics = validation.get("metrics") or {}
    expiry = _first(trade.get("expiry"), snapshot.get("option_expiry"), snapshot.get("expiry"),
                    quote.get("expiry"), preview.get("expiry") if exact_preview else None)
    entry_at = parse_time(trade.get("entry_time") or trade.get("entered_at") or trade.get("created_at"))
    try:
        days = (date.fromisoformat(str(expiry)) - entry_at.date()).days if entry_at else None
    except (ValueError, TypeError):
        days = None
    return {
        "expiry": expiry,
        "calendar_days_to_expiry_at_entry": days,
        "observed_chain_quote_source": quote_stage,
        "observed_chain_quote_timestamp": _stamp(quote.get("exchange_timestamp")),
        "observed_chain_bid": bid,
        "observed_chain_ask": ask,
        "observed_chain_ltp": _num(quote.get("ltp")),
        "observed_chain_spread_pct": round(100*(ask-bid)/((ask+bid)/2),3) if bid and ask and 0<bid<=ask else None,
        "observed_chain_volume": _num(quote.get("volume")),
        "observed_chain_open_interest": _num(quote.get("oi")),
        "execution_validation_timestamp": _stamp(validation.get("quote_exchange_timestamp")),
        "execution_validated_spread_pct": _num(metrics.get("spread_pct")),
        "execution_estimated_net_risk": _num(metrics.get("net_risk")),
        "execution_estimated_net_reward": _num(metrics.get("net_target")),
        "execution_estimated_net_rr": _num(metrics.get("net_rr")),
        "greeks_estimate_source": "debate_one_lot_preview_model" if estimate.get("status") == "estimated" else None,
        "greeks_estimate_basis": estimate.get("basis") if estimate.get("status") == "estimated" else None,
        "greeks_estimate": {k:_num(estimate.get(k)) for k in ("iv","delta","gamma","theta","vega","rho")} if estimate.get("status") == "estimated" else None,
    }


def summarize_trade(trade, *, market, debate=None, entry_snapshot=None, exit_intent=None):
    debate, entry_snapshot, exit_intent = debate or {}, entry_snapshot or {}, exit_intent or {}
    stage = "entry_execution_snapshot" if entry_snapshot else ("debate_snapshot" if debate.get("market_snapshot") else "unavailable")
    snapshot = entry_snapshot or debate.get("market_snapshot") or {}
    closed = trade.get("status") == "CLOSED"
    entry = _num(trade.get("entry_price"))
    exit_price = _num(trade.get("exit_price")) if closed else None
    qty = _num(trade.get("quantity"))
    entry_at = _stamp(trade.get("entry_time") or trade.get("entered_at") or trade.get("created_at"))
    settled_at = _stamp(trade.get("exit_time") or trade.get("closed_at")) if closed else None
    entry_dt, settled_dt = parse_time(entry_at), parse_time(settled_at)
    reason = trade.get("exit_reason") if closed else None
    trigger_dt = parse_time(exit_intent.get("observed_at"))
    # Require exact linked instrument and actual crossing reason, not a later
    # threshold or a made-up trigger inferred from the final exit.
    trigger_valid = bool(closed and exit_intent.get("symbol") == trade.get("symbol")
                         and exit_intent.get("reason") == reason and entry_dt and settled_dt
                         and trigger_dt and entry_dt <= trigger_dt <= settled_dt)
    trigger_price = _num(exit_intent.get("observed_price")) if trigger_valid else None
    signed_factor = 1 if trade.get("side") == "BUY" else (-1 if trade.get("side") == "SELL" else None)
    # Positive = adverse. A rebound after a stop crossing may be favorable
    # relative to the actual trigger but still a stopped-out trade.
    adverse = (round((trigger_price-exit_price)*signed_factor,4)
               if trigger_price is not None and exit_price is not None and signed_factor is not None else None)
    stop, target = _num(trade.get("stop_loss")), _num(trade.get("target"))
    level = stop if reason == "STOP_LOSS_HIT" else (target if reason == "TARGET_HIT" else None)
    fees = _num(_first(trade.get("total_charges"), trade.get("charges"))) if closed else None
    net = _num(_first(trade.get("realized_pnl"), trade.get("net_pnl"))) if closed else None
    gross = _num(trade.get("gross_pnl")) if closed else None
    gross_source = "stored" if gross is not None else None
    if gross is None and net is not None and fees is not None:
        gross, gross_source = round(net+fees,2), "derived_from_saved_net_plus_charges"
    return {
        "market": market, "trade_id": trade.get("id") or trade.get("pos_id"),
        "symbol": trade.get("symbol"), "option_type": trade.get("option_type"),
        "side": trade.get("side"), "quantity": qty, "status": trade.get("status"),
        "entry": {"price": entry, "timestamp": entry_at, "stop_loss": stop, "target": target},
        "exit": {"price": exit_price, "timestamp": settled_at, "reason": reason,
                 "saved_trigger_price": trigger_price,
                 "saved_trigger_timestamp": _stamp(exit_intent.get("observed_at")) if trigger_valid else None,
                 "trigger_source": "saved_exit_intent" if trigger_valid else None,
                 "planned_level": level,
                 "exit_minus_planned_level": round(exit_price-level,4) if exit_price is not None and level is not None else None,
                 "adverse_fill_vs_observed_trigger_per_unit": adverse,
                 "adverse_fill_vs_observed_trigger_amount": round(adverse*qty,2) if adverse is not None and qty is not None else None,
                 "trigger_to_fill_seconds": (settled_dt-trigger_dt).total_seconds() if trigger_valid else None},
        "accounting": {"gross_pnl": gross, "gross_source": gross_source, "charges": fees, "net_pnl": net},
        "debate": {"id": debate.get("id"), "original_verdict": debate.get("original_judge_verdict") or (debate.get("judge") or {}).get("verdict"),
                   "final_verdict": (debate.get("judge") or {}).get("verdict") if market == "NIFTY" else debate.get("verdict"),
                   "confidence": _num((debate.get("judge") or {}).get("confidence")),
                   "bull_confidence": _num((debate.get("bull") or {}).get("confidence")),
                   "bear_confidence": _num((debate.get("bear") or {}).get("confidence"))},
        "market_at_entry": _market(snapshot, stage, debate),
        "option_at_entry": _option(trade, snapshot, debate, stage, market),
    }


def _date_slice(trade, target):
    entry = parse_time(trade.get("entry_time") or trade.get("entered_at") or trade.get("created_at"))
    exit_at = parse_time(trade.get("exit_time") or trade.get("closed_at"))
    if not (entry and entry.date()==target or exit_at and exit_at.date()==target):
        return None
    if entry and entry.date() > target:
        return None
    if exit_at and exit_at.date()>target:
        # Historical report must not disclose tomorrow's eventual outcome.
        return {**trade, "status":"OPEN", "exit_price":None, "exit_time":None, "closed_at":None,
                "exit_reason":None, "exit_intent":None, "net_pnl":None, "realized_pnl":None,
                "gross_pnl":None, "total_charges":None, "charges":None}
    return trade


async def nifty_observations(user_id, date_str, *, trades=None):
    from datetime import timedelta
    from database import AITradeEvidenceModel, AppKVModel, DebateRecordModel, PaperTradeModel, async_session_factory
    from exit_monitor import PREFIX
    target=date.fromisoformat(date_str)
    async with async_session_factory() as db:
        if trades is None:
            # Bounded query around the IST day; tolerate legacy offset dates.
            days=[(target+timedelta(days=d)).isoformat() for d in (-1,0,1)]
            filters=[column.startswith(day) for column in (PaperTradeModel.created_at,
                     PaperTradeModel.closed_at) for day in days]
            rows=(await db.scalars(select(PaperTradeModel).where(
                PaperTradeModel.user_id==user_id,PaperTradeModel.underlying=="NIFTY",or_(*filters)))).all()
            trades=[r.to_dict() for r in rows]
        daily=[t for row in trades if row.get("underlying")=="NIFTY"
               and row.get("user_id",user_id)==user_id and row.get("exit_reason")!="REPLAY_STOPPED"
               and (t:=_date_slice(row,target))]
        ids={t.get("id") or t.get("pos_id") for t in daily}-{None}
        evidence_rows=(await db.scalars(select(AITradeEvidenceModel).where(
            AITradeEvidenceModel.user_id==user_id,AITradeEvidenceModel.position_id.in_(ids)))).all() if ids else []
        evidence={r.position_id:r for r in evidence_rows}
        dids={r.debate_id for r in evidence_rows}
        debates=(await db.scalars(select(DebateRecordModel).where(DebateRecordModel.user_id==user_id,
            or_(DebateRecordModel.position_id.in_(ids),DebateRecordModel.id.in_(dids)))
            .order_by(DebateRecordModel.created_at.desc()))).all() if ids else []
        by_id,by_pos={},{}
        for r in debates:
            payload=object_json(r.payload)
            if not payload: continue
            by_id[r.id]={**payload,"id":r.id}
            if r.position_id: by_pos.setdefault(r.position_id, by_id[r.id])
        intent_rows=(await db.scalars(select(AppKVModel).where(
            AppKVModel.key.in_([PREFIX+pid for pid in ids])))).all() if ids else []
        intents={}
        for row in intent_rows:
            pid=row.key[len(PREFIX):]
            data=object_json(row.value)
            if data.get("user_id")==user_id and data.get("position_id")==pid:
                intents[pid]=data
        result=[]
        for t in daily:
            pid=t.get("id") or t.get("pos_id")
            e=evidence.get(pid)
            # Manual AI fills preserve their earlier debate snapshot, but did
            # not execute the automatic fresh-snapshot validation pipeline.
            saved=object_json(e.snapshot) if e else {}
            snap=saved if e and e.auto_executed and saved.get("quant_version")=="quant-v1" and (saved.get("execution_validation") or {}).get("eligible") else {}
            debate=by_id.get(e.debate_id,{}) if e else by_pos.get(pid,{})
            if e and not debate and saved and not snap:
                debate={"id":e.debate_id,"market_snapshot":saved}
            result.append(summarize_trade(t,market="NIFTY",debate=debate,entry_snapshot=snap,
                                          exit_intent=intents.get(pid)))
        return sorted(result,key=lambda r: r["entry"]["timestamp"] or "")


async def mcx_observations(user_id,date_str):
    from mcx_market import ledger_key, _empty_mcx_ledger
    from mcx_storage import read
    target=date.fromisoformat(date_str)
    # One existing, account-scoped cached ledger read; no quote fetch or edits.
    data=await read(ledger_key(user_id,"paper"),_empty_mcx_ledger)
    debates={d.get("id"):d for d in data.get("debates",[]) if d.get("id")}
    result=[]
    for row in data.get("positions",[])+data.get("trades",[]):
        trade=_date_slice(row,target)
        if not trade or trade.get("exit_reason") in ("REPLAY_STOPPED","WALLET_RESET"): continue
        result.append(summarize_trade(trade,market="MCX",debate=debates.get(trade.get("debate_id")),
                                      exit_intent=trade.get("exit_intent")))
    return sorted(result,key=lambda r:r["entry"]["timestamp"] or "")


async def daily_observations(user_id,date_str,market="ALL"):
    date.fromisoformat(date_str)
    if market not in ("ALL","NIFTY","MCX"):
        raise ValueError("Unknown observation market")
    rows=[]
    if market in ("ALL","NIFTY"):
        rows.extend(await nifty_observations(user_id,date_str))
    if user_id is not None and market in ("ALL","MCX"):
        rows.extend(await mcx_observations(user_id,date_str))
    return {"date":date_str,"market":market,"observation_only":True,"note":NOTE,"trades":rows}


def observation_markdown(rows):
    def fmt(v):
        return "Unknown" if v is None else str(v)
    lines=["## Observed entry, option and exit quality",NOTE]
    for r in rows:
        entry, exit_, market, opt, pnl = r["entry"],r["exit"],r["market_at_entry"],r["option_at_entry"],r["accounting"]
        lvl=market["levels"]
        lines.extend([
            f"- **{r['symbol']} ({r['trade_id']})**: entry {fmt(entry['price'])} at {fmt(entry['timestamp'])}; "
            f"exit {fmt(exit_['price'])} at {fmt(exit_['timestamp'])}; reason {fmt(exit_['reason'])}.",
            f"  - Evidence: {market['source']}; RSI 5m {fmt(market['rsi_5m'])}; underlying {fmt(market['underlying_price'])}; "
            f"spot−put wall {fmt(lvl['spot_minus_put_oi_wall'])}; spot−call wall {fmt(lvl['spot_minus_call_oi_wall'])}; "
            f"regime {fmt(market['market_regime'])}; expiry {fmt(opt['expiry'])}; validated spread % {fmt(opt['execution_validated_spread_pct'])}.",
            f"  - Saved trigger {fmt(exit_['saved_trigger_price'])} at {fmt(exit_['saved_trigger_timestamp'])}; "
            f"adverse trigger-to-fill amount {fmt(exit_['adverse_fill_vs_observed_trigger_amount'])}; "
            f"gross {fmt(pnl['gross_pnl'])}, charges {fmt(pnl['charges'])}, net {fmt(pnl['net_pnl'])}.",
        ])
    if not rows: lines.append("No saved trades for the selected day.")
    return lines
