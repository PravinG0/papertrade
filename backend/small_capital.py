"""Independent, paper-only small-capital opportunity validation."""
from datetime import datetime
from quant_engine import number, option_validation, expected_starts, parse_time, nifty_ws_research_only

CAPITAL = 5000.
POSITION_MAX = 2000.
POSITION_PREFERRED = 1000.
MAX_DAILY_LOSS = 700.
MAX_DAILY_TRADES = 3  # legacy isolated wallet / non-NIFTY profiles

def continuous_nifty_paper(initial_capital, underlying, side):
    """Only the ₹5,000 NIFTY long-option simulator can run a virtual deficit."""
    return initial_capital == CAPITAL and underlying == "NIFTY" and side == "BUY"


def affordable_contracts(chain, now, fee_fn, max_age=30., spread_max=2.):
    if not chain or chain.get('data_source') != 'live':
        return []
    expiry = (chain.get('expiry') or {}).get('date')
    if not expiry:
        return []
    results = []
    for row in chain.get('chain', []):
        for ot in ('CE','PE'):
            q = row.get(ot.lower()) or {}
            qty = number(q.get('lot_size') or row.get('lot_size') or chain.get('lot_size'))
            bid, ask, ltp, strike = [number(q.get(k)) for k in ('bid','ask','ltp','strike')]
            stamp = parse_time(q.get('exchange_timestamp'))
            if not q.get('token') or not q.get('symbol') or not qty or qty <= 0 or qty != int(qty):
                continue
            if not stamp or not 0 <= (now-stamp).total_seconds() <= max_age or not all(v and v>0 for v in (bid,ask,ltp,strike)) or bid>ask:
                continue
            spread=100*(ask-bid)/((ask+bid)/2)
            cost=ask*qty+fee_fn(ask*qty,ask*qty)
            if spread > spread_max or cost>POSITION_MAX:
                continue
            results.append(dict(symbol=q['symbol'],strike=strike,option_type=ot,expiry=expiry,lot_size=int(qty),
                bid=bid,ask=ask,ltp=ltp,estimated_total_cost=round(cost,2),spread_pct=round(spread,3),
                exchange_timestamp=stamp.isoformat()))
    return [c for ot in ('CE','PE') for c in sorted((r for r in results if r['option_type']==ot),
        key=lambda r:(r['estimated_total_cost']<POSITION_PREFERRED,abs(r['strike']-float(chain.get('atm_strike') or 0))))[:6]]


def core_ready(snapshot, now=None, bounds=None):
    frames=snapshot.get('timeframes') or {}
    if not (snapshot.get('data_status') in ('live','cached') and snapshot.get('spot_fresh') is True and snapshot.get('session_active') is True):
        return False
    quality=snapshot.get('data_quality') or {}
    if (quality.get('mode')=='RECORDED_TEST' or nifty_ws_research_only(snapshot)
            or (snapshot.get('symbol')!='NIFTY' and snapshot.get('candle_provenance')=='mixed_observed_websocket')):
        return False
    def current(frame):
        f=frames.get(frame) or {}
        if f.get('quality')!='FULL':
            return False
        if now is not None and bounds is not None:
            stamps=expected_starts(now,frame,bounds,1)
            return bool(stamps and f.get('last_start')==stamps[0])
        return True
    return current('5m') and (current('15m') or current('1h'))


def selected_candidate(snapshot, proposal):
    verdict=proposal.get('verdict')
    if verdict not in ('BUY CE','BUY PE'):
        return None
    return next((c for c in snapshot.get('affordable_contracts') or [] if c['strike']==proposal.get('recommended_strike') and c['option_type']==verdict[-2:]),None)


