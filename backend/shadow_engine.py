"""Live Shadow Trading, Champion vs Challenger comparison, and Dynamic Risk Settings.

All state is stored per-user in existing `app_kv` rows (`shadow-ledger:<uid>`, `risk-config:<uid>`).
Never modifies primary `portfolios` or `paper_trades` tables and requires no schema migration.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from database import AppKVModel, async_session_factory
from paper_engine import calculate_trade_charges

logger = logging.getLogger("shadow_engine")
IST = ZoneInfo("Asia/Kolkata")

DEFAULT_RISK_CONFIG: dict[str, Any] = {
    "max_daily_trades": 5,           # 0 => no-count-limit experimental mode
    "no_count_limit": False,
    "max_daily_loss_inr": 3500.0,
    "max_risk_per_trade_inr": 1000.0,
    "max_open_risk_inr": 2500.0,
    "max_concurrent_positions": 3,
    "max_consecutive_losses": 3,
    "loss_streak_cooldown_minutes": 45,
    "repeat_strike_cooldown_minutes": 30,
    "min_net_rr": 1.5,
    "min_confidence": 8,
}

_locks: dict[int, asyncio.Lock] = {}


def _user_lock(user_id: int) -> asyncio.Lock:
    lock = _locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[user_id] = lock
    return lock


def _empty_ledger() -> dict[str, Any]:
    return {
        "champion_capital": 1000000.0,
        "challenger_capital": 1000000.0,
        "opportunities": [],   # retain all proposals
        "champion_trades": [],
        "challenger_trades": [],
        "small_capital_trades": [],
        "small_capital_decisions": [],
    }


async def _load_kv(session, key: str, default: dict[str, Any]) -> dict[str, Any]:
    row = await session.get(AppKVModel, key)
    if not row or not row.value:
        return json.loads(json.dumps(default))
    data = json.loads(row.value)
    if not isinstance(data,dict):
        raise ValueError('Invalid stored research/risk data; refusing overwrite.')
    return data


async def _save_kv(session, key: str, data: dict[str, Any]) -> None:
    payload = json.dumps(data, default=str)
    row = await session.get(AppKVModel, key)
    if row is None:
        session.add(AppKVModel(key=key, value=payload))
    else:
        row.value = payload


async def get_risk_settings(user_id: Optional[int]) -> dict[str, Any]:
    if user_id is None:
        return dict(DEFAULT_RISK_CONFIG)
    async with async_session_factory() as session:
        stored = await _load_kv(session, f"risk-config:{user_id}", DEFAULT_RISK_CONFIG)
    merged = {**DEFAULT_RISK_CONFIG, **stored}
    return merged


async def update_risk_settings(user_id: int, patch: dict[str, Any]) -> dict[str, Any]:
    async with _user_lock(user_id):
        async with async_session_factory() as session:
            cur = await _load_kv(session, f"risk-config:{user_id}", DEFAULT_RISK_CONFIG)
            for k, default_v in DEFAULT_RISK_CONFIG.items():
                if k not in patch or patch[k] is None:
                    continue
                if isinstance(default_v, bool):
                    cur[k] = bool(patch[k])
                elif isinstance(default_v, int):
                    cur[k] = max(0, int(patch[k]))
                elif isinstance(default_v, float):
                    cur[k] = max(0.0, float(patch[k]))
            if cur.get("no_count_limit"):
                cur["max_daily_trades"] = 0
            await _save_kv(session, f"risk-config:{user_id}", cur)
            await session.commit()
            return {**DEFAULT_RISK_CONFIG, **cur}


def _small_wallet_stats(trades):
    stats=_wallet_stats(trades,5000.)
    return {**stats,'initial_capital':5000.,'available_cash':round(stats['ending_capital']-sum(float(t.get('reserved_cost') or 0) for t in trades if t.get('status')=='OPEN'),2)}


def _wallet_stats(trades: list[dict[str, Any]], initial_capital: float = 1000000.0) -> dict[str, Any]:
    closed = [t for t in trades if t.get("status") == "CLOSED"]
    open_trades = [t for t in trades if t.get("status") == "OPEN"]
    wins = [t for t in closed if float(t.get("net_pnl") or 0) > 0]
    losses = [t for t in closed if float(t.get("net_pnl") or 0) <= 0]
    target_hits = sum(1 for t in closed if t.get("exit_reason") == "TARGET_HIT")
    sl_hits = sum(1 for t in closed if t.get("exit_reason") == "STOP_LOSS_HIT")
    net_pnl = round(sum(float(t.get("net_pnl") or 0) for t in closed), 2)
    fees = round(sum(float(t.get("charges") or 0) for t in closed), 2)
    gross_wins = sum(float(t.get("net_pnl") or 0) for t in wins)
    gross_losses = abs(sum(float(t.get("net_pnl") or 0) for t in losses))
    pf = round(gross_wins / gross_losses, 2) if gross_losses > 0 else (99.0 if gross_wins > 0 else 0.0)

    # Max realized equity drawdown
    eq = initial_capital
    peak = initial_capital
    max_dd = 0.0
    for t in sorted(closed,key=lambda t: str(t.get("closed_at") or "")):
        eq += float(t.get("net_pnl") or 0)
        peak = max(peak, eq)
        max_dd = max(max_dd, peak - eq)

    n = len(closed)
    return {
        "open_count": len(open_trades),
        "closed_count": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round((len(wins) / n) * 100.0, 1) if n else 0.0,
        "target_hit_rate": round((target_hits / n) * 100.0, 1) if n else 0.0,
        "stop_loss_rate": round((sl_hits / n) * 100.0, 1) if n else 0.0,
        "net_pnl": net_pnl,
        "fees": fees,
        "profit_factor": pf,
        "max_drawdown": round(max_dd, 2),
        "expectancy": round(net_pnl / n, 2) if n else 0.0,
        "ending_capital": round(initial_capital + net_pnl, 2),
    }


async def record_debate_opportunity(user_id: Optional[int], session_obj: Any) -> None:
    """Preserve every proposal; only create a hypothetical fill with verified live evidence."""
    if user_id is None: return
    from config import settings, get_session_bounds
    from mcx_storage import edit
    from adaptive_memory import parse_time
    from angel_service import angel_service
    from quant_engine import option_validation
    original = getattr(session_obj,'original_judge_proposal',None) or {}
    verdict = str(original.get('verdict') or getattr(session_obj,'original_judge_verdict',None) or 'NO_TRADE').upper()
    from analysis_readiness import is_analysis_only
    quant = getattr(session_obj,'quantitative_validation',None) or {}
    small = quant.get("small_capital")
    analysis_only = is_analysis_only(session_obj.market_snapshot)
    if analysis_only and (not small or not getattr(session_obj.market_snapshot,"session_active",False)): return
    eligible = bool(quant.get('eligible')) and verdict in ('BUY CE','BUY PE')
    opp = {'id':f'opp-{uuid.uuid4().hex[:10]}','debate_id':session_obj.id,'timestamp':session_obj.timestamp,
           'symbol':session_obj.symbol,'original_verdict':verdict,'original_proposal':original,
           'final_verdict':session_obj.judge.verdict,'challenger_eligible':eligible,'reasons':list(quant.get('reasons') or []),
           'confidence':original.get('confidence'), 'regime':getattr(session_obj.market_snapshot,'market_regime','UNKNOWN')}
    base=None
    try:
        if not analysis_only and settings.NSE_SHADOW_ENABLED and verdict in ('BUY CE','BUY PE') and session_obj.symbol=='NIFTY':
            now=datetime.now(IST); bounds=get_session_bounds(now); stamp=parse_time(session_obj.timestamp)
            if not bounds or not bounds[0]<=now.time()<bounds[1] or not stamp or not 0<=(now-stamp).total_seconds()<=settings.QUANT_MAX_VERDICT_AGE_SECONDS:
                raise ValueError('Snapshot or session not current')
            expiry=session_obj.market_snapshot.option_expiry
            strike=float(original['recommended_strike']); original_entry=float(original['entry_price'])
            sl=float(original['stop_loss']); tgt=float(original['target'])
            if not expiry or not 0<sl<original_entry<tgt: raise ValueError('Original risk geometry invalid')
            quote=await angel_service.get_option_quote('NIFTY',strike,verdict[-2:],expiry=expiry)
            if not quote or quote.get('expiry')!=expiry: raise ValueError('Exact option quote unavailable')
            entry=float(quote['ask']); qty=int(quote['lot_size']); bid=float(quote['bid'])
            if not 0<bid<=entry or not 0<sl<entry<tgt or qty<=0: raise ValueError('Fresh executable quote/risk invalid')
            validation=option_validation(quote,entry,sl,tgt,qty,datetime.now(IST),lambda b,s:calculate_trade_charges(b,s)['total_charges'],settings.QUANT_MIN_NET_RR,settings.QUANT_MAX_SPREAD_PCT)
            quote_stamp=parse_time(quote.get('exchange_timestamp'))
            if not quote_stamp or not 0<=(datetime.now(IST)-quote_stamp).total_seconds()<=settings.BROKER_QUOTE_MAX_AGE_SECONDS: raise ValueError('Stale research quote')
            base={'debate_id':session_obj.id,'symbol':quote['symbol'],'underlying':'NIFTY','option_type':verdict[-2:],
                  'strike':strike,'expiry':expiry,'quantity':qty,'entry_price':entry,'stop_loss':sl,'target':tgt,
                  'status':'OPEN','entered_at':datetime.now(IST).isoformat(),'net_pnl':0.,'charges':0.,'exit_reason':None,
                  'exit_price':None,'verified_entry':True,'entry_quote_timestamp':quote_stamp.isoformat()}
            opp.update(contract=base['symbol'],entry_price=entry,stop_loss=sl,target=tgt,quantity=qty,
                       challenger_eligible=eligible and validation['eligible'],research_status='PRICED')
        else: opp['research_status']='DISABLED_OR_NO_TRADE'
    except (ValueError,TypeError,KeyError,OverflowError) as exc:
        opp.update(research_status='UNPRICED',research_reason=str(exc))
    async with edit(f'shadow-ledger:{user_id}',_empty_ledger) as ledger:
        if any(o.get('debate_id')==session_obj.id for o in ledger.get('opportunities',[])): return
        ledger.setdefault('opportunities',[]).insert(0,opp)
        if small is not None:
            decisions=ledger.setdefault('small_capital_decisions',[])
            decisions.insert(0,{**small,'debate_id':session_obj.id,'timestamp':session_obj.timestamp,
                               'execution_mode':'explicit_paper_only'})
            del decisions[200:]

        if base:
            for strategy in ('champion','challenger'):
                if strategy=='challenger' and not opp['challenger_eligible']: continue
                rows=ledger.setdefault(strategy+'_trades',[])
                active=[t for t in rows if t.get('status')=='OPEN']
                capital=float(ledger.get(strategy+'_capital',1_000_000))+sum(float(t.get('net_pnl') or 0) for t in rows if t.get('status')=='CLOSED')
                reserve=sum(float(t['entry_price'])*int(t['quantity']) for t in active)
                if len(active)<10 and capital-reserve >= base['entry_price']*base['quantity']:
                    rows.insert(0,{**base,'id':f'shd-{uuid.uuid4().hex[:10]}','engine':strategy})


async def primary_small_wallet_active(user_id: int) -> bool:
    from sqlalchemy import select
    from database import PortfolioModel
    from small_capital import CAPITAL
    async with async_session_factory() as db:
        return await db.scalar(select(PortfolioModel.initial_capital).where(PortfolioModel.user_id==user_id)) == CAPITAL


async def execute_small_capital_paper(user_id: int, debate_id: str) -> dict[str, Any]:
    """Explicit confirmation only; isolated simulated ledger, no broker orders."""
    from config import settings,get_session_bounds
    from mcx_storage import edit
    from adaptive_memory import parse_time
    from angel_service import angel_service
    from debate_engine import DebateEngine
    from replay_engine import replay_engine
    from small_capital import core_ready,selected_candidate,validate_candidate,portfolio_reasons
    if user_id is None or replay_engine.is_replaying:
        raise ValueError('Authenticated live paper session required.')
    if await primary_small_wallet_active(user_id):
        raise ValueError('Your ₹5,000 main paper wallet is active; isolated entries are disabled.')
    engine=DebateEngine.get_instance()
    sess=next((x for x in engine.get_debate_history(200) if x.id==debate_id and x.user_id==user_id),None)
    if not sess or sess.symbol!='NIFTY':
        raise ValueError('Current owned NIFTY debate required.')
    proposal=sess.original_judge_proposal or {}
    snapshot=sess.market_snapshot.model_dump()
    now=datetime.now(IST); stamp=parse_time(sess.timestamp); bounds=get_session_bounds(now)
    if not bounds or not bounds[0]<=now.time()<bounds[1] or not stamp or not 0<=(now-stamp).total_seconds()<=settings.QUANT_MAX_VERDICT_AGE_SECONDS or not core_ready(snapshot,now,get_session_bounds):
        raise ValueError('Debate expired or core market data unavailable; run fresh debate.')
    candidate=selected_candidate(snapshot,proposal)
    if not candidate:
        raise ValueError('Judge has no affordable contract to simulate.')
    if not all(a.analysis_source=='gemini' for a in (sess.bull,sess.bear,sess.judge)):
        raise ValueError('All three agents require completed Gemini analysis.')
    quote=await asyncio.wait_for(angel_service.get_option_quote('NIFTY',candidate['strike'],candidate['option_type'],expiry=candidate['expiry']),timeout=8)
    validation=validate_candidate(snapshot,proposal,quote,datetime.now(IST),get_session_bounds,
        lambda b,s:calculate_trade_charges(b,s)['total_charges'],True,settings.BROKER_QUOTE_MAX_AGE_SECONDS,settings.QUANT_MAX_SPREAD_PCT)
    if not validation['eligible']:
        raise ValueError(' '.join(validation['reasons']))
    q=validation['contract']; quote_stamp=parse_time(q.get('exchange_timestamp'))
    async with edit(f'shadow-ledger:{user_id}',_empty_ledger) as ledger:
        rows=ledger.setdefault('small_capital_trades',[])
        if any(t.get('debate_id')==debate_id for t in rows):
            raise ValueError('This debate has already entered the small-capital paper wallet.')
        now=datetime.now(IST); bounds=get_session_bounds(now)
        if not bounds or not bounds[0]<=now.time()<bounds[1] or not quote_stamp or not 0<=(now-quote_stamp).total_seconds()<=settings.BROKER_QUOTE_MAX_AGE_SECONDS or not core_ready(snapshot,now,get_session_bounds):
            raise ValueError('Quote or market snapshot expired while waiting for wallet lock.')
        if replay_engine.is_replaying:
            raise ValueError('Historical replay cannot fill.')
        reasons=portfolio_reasons(rows,validation,now)
        if reasons:
            raise ValueError(' '.join(reasons))
        trade=dict(id=f'shd-{uuid.uuid4().hex[:10]}',debate_id=debate_id,engine='small_capital',
            underlying='NIFTY',symbol=q['symbol'],option_type=q['option_type'],strike=q['strike'],expiry=q['expiry'],
            quantity=q['quantity'],entry_price=q['entry_price'],stop_loss=q['stop_loss'],target=q['target'],
            entered_at=now.isoformat(),status='OPEN',verified_entry=True,entry_quote_timestamp=quote_stamp.isoformat(),
            net_pnl=0.,charges=0.,exit_reason=None,exit_price=None,reserved_cost=validation['estimated_total_cost'],planned_risk=validation['net_risk'])
        rows.insert(0,trade)
        return {'trade':trade,'small_capital':_small_wallet_stats(rows),'paper_only':True}


async def update_shadow_positions(user_id: int, quotes_by_position: dict[str, float]) -> int:
    """Settle verified research entries only. Legacy questionable fills remain untouched."""
    from mcx_storage import edit
    from config import get_session_bounds
    from adaptive_memory import parse_time
    if not quotes_by_position: return 0
    now=datetime.now(IST); bounds=get_session_bounds(now)
    if not bounds or not bounds[0]<=now.time()<bounds[1]: return 0
    from datetime import timedelta
    cutoff=datetime.combine(now.date(),bounds[1],IST)-timedelta(minutes=15)
    settled=0
    async with edit(f'shadow-ledger:{user_id}',_empty_ledger) as ledger:
        for bucket in ('champion_trades','challenger_trades','small_capital_trades'):
            for t in ledger.get(bucket,[]):
                if t.get('status')!='OPEN' or not t.get('verified_entry'): continue
                px=quotes_by_position.get(t['id'])
                if px is None or not math.isfinite(px) or px<=0: continue
                entered=parse_time(t.get('entered_at'))
                if not entered: continue
                reason=('SESSION_SQUAREOFF' if now>=cutoff or entered.date()<now.date() else
                        'STOP_LOSS_HIT' if px<=float(t['stop_loss']) else 'TARGET_HIT' if px>=float(t['target']) else None)
                if not reason: continue
                qty=int(t['quantity']); buy=float(t['entry_price'])*qty; sell=px*qty
                fee=float(calculate_trade_charges(buy,sell)['total_charges'])
                t.update(status='CLOSED',exit_price=round(px,2),exit_reason=reason,closed_at=now.isoformat(),charges=fee,net_pnl=round(sell-buy-fee,2))
                settled+=1
    return settled


async def monitor_shadow_user(user_id):
    from mcx_storage import read
    from angel_service import angel_service
    data=await read(f'shadow-ledger:{user_id}',_empty_ledger)
    open_trades=[t for bucket in ('champion_trades','challenger_trades','small_capital_trades') for t in data.get(bucket,[]) if t.get('status')=='OPEN' and t.get('verified_entry')]
    if not open_trades: return 0
    # Same executable-quote service as primary positions, keyed to exact dated contracts.
    prices=await angel_service.executable_prices(open_trades)
    return await update_shadow_positions(user_id,prices)


async def monitor_shadow_loop():
    from mcx_storage import keys
    from config import get_session_bounds
    while True:
        try:
            now=datetime.now(IST); bounds=get_session_bounds(now)
            if bounds and bounds[0]<=now.time()<bounds[1]:
                for key in await keys('shadow-ledger:'):
                    await monitor_shadow_user(int(key.split(':')[1]))
        except asyncio.CancelledError: raise
        except Exception: logger.exception('Shadow monitor cycle failed')
        await asyncio.sleep(15)


async def get_shadow_summary(user_id: Optional[int]) -> dict[str, Any]:
    if user_id is None:
        return {
            "opportunities_total": 0,
            "accepted_count": 0,
            "rejected_count": 0,
            "champion": _wallet_stats([]),
            "challenger": _wallet_stats([]),
            "recent_opportunities": [],
            "recent_trades": [],
            "small_capital": _small_wallet_stats([]),
            "small_capital_recent_trades": [],
            "small_capital_recent_decisions": [],
            "shared_debate_note": "Shared AI debate with independent Champion (original AI) and Challenger (V6 quant-validated) virtual research wallets. Isolated from primary paper wallet.",
        }
    async with async_session_factory() as db:
        ledger = await _load_kv(db, f"shadow-ledger:{user_id}", _empty_ledger())
    opps = ledger.get("opportunities", [])
    champ_trades = ledger.get("champion_trades", [])
    chall_trades = ledger.get("challenger_trades", [])
    accepted = sum(1 for o in opps if o.get("challenger_eligible"))
    rejected = sum(1 for o in opps if o.get("original_verdict") in ("BUY CE", "BUY PE") and not o.get("challenger_eligible"))
    return {
        "opportunities_total": len(opps),
        "accepted_count": accepted,
        "rejected_count": rejected,
        "champion": _wallet_stats(champ_trades, float(ledger.get("champion_capital", 1000000.0))),
        "challenger": _wallet_stats(chall_trades, float(ledger.get("challenger_capital", 1000000.0))),
        "recent_opportunities": opps[:20],
        "small_capital": _small_wallet_stats(ledger.get("small_capital_trades",[])),
        "small_capital_recent_trades": ledger.get("small_capital_trades",[])[:20],
        "small_capital_recent_decisions": ledger.get("small_capital_decisions",[])[:20],
        "recent_trades": (chall_trades[:10] + champ_trades[:10])[:20],
        "legacy_unverified_count": sum(not t.get("verified_entry") for t in champ_trades+chall_trades),
        "verified_champion": _wallet_stats([t for t in champ_trades if t.get("verified_entry")]),
        "verified_challenger": _wallet_stats([t for t in chall_trades if t.get("verified_entry")]),
        "shared_debate_note": "Shared AI debate with independent Champion (original AI) and Challenger (V6 quant-validated) virtual research wallets. Isolated from primary paper wallet.",
    }