def validate_candidate(snapshot, proposal, quote, now, bounds, fee_fn, all_gemini, max_age=30., spread_max=2.):
    result=dict(eligible=False,reasons=[],warnings=[],contract=None,estimated_total_cost=None,net_risk=None,net_reward=None,
                judge_verdict=proposal.get('verdict'),research_direction=proposal.get('research_direction'),confidence=proposal.get('confidence'),reasoning=proposal.get('reasoning'))
    reasons=result['reasons']; warnings=result['warnings']
    verdict=proposal.get('verdict')
    if not all_gemini: reasons.append('All three agents must complete Gemini analysis.')
    if not core_ready(snapshot,now,bounds): reasons.append('Current validated core candles and live spot required; recorded analysis cannot fill.')
    if verdict not in ('BUY CE','BUY PE'): reasons.append('Judge did not propose a directional option trade.')
    candidate=selected_candidate(snapshot,proposal)
    if not candidate: reasons.append('No selected affordable exact contract.')
    if reasons: return result
    desired='BULLISH' if verdict=='BUY CE' else 'BEARISH'
    for f,data in (snapshot.get('timeframes') or {}).items():
        if data.get('direction')!=desired: warnings.append(f"{f} direction {data.get('direction','UNKNOWN')} differs from proposal.")
    if not quote or quote.get('symbol')!=candidate['symbol'] or quote.get('expiry')!=candidate['expiry'] or quote.get('lot_size')!=candidate['lot_size']:
        reasons.append('Exact fresh contract or broker lot mismatch.')
        return result
    entry=number(quote.get('ask')); old=number(proposal.get('entry_price')); stop=number(proposal.get('stop_loss')); target=number(proposal.get('target'))
    qty=candidate['lot_size']
    if not all(v is not None for v in (entry,old,stop,target)) or not 0<stop<old<target or not entry or entry<=0:
        reasons.append('Invalid Judge trade plan.')
        return result
    # Preserve the absolute market-based stop/target; do not chase a moved quote.
    check=option_validation(quote,entry,stop,target,qty,now,fee_fn,0.,spread_max,max_age)
    reasons.extend(check['reasons'])
    cost=entry*qty+fee_fn(entry*qty,entry*qty)
    metrics=check['metrics']; loss=metrics.get('net_risk'); gain=metrics.get('net_target')
    if cost>POSITION_MAX: reasons.append(f'One real lot plus estimated charges exceeds ₹{POSITION_MAX:,.0f} position budget.')
    if loss is None or not 0<loss<=MAX_DAILY_LOSS: reasons.append('Estimated risk exceeds emergency budget or cannot be calculated.')
    elif loss > MAX_DAILY_LOSS/3: warnings.append('Planned loss consumes more than one-third of daily emergency budget; smaller risk preferred.')
    bid=number(quote.get('bid'))
    if bid is not None and bid<=stop: reasons.append('Current executable exit price has already breached the planned stop.')
    if gain is None or gain<=0: reasons.append('No positive estimated net reward after charges.')
    if cost<POSITION_PREFERRED: warnings.append('Position below preferred ₹1,000 allocation; no artificial minimum spend required.')
    if metrics.get('net_rr',0)<1.5: warnings.append('Estimated net reward/risk below 1.5; not a directional veto.')
    result.update(eligible=not reasons,estimated_total_cost=round(cost,2),net_risk=loss,net_reward=gain,contract={**candidate,**quote,'entry_price':entry,'stop_loss':stop,'target':target,'quantity':qty})
    return result


def portfolio_reasons(rows, validation, now):
    closed=[t for t in rows if t.get('status')=='CLOSED']
    active=[t for t in rows if t.get('status')=='OPEN']
    cash=CAPITAL+sum(float(t.get('net_pnl') or 0) for t in closed)-sum(float(t.get('reserved_cost') or 0) for t in active)
    daily=[t for t in rows if (parse_time(t.get('entered_at')) or datetime.min.replace(tzinfo=now.tzinfo)).date()==now.date()]
    losses=sum(max(0,-float(t.get('net_pnl') or 0)) for t in closed if (parse_time(t.get('closed_at')) or datetime.min.replace(tzinfo=now.tzinfo)).date()==now.date())
    reasons=[]
    if active: reasons.append('One open small-capital paper position is already active.')
    if len(daily)>=MAX_DAILY_TRADES: reasons.append('Three daily small-capital trades already entered.')
    if cash<float(validation.get('estimated_total_cost') or 0): reasons.append('Insufficient isolated paper cash.')
    if losses+sum(float(t.get('planned_risk') or 0) for t in active)+float(validation.get('net_risk') or 0)>MAX_DAILY_LOSS:
        reasons.append('Daily ₹700 emergency risk budget reached.')
    return reasons


def main_wallet_entry_rejection(*, order, fill_price, cash, existing_rows, now, fee_fn, continuous_paper=False):
    """Carry the isolated strategy's caps to the ₹5,000 primary paper wallet.
    Called with DB-backed history under the same portfolio lock as a fill.
    Never replaces the strict market-data/quote or configured risk validators.
    """
    import math
    from risk_budget import long_risk
    try:
        entry, stop, target, qty = float(fill_price), float(order['stop_loss']), float(order['target']), int(order['quantity'])
        if order.get('side') != 'BUY' or qty <= 0 or not all(math.isfinite(x) for x in (entry,stop,target,cash)) or not 0 < stop < entry < target:
            return '₹5,000 main wallet requires a valid long option with stop and target.'
        premium=entry*qty
        cost=premium+fee_fn(premium,premium)
        if not math.isfinite(cost) or cost>POSITION_MAX:
            return f'₹5,000 main wallet: position cost including charges exceeds ₹{POSITION_MAX:,.0f}.'
        if cost>cash and not continuous_paper:
            return '₹5,000 main wallet: insufficient available cash including charges.'
        if any(r.status=='ACTIVE' for r in existing_rows):
            return '₹5,000 main wallet: one open position maximum.'
        day=now.date()
        entries=[r for r in existing_rows if r.status in ('ACTIVE','CLOSED') and (t:=parse_time(r.created_at)) and t.date()==day]
        if not continuous_paper and len(entries)>=MAX_DAILY_TRADES:
            return '₹5,000 main wallet: maximum three entries per day.'
        daily_losses=sum(max(0.,-float(r.realized_pnl or 0)) for r in existing_rows if r.status=='CLOSED' and (t:=parse_time(r.closed_at)) and t.date()==day)
        planned=long_risk(entry,stop,qty,fee_fn)
        if not math.isfinite(planned) or planned<=0 or planned>MAX_DAILY_LOSS:
            return '₹5,000 main wallet: per-trade ₹700 estimated risk budget exceeded.'
        if not continuous_paper and (not math.isfinite(daily_losses+planned) or daily_losses+planned>MAX_DAILY_LOSS):
            return '₹5,000 main wallet: daily ₹700 emergency risk budget exceeded.'
    except (ValueError,TypeError,KeyError,OverflowError):
        return '₹5,000 main wallet: incomplete risk inputs; entry blocked.'
    return None
