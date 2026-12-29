"""Commodity-only debate, research and scheduling. No NSE wallet or broker order calls."""

from __future__ import annotations
from config import automatic_execution_verified
from mcx_pause import pause_active
from gemini_gateway import can_use_model, generate as generate_gemini, check_debate_quota
from debate_runtime import bounded, parallel_agents, debate_context, ROLE_TIMEOUT_SECONDS, ATTEMPT_TIMEOUT_SECONDS, DEBATE_TIMEOUT_SECONDS
import asyncio
import json
import logging
import math
import uuid
import time
from datetime import date, datetime, timedelta
from collections import Counter
from adaptive_memory import number, parse_time, prompt_with_memory
from mcx_market import (IST, configured_mcx_bounds, historical_mcx_bounds, select_contracts,
    resolve_option_future_mapping, get_mcx_paper_state, place_mcx_paper_order, settle_mcx_positions, calculate_mcx_charges,
    ledger_key, _empty_mcx_ledger, mcx_ws_paper_data_allowed, MCX_SMALL_PROFILE,
    activate_small_mcx_wallet, small_mcx_active, MCX_SMALL_DAILY_ENTRIES, MCX_SMALL_POSITION_MAX, MCX_SMALL_TRADE_RISK)
from analysis_readiness import require_analysis_frames, is_analysis_only, recorded_analysis_frames
from quant_engine import validated_bars, frame_features, market_regime, validate_direction, option_validation
from verdict_validation import validated_verdict
from mcx_storage import read, edit, keys

logger = logging.getLogger(__name__)
FRAMES = {'1m':'5d','5m':'15d','15m':'15d','1h':'60d','1d':'1y'}


def session_active(now):
    bounds = configured_mcx_bounds(now)
    return bool(bounds and bounds[0] <= now.astimezone(IST).time() < bounds[1])


def near_close(now):
    bounds = configured_mcx_bounds(now)
    return not bounds or now >= datetime.combine(now.date(), bounds[1], IST) - timedelta(minutes=5)


def memory_summary(trades, now):
    """Measured outcomes only; preserve legacy fills and label their provenance."""
    valid = [(parse_time(t.get('closed_at')),t) for t in trades if number(t.get('net_pnl')) is not None]
    valid = [(d,t) for d,t in valid if d and d <= now]
    days = sorted({d.date() for d,t in valid}, reverse=True)
    result = {}
    for label,n in [('intraday',0),('5_days',5),('30_days',30),('90_days',90)]:
        selected = {now.date()} if n == 0 else set(days[:n])
        rows = [t for d,t in valid if d.date() in selected]
        result[label] = {'sample_size':len(rows),'wins':sum(float(t['net_pnl'])>0 for t in rows),
            'net_pnl':round(sum(float(t['net_pnl']) for t in rows),2),
            'loss_reasons':dict(Counter(str(t.get('exit_reason','UNKNOWN')) for t in rows if float(t['net_pnl'])<0)),
            'ai_fills':sum(t.get('source')=='AI' for t in rows)}
    return result


def daily_summaries(trades):
    """Separate measured realized reports; preserve original records, no causal claims."""
    reports={}
    for t in trades:
        dt=parse_time(t.get('closed_at')); pnl=number(t.get('net_pnl'))
        if not dt or pnl is None: continue
        day=dt.date().isoformat()
        r=reports.setdefault(day,{'date':day,'trades':0,'wins':0,'losses':0,'net_pnl':0.,'estimated_charges':0.,'exit_reasons':{}})
        r['trades']+=1;r['wins']+=int(pnl>0);r['losses']+=int(pnl<0);r['net_pnl']+=pnl
        r['estimated_charges']+=number(t.get('charges')) or 0.
        reason=str(t.get('exit_reason') or 'UNKNOWN');r['exit_reasons'][reason]=r['exit_reasons'].get(reason,0)+1
    for r in reports.values():
        r['net_pnl']=round(r['net_pnl'],2);r['estimated_charges']=round(r['estimated_charges'],2)
    return sorted(reports.values(),key=lambda r:r['date'],reverse=True)


def session_reference(rows, now):
    bounds = configured_mcx_bounds(now)
    if not bounds:
        return None, 'UNKNOWN'
    today = [r for r in rows if datetime.fromtimestamp(r['time'], IST).date()==now.date()]
    if not today or datetime.fromtimestamp(today[0]['time'], IST).time()!=bounds[0]:
        return None, 'UNKNOWN'
    prices=[(r['high']+r['low']+r['close'])/3 for r in today]
    volume=[r['volume'] for r in today]
    if all(v>0 for v in volume):
        return sum(p*v for p,v in zip(prices,volume))/sum(volume),'VWAP'
    return sum(prices)/len(prices),'TYPICAL_PRICE_PROXY'


def risk_guard(data, contract, now, risk, *, max_trades, max_risk_pct, max_loss_pct, generation):
    cfg=data.get('ai_config',{})
    if not cfg.get('enabled') or not cfg.get('auto_execute') or cfg.get('generation')!=generation:
        raise ValueError('MCX automatic execution stopped or configuration changed')
    if not session_active(now) or near_close(now):
        raise ValueError('MCX entry window closed')
    if data.get('positions'):
        raise ValueError('MCX already has an open primary position')
    trades=data.get('trades',[])
    if not small_mcx_active(data):
        today=[t for t in trades if (d:=parse_time(t.get('entered_at'))) and d.date()==now.date() and t.get('source')=='AI']
        if max_trades and len(today)>=max_trades:
            raise ValueError('MCX daily automatic trade cap reached')
        closed=[t for t in trades if (d:=parse_time(t.get('closed_at'))) and d.date()==now.date()]
        pnl=sum(float(t.get('net_pnl',0)) for t in closed)
        start=float(data['cash_balance'])-pnl
        if start<=0 or pnl<=-start*max_loss_pct/100 or -min(pnl,0)+risk>start*max_loss_pct/100:
            raise ValueError('MCX daily loss budget exceeded')
        if risk>float(data['cash_balance'])*max_risk_pct/100:
            raise ValueError('MCX per-trade risk budget exceeded')
    closed=[t for t in trades if (d:=parse_time(t.get('closed_at'))) and d.date()==now.date()]
    for t in trades:
        stamp=parse_time(t.get('closed_at'))
        if stamp and t.get('symbol')==contract.symbol and t.get('exit_reason')=='STOP_LOSS_HIT' and 0<=(now-stamp).total_seconds()<1800:
            raise ValueError('MCX repeat-contract stop-loss cooldown active')
    recent=sorted(closed,key=lambda t:parse_time(t['closed_at']),reverse=True)[:3]
    if len(recent)==3 and all(t.get('exit_reason')=='STOP_LOSS_HIT' for t in recent) and now-parse_time(recent[0]['closed_at'])<timedelta(hours=1):
        raise ValueError('MCX consecutive-loss cooldown active')


def validate_primary_judge(snapshot, verdict, confidence):
    """Explicit activated commodity paper profile: Judge owns strategy, not safety."""
    from quant_engine import VERSION
    frames=snapshot.get('timeframes') or {}
    quality=snapshot.get('data_quality') or {}
    checks={
        'data_quality':not (is_analysis_only(snapshot) or quality.get('mode')=='RECORDED_TEST' or
                                  (quality and quality.get('status')!='FULL')),
        'judge_proposal':verdict in ('BUY CE','BUY PE'),
        'valid_confidence':number(confidence) is not None and 1<=number(confidence)<=10,
        'data':snapshot.get('data_status') in ('live','cached') and snapshot.get('spot_fresh') is True and
               snapshot.get('session_active') is True and (number(snapshot.get('spot_price')) or 0)>0,
        'completed_frames':all((number((frames.get(f) or {}).get('last_start')) or 0)>0 and
                    (number((frames.get(f) or {}).get('count')) or 0)>=50 and
                    (frames.get(f) or {}).get('quality','FULL')=='FULL' for f in FRAMES),
        'exact_mapping':snapshot.get('option_mapping_verified') is True,
    }
    messages={'data_quality':'Partial or invalid market data: analysis only; trade execution blocked.',
              'judge_proposal':'Judge returned NO TRADE or invalid verdict.',
              'valid_confidence':'Judge conviction metadata missing or invalid.',
              'data':'Validated live futures/candle data and active exchange session required.',
              'completed_frames':'Validated completed candles for every required timeframe are missing.',
              'exact_mapping':'Option expiry to exact futures mapping has not been verified.'}
    reasons=[messages[k] for k,passed in checks.items() if not passed]
    return {'version':VERSION,'policy':'mcx-judge-paper-v1','eligible':not reasons,'reasons':reasons,
            'checks':checks,'regime':market_regime(frames)}


async def gemini_json(role, context, memory):
    """Use commodity prompts, not NSE's index-specific risk clamp or VIX assumptions."""
    from config import settings, gemini_models_for_role
    from google import genai
    from google.genai import types
    if not settings.GEMINI_API_KEY:
        raise ValueError('Gemini not configured')
    base = ('You are the '+role+' agent for MCX standard CRUDEOIL futures options. '
        'Only use provided data. Unknown data is unknown; no India VIX, NIFTY, inventory or news assumptions. '
        'Historical outcomes are not guarantees. Return JSON only. ')
    if role=='Judge':
        base += ('Return verdict (BUY CE, BUY PE, or NO_TRADE), integer confidence 1..10, '
            'recommended_strike, entry_price, stop_loss, target, reasoning, key_risks. '
            'Choose an exact listed option in the selected expiry; entry/stop/target are OPTION PREMIUMS, not futures prices. '
            'Compare Bull and Bear arguments to actual market evidence. Select the materially stronger side, or NO_TRADE when evidence is balanced or insufficient. A conflicting indicator or timeframe lowers conviction and should be explained, not independently veto the opportunity. Give a positive market-based stop below entry and target above. Separate directional judgment from deterministic portfolio/execution validation. Include research_direction (BUY CE, BUY PE, or NO_TRADE) when contracts or mapping are unavailable.')
    else:
        base += ('Present the '+('bullish CE' if role=='Bull' else 'bearish PE')+' case. '
            'Return integer confidence 1..10, thesis, arguments (nonempty array of strings). Acknowledge conflicting evidence.')
    evidence=context.get('market',context)
    if role=='Judge' and (evidence.get('small_capital_affordability') or {}).get('required_for_primary'):
        base += ' ₹5,000 MCX paper wallet: propose only an observed affordable exact option contract from small_capital_affordability.contracts. If none qualifies, return NO_TRADE and optionally a directional research bias.'
    if is_analysis_only(evidence):
        base += ' ANALYSIS ONLY: RECORDED_TEST refers to historical candle close, not a current quote. Do not infer unavailable indicators or propose an executable trade. Return NO_TRADE for Judge, with research_direction to describe the evidence-based historical directional view only.'
    client=genai.Client(api_key=settings.GEMINI_API_KEY)
    try:
        role_deadline=time.monotonic()+31
        for idx, model in enumerate(gemini_models_for_role(role)):
            try:
                if role_deadline-time.monotonic()<3: break
                if not await bounded(lambda: can_use_model(model),3,name=f"{role.lower()}_eligibility_sec"): continue
                remaining=role_deadline-time.monotonic()
                if remaining<3: break
                response=await bounded(lambda: generate_gemini(client,is_fallback=(idx > 0),model=model,
                    contents=json.dumps(context,allow_nan=False,separators=(",",":")),config=types.GenerateContentConfig(
                        system_instruction=prompt_with_memory(base,memory),response_mime_type='application/json',temperature=.2,max_output_tokens=3072 if role=="Judge" else 2048)),min(ATTEMPT_TIMEOUT_SECONDS,remaining),name=f"{role.lower()}_{'fallback' if idx else 'primary'}_sec")
                result=json.loads(response.text)
                if not isinstance(result,dict):
                    raise ValueError('Invalid JSON object')
                if role!='Judge':
                    if type(result.get('confidence')) is not int or not 1<=result['confidence']<=10 or not isinstance(result.get('thesis'),str) or not isinstance(result.get('arguments'),list) or not result['arguments'] or not all(isinstance(x,str) for x in result['arguments']):
                        raise ValueError('Invalid agent response')
                if role!='Judge':
                    result={'confidence':result['confidence'],'thesis':result['thesis'][:4000],'arguments':[a[:2000] for a in result['arguments'][:10]]}
                return result
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning('MCX %s Gemini attempt failed',role)
        raise ValueError(f'MCX {role} agent unavailable; no fallback trade')
    finally:
        await client.aio.aclose()


async def build_debate(user_id, future, expiry, *, agent=gemini_json):
    from config import settings
    from angel_service import angel_service as service
    from scrip_master import scrip_master
    from mcx_market import quote_view
    now=datetime.now(IST)
    recorded = not session_active(now)
    if recorded and not settings.CLOUD_PRODUCTION:
        raise ValueError('MCX market session is closed or calendar unverified')
    await service.ensure_contracts()
    _, fut, _, expiry, opts=select_contracts(scrip_master.mcx_contracts(),now.date(),future,expiry)
    if not fut:
        raise ValueError('MCX future unavailable')
    frames={}; missing={}; five=[]; quality={}
    cache_frames=await service.analysis_market_frames('CRUDEOIL',fut) if settings.CLOUD_PRODUCTION else None
    if recorded:
        selected, frames, quality, end = recorded_analysis_frames(cache_frames or {}, now, historical_mcx_bounds)
        five=selected['5m']
        from quant_engine import complete_session_reference
        _,ref,kind=complete_session_reference(five,end,historical_mcx_bounds)
        missing={f:d['reason'] for f,d in quality['frames'].items() if d['status']=='UNAVAILABLE'}
        spot=float(five[-1]['close']); mapped=False
        snap={'future':fut.symbol,'expiry':expiry,'spot_price':spot,'timeframes':frames,'market_regime':market_regime(frames),
            'data_quality':quality,'data_status':'recorded_test','candle_provenance':'mixed_observed_websocket' if any('websocket' in r.get('provenance','') for rows in selected.values() for r in rows) else 'broker_history',
            'spot_fresh':False,'session_active':False,'vwap':ref,'session_reference':kind,'supertrend_direction':frames['5m'].get('supertrend'),
            'external_macro':'UNAVAILABLE','option_mapping_verified':False,'options':[],'missing_frames':missing}
    else:
        if cache_frames is not None:
            selected, frames, quality = require_analysis_frames(cache_frames, datetime.now(IST), historical_mcx_bounds,
                research_only_ws=not mcx_ws_paper_data_allowed(fut,datetime.now(IST)),
                paper_ws=mcx_ws_paper_data_allowed(fut,datetime.now(IST)))
            five=selected['5m']
            missing={f:d['reason'] for f,d in quality['frames'].items() if d['status']=='UNAVAILABLE'}
        else:
            for frame,span in FRAMES.items():
                meta=await service.get_candles_with_meta('CRUDEOIL',frame,span,contract=fut)
                try:
                    if meta.get('source') not in ('live','cached'):
                        raise ValueError(meta.get('reason') or 'Historical candles unavailable')
                    rows=validated_bars(meta['candles'],datetime.now(IST),frame,historical_mcx_bounds)
                    frames[frame]=frame_features(rows)
                    if frame=='5m': five=rows
                except ValueError as exc:
                    frames[frame]={'direction':'UNKNOWN'};missing[frame]=str(exc)
        if not five:
            raise ValueError('MCX 5m data: '+missing.get('5m','Unavailable'))
        fq=(await service.get_token_quotes([('MCX',fut.token)])).get(fut.token)
        if not fq or not service._quote_is_current(fq,settings.BROKER_QUOTE_MAX_AGE_SECONDS):
            raise ValueError('Fresh MCX futures quote unavailable')
        spot=float(fq['ltp']); now=datetime.now(IST)
        strikes=sorted({c.strike for c in opts},key=lambda s:abs(s-spot))[:5]
        choices=[c for c in opts if c.strike in strikes]
        quotes=await service.get_token_quotes([('MCX',c.token) for c in choices])
        mapped=resolve_option_future_mapping(scrip_master.mcx_contracts(),expiry,fut.symbol,settings.MCX_OPTION_FUTURE_MAP)
        if cache_frames is not None:
            cache_frames=await service.analysis_market_frames('CRUDEOIL',fut)
            now=datetime.now(IST)
            if not session_active(now) or not service._quote_is_current(fq,settings.BROKER_QUOTE_MAX_AGE_SECONDS):
                raise ValueError('Fresh MCX futures quote and active session required before analysis')
            selected, frames, quality = require_analysis_frames(cache_frames, now, historical_mcx_bounds,
                research_only_ws=not mcx_ws_paper_data_allowed(fut,now),
                paper_ws=mcx_ws_paper_data_allowed(fut,now))
            five=selected['5m']
            missing={f:d['reason'] for f,d in quality['frames'].items() if d['status']=='UNAVAILABLE'}
            from quant_engine import complete_session_reference
            _,ref,kind=complete_session_reference(five,now,historical_mcx_bounds)
        else:
            ref,kind=session_reference(five,now)
        snap={'future':fut.symbol,'expiry':expiry,'spot_price':spot,'timeframes':frames,'market_regime':market_regime(frames),
            'data_quality':quality,'data_status':'cached' if cache_frames is not None else 'live','candle_provenance':'mixed_observed_websocket' if cache_frames is not None and any('websocket' in r.get('provenance','') for rows in selected.values() for r in rows) else 'broker_history','spot_fresh':True,'session_active':session_active(now),'vwap':ref,'session_reference':kind,
            'supertrend_direction':frames['5m'].get('supertrend'),'external_macro':'UNAVAILABLE','option_mapping_verified':mapped,
            'options':[quote_view(c,quotes.get(c.token)) for c in choices if quotes.get(c.token)],'missing_frames':missing}
    # Informational affordability only; separate NSE ₹5k confirm API never runs MCX.
    # Use actual observed option quote and broker lot, not assumed commodity multipliers.
    from small_capital import affordable_contracts
    observed_options=snap.get('options') or []
    mcx_candidates=affordable_contracts(
        {'data_source':'live' if snap.get('session_active') and mapped else 'unavailable',
         'expiry':{'date':expiry},'atm_strike':spot,
         'chain':[{o['option_type'].lower():o} for o in observed_options if o.get('option_type') in ('CE','PE')]},
        datetime.now(IST),lambda b,s:calculate_mcx_charges(b,s)['total_charges'],
        settings.BROKER_QUOTE_MAX_AGE_SECONDS,settings.QUANT_MAX_SPREAD_PCT)
    primary=await read(ledger_key(user_id,'paper'),_empty_mcx_ledger)
    active_profile=small_mcx_active(primary)
    snap['small_capital_affordability']={'contracts':mcx_candidates,'required_for_primary':active_profile,
        'profile_execution_available':bool(active_profile and mapped and mcx_operator_ready()),
        'note':'₹5,000 MCX-only wallet. One exact broker lot plus estimated charges must fit ₹1,500. Commodity verification, quotes and risk validation still required.' if active_profile else 'Informational only until the user explicitly activates the separate ₹5,000 MCX paper wallet.'}
    memory={'primary':memory_summary(primary.get('trades',[]),now)}
    for ledger in ('champion','challenger'):
        research=await read(ledger_key(user_id,ledger),_empty_mcx_ledger)
        memory[ledger+'_hypothetical']=memory_summary(research.get('trades',[]),now)
    mem='### MCX EPISODIC MEMORY — measured paper and separately labelled research outcomes\n'+json.dumps(memory)
    if agent is gemini_json:
        await bounded(check_debate_quota,10,name="quota_preflight_sec")
    bull,bear=await parallel_agents(lambda: agent('Bull',snap,mem),lambda: agent('Bear',snap,mem))
    judge=await bounded(lambda: agent('Judge',{'market':snap,'bull':bull,'bear':bear},mem),ROLE_TIMEOUT_SECONDS,name="judge_sec")
    verdict,confidence,strike,entry,sl,target=validated_verdict(judge)
    research_quant=validate_direction(snap,verdict,confidence)
    quant=validate_primary_judge(snap,verdict,confidence) if active_profile else research_quant
    if not mapped and not active_profile:
        quant['reasons'].append('Option expiry to exact futures mapping has not been verified.')
    if missing:
        quant['reasons'].append('One or more timeframes unavailable.')
    if active_profile and not mcx_candidates:
        quant['reasons'].append('MCX NO TRADE: no observed affordable one-lot contract within ₹1,500 including charges.')
    elif active_profile and verdict in ('BUY CE','BUY PE') and not any(c['strike']==strike and c['option_type']==verdict[-2:] for c in mcx_candidates):
        quant['reasons'].append('MCX NO TRADE: Judge did not select an observed affordable exact contract.')
    quant['eligible']=not quant['reasons']
    # Store descriptive metadata only after agents and verdict validation.
    # Uses the same completed bars already in memory, no fresh data/AI reads.
    observed_5m={}
    if not recorded:
        try:
            from trade_observation import cached_5m_observation
            observed_5m=cached_5m_observation(five)
        except Exception:
            # Optional reporting metadata must never block a valid debate.
            logger.warning("Saved MCX observation metadata unavailable",exc_info=True)
    return {'observation_cached_5m':observed_5m,'id':uuid.uuid4().hex,'timestamp':now.isoformat(),'future':fut.symbol,'expiry':expiry,
        'spot_price':spot,'technical':frames['5m'],'bull':bull,'bear':bear,'judge':{'verdict':verdict,'confidence':confidence,
        'research_direction':judge.get('research_direction') if judge.get('research_direction') in ('BUY CE','BUY PE','NO_TRADE') else verdict,
        'recommended_strike':strike,'entry_price':entry,'stop_loss':sl,'target':target,'reasoning':str(judge.get('reasoning',''))[:4000]},
        'verdict':verdict if quant['eligible'] else 'NO_TRADE','recommended_strike':strike,
        'quantitative_validation':quant,'research_quantitative_validation':research_quant,'market_snapshot':snap,'memory':memory,'auto_execution_enabled':(settings.MCX_AUTO_EXECUTION_ENABLED and automatic_execution_verified())}


def mcx_operator_ready():
    from config import settings
    return bool(settings.MCX_AUTO_EXECUTION_ENABLED and automatic_execution_verified() and settings.MCX_SPECIFICATIONS_VERIFIED and settings.MCX_CALENDAR_VERIFIED)


def verified_mapping_pairs():
    from config import settings
    try:
        mapping=json.loads(settings.MCX_OPTION_FUTURE_MAP)
        return [{'expiry':d,'future':f} for d,f in mapping.items()
                if isinstance(d,str) and isinstance(f,str) and len(d)==10 and 0<len(f)<=64]
    except (ValueError,TypeError,AttributeError):
        return []


def configured_exact_mapping(future, expiry):
    from config import settings
    try:
        mapping=json.loads(settings.MCX_OPTION_FUTURE_MAP)
        return bool(future and expiry and isinstance(mapping,dict) and mapping.get(expiry)==future)
    except (ValueError,TypeError):
        return False


def _calendar_window_verified(now):
    from config import settings
    try:
        return date.fromisoformat(settings.MCX_SESSION_VALID_FROM)<=now.astimezone(IST).date()<=date.fromisoformat(settings.MCX_SESSION_VALID_UNTIL)
    except (ValueError,TypeError):
        return False


def _expiry_day_or_later(cfg, now):
    """Entries are disabled from the option expiry date, not the FUT expiry."""
    try:
        return date.fromisoformat(cfg.get('expiry') or '')<=now.astimezone(IST).date()
    except (ValueError,TypeError):
        return False


def _rollover_identity(cfg):
    return (cfg.get('generation'),cfg.get('future'),cfg.get('expiry'))


def _explicit_rollover_candidate(contracts, cfg, now):
    """Nearest real unexpired option series AND explicit verified mapping.
    Never infer or skip a missing nearer mapping to a farther configured pair.
    """
    today=now.astimezone(IST).date().isoformat()
    if not configured_exact_mapping(cfg.get('future'),cfg.get('expiry')):
        raise ValueError('MCX rollover waiting: previous selected pair is not operator-verified.')
    valid=[c for c in contracts if c.name=='CRUDEOIL' and c.exchange=='MCX']
    options=[c for c in valid if c.option_type in ('CE','PE') and c.expiry>today]
    if not options:
        raise ValueError('MCX rollover waiting: next option series unavailable in today’s contract master.')
    expiry=min(c.expiry for c in options)
    pair=next((p for p in verified_mapping_pairs() if p['expiry']==expiry),None)
    if not pair or not configured_exact_mapping(pair['future'],expiry):
        raise ValueError(f'MCX rollover waiting: no operator-verified exact futures mapping for next option expiry {expiry}.')
    futures=[c for c in valid if c.option_type=='FUT' and c.expiry>=expiry]
    matches=[c for c in futures if c.symbol==pair['future']]
    if len(matches)!=1:
        raise ValueError('MCX rollover waiting: mapped future missing, expired or ambiguous in today’s contract master.')
    fut=matches[0]
    nearest=min(c.expiry for c in futures)
    # Validate the operator-provided exact mapping against live listed months,
    # never use the nearest expiry as permission to infer an unverified pair.
    if fut.expiry<=expiry or fut.expiry!=nearest or fut.expiry<=today:
        raise ValueError('MCX rollover waiting: mapped future does not match the next option series.')
    series=[c for c in options if c.expiry==expiry]
    if (fut.lot_size!=100 or not math.isfinite(fut.tick_size) or fut.tick_size<=0
            or {c.option_type for c in series} != {'CE','PE'}
            or any(c.lot_size!=fut.lot_size or not math.isfinite(c.tick_size) or c.tick_size<=0 or c.strike<=0 for c in series)):
        raise ValueError('MCX rollover waiting: actual standard CRUDEOIL lots, ticks or listed option sides are not verified.')
    return {'future':fut.symbol,'expiry':expiry,'future_expiry':fut.expiry,'lot_size':fut.lot_size}


async def _rollover_preflight(cfg, now):
    """Fetch only when due for rollover; no debate, quote, broker order or fill."""
    from angel_service import angel_service as service
    from scrip_master import scrip_master
    if not mcx_operator_ready() or not session_active(now) or near_close(now):
        raise ValueError('MCX rollover waiting: operator verification or active calendar entry window unavailable.')
    # ensure_loaded can return a stale fallback. That is insufficient to roll.
    if not await asyncio.wait_for(service.ensure_contracts(),timeout=15) or getattr(scrip_master,'_loaded_on',None)!=now.astimezone(IST).date():
        raise ValueError('MCX rollover waiting: current-day Angel One contract master unavailable.')
    return _explicit_rollover_candidate(scrip_master.mcx_contracts(),cfg,now)


def _rollover_hold_reason(data, cfg, now):
    if data.get('positions') or data.get('pending_orders') or data.get('pending_position'):
        return 'MCX rollover waiting: resolve any open or pending paper position first.'
    if not small_mcx_active(data) or cfg.get('lots')!=1:
        return 'MCX rollover waiting: valid ₹5,000 paper profile and one-lot risk settings required.'
    if not mcx_operator_ready() or not session_active(now) or near_close(now):
        return 'MCX rollover waiting: operator verification or active calendar entry window unavailable.'
    return None



def default_config():
    return {'enabled':False,'auto_execute':False,'interval':10,'lots':1,'max_trades':5,'future':None,'expiry':None,
        'generation':uuid.uuid4().hex,'next_run':None,'lease_until':None,'last_error':None}


async def status(uid):
    from config import settings
    data=await read(ledger_key(uid,'paper'),_empty_mcx_ledger)
    cfg=data.get('ai_config') or {**default_config(),'generation':'not-configured'}
    history=data.get('debates',[])
    now=datetime.now(IST)
    calendar_valid=_calendar_window_verified(now)
    wait=cfg.get('rollover_wait_reason')
    paused=pause_active(now)
    if paused: wait='MCX temporarily paused for NIFTY-only testing until 15:30 IST.'
    elif cfg.get('enabled') and not calendar_valid:
        wait='MCX scheduling waiting: verified calendar validity ended or has not started.'
    return {**cfg,**({'max_trades':0} if small_mcx_active(data) else {}),'rollover_wait_reason':wait,'calendar_valid':calendar_valid,'execution_available':bool(not paused and calendar_valid and not _expiry_day_or_later(cfg,now) and mcx_operator_ready() and small_mcx_active(data) and configured_exact_mapping(cfg.get('future'),cfg.get('expiry'))),
        'wallet_profile':data.get('wallet_profile'), 'operator_verification':mcx_operator_ready(),
        'verified_mapping_pairs':verified_mapping_pairs() if mcx_operator_ready() else [],
        'open_position_count':len(data.get('positions',[])), 'closed_trade_count':len(data.get('trades',[])),
        'profile_limits':{'initial_capital':5000,'max_position_cost':1500,'max_trade_risk':700,'max_daily_risk':None,'max_daily_entries':0,'max_concurrent_positions':1,'continuous_virtual_test':True},
        'configured_mapping_present':configured_exact_mapping(cfg.get('future'),cfg.get('expiry')),
        'shadow_enabled':settings.MCX_SHADOW_ENABLED,'session_active':session_active(datetime.now(IST)) and not paused, 'temporarily_paused':paused,
        'last_debate':history[0] if history else None}


async def configure(uid, payload):
    from config import settings
    if not settings.MCX_RESEARCH_ENABLED:
        raise ValueError('MCX disabled')
    for k in ('enabled','auto_execute'):
        if k in payload and type(payload[k]) is not bool: raise ValueError(f'Invalid {k}')
    for k,lo,hi in [('interval',3,30),('lots',1,20),('max_trades',0,100)]:
        if k in payload and (type(payload[k]) is not int or not lo<=payload[k]<=hi): raise ValueError(f'Invalid {k}')
    for k in ('future','expiry'):
        if k in payload and payload[k] is not None and (not isinstance(payload[k],str) or len(payload[k])>64): raise ValueError(f'Invalid {k}')
    if 'clear_closed_trade_history' in payload and (type(payload['clear_closed_trade_history']) is not bool or payload.get('wallet_profile')!=MCX_SMALL_PROFILE):
        raise ValueError('Clearing old MCX closed history requires explicit initial ₹5,000 profile activation.')
    if 'wallet_profile' in payload and payload['wallet_profile']!=MCX_SMALL_PROFILE:
        raise ValueError('Only explicit small_capital_5000 MCX profile activation is supported.')
    async with edit(ledger_key(uid,'paper'),_empty_mcx_ledger) as data:
        cfg=data.setdefault('ai_config',default_config())
        if payload.get('wallet_profile')==MCX_SMALL_PROFILE and not small_mcx_active(data):
            if payload.get('enabled') or payload.get('auto_execute'):
                raise ValueError('Activate the ₹5,000 profile separately while scheduling is disabled.')
            activate_small_mcx_wallet(data,datetime.now(IST),clear_closed_history=payload.get("clear_closed_trade_history",False))
            cfg.update(lots=1,max_trades=MCX_SMALL_DAILY_ENTRIES)
        elif payload.get('clear_closed_trade_history') and not (data.get('wallet_profile') or {}).get('closed_history_cleared'):
            raise ValueError('₹5,000 profile already activated; subsequent history deletion is not supported by this migration.')
        cfg.update({k:payload[k] for k in ('enabled','auto_execute','interval','lots','max_trades','future','expiry') if k in payload})
        if cfg['enabled'] and (not cfg['future'] or not cfg['expiry']): raise ValueError('Choose an exact MCX future and expiry')
        if cfg['auto_execute'] and not mcx_operator_ready():
            raise ValueError('MCX automatic execution disabled pending commodity verification')
        if cfg['auto_execute'] and not small_mcx_active(data):
            raise ValueError('MCX automatic execution disabled until ₹5,000 paper profile is activated.')
        if small_mcx_active(data):
            if cfg['lots']!=1: raise ValueError('MCX ₹5,000 profile requires exactly one broker lot.')
            cfg['max_trades']=0  # continuous virtual profile; legacy daily setting is ignored
        if cfg['auto_execute'] and not _calendar_window_verified(datetime.now(IST)):
            raise ValueError('MCX automatic execution waits for the operator-verified calendar validity window.')
        if cfg['auto_execute'] and _expiry_day_or_later(cfg,datetime.now(IST)):
            raise ValueError('MCX automatic execution requires an option series after today; expiry-day entries are disabled.')
        if cfg['auto_execute'] and (not cfg['enabled'] or not configured_exact_mapping(cfg['future'],cfg['expiry'])):
            raise ValueError('MCX automatic execution requires enabled scheduling and exact operator-verified future/expiry mapping.')
        cfg.update(generation=uuid.uuid4().hex,next_run=datetime.now(IST).isoformat(),last_error=None,rollover_wait_reason=None)
        # Keep an in-flight lease; its generation will no longer authorize a fill.
    return await status(uid)


async def claim(uid, scheduled):
    now=datetime.now(IST)
    if pause_active(now): return None
    key=ledger_key(uid,'paper')
    candidate=None; preflight_identity=None; wait_reason=None
    if scheduled:
        snapshot=await read(key,_empty_mcx_ledger)
        old=snapshot.get('ai_config') or {}
        lease=parse_time(old.get('lease_until')); due=parse_time(old.get('next_run'))
        if (old.get('enabled') and session_active(now) and not (lease and lease>now)
                and not (due and due>now) and _expiry_day_or_later(old,now)):
            preflight_identity=_rollover_identity(old)
            wait_reason=_rollover_hold_reason(snapshot,old,now)
            if not wait_reason:
                try:
                    candidate=await _rollover_preflight(old,now)
                except (ValueError,TypeError,RuntimeError,asyncio.TimeoutError) as exc:
                    wait_reason=str(exc) if isinstance(exc,ValueError) else 'MCX rollover waiting: contract-master verification unavailable.'
    # Contract-master requests are outside the DB lock; all state is rechecked
    # atomically against the captured generation before a rollover/lease.
    now=datetime.now(IST)
    async with edit(key,_empty_mcx_ledger) as data:
        cfg=data.setdefault('ai_config',default_config())
        lease=parse_time(cfg.get('lease_until'))
        if lease and lease>now: return None
        due=parse_time(cfg.get('next_run'))
        if scheduled and (not cfg['enabled'] or not session_active(now) or (due and due>now)): return None
        if scheduled and _expiry_day_or_later(cfg,now):
            reason=_rollover_hold_reason(data,cfg,now)
            if not reason and _rollover_identity(cfg)!=preflight_identity:
                reason='MCX rollover waiting: scheduled selection changed; verify the updated pair at the next run.'
            if not reason:
                reason=wait_reason
            if not reason and not candidate:
                reason='MCX rollover waiting: next verified option/future pair unavailable.'
            if not reason:
                if candidate['expiry']<=now.date().isoformat() or not configured_exact_mapping(candidate['future'],candidate['expiry']):
                    reason='MCX rollover waiting: verified mapping or option expiry changed before wallet lock.'
            if reason:
                cfg.update(rollover_wait_reason=reason,last_error=reason,
                    next_run=(now+timedelta(minutes=cfg['interval'])).isoformat())
                return None
            previous={'future':cfg['future'],'expiry':cfg['expiry']}
            cfg.update(future=candidate['future'],expiry=candidate['expiry'],generation=uuid.uuid4().hex,
                last_rollover={'from':previous,'to':candidate,'timestamp':now.isoformat()},
                rollover_wait_reason=None,last_error=None)
        token=uuid.uuid4().hex
        cfg.update(lease_until=(now+timedelta(minutes=5)).isoformat(),lease_token=token)
        if scheduled: cfg['next_run']=(now+timedelta(minutes=cfg['interval'],seconds=90)).isoformat()
        return dict(cfg)


class McxFillFreshnessExpired(ValueError):
    """A known uncommitted primary paper intent may retry once from WS/cache."""


def _verdict_current(result, now):
    stamp=parse_time(result.get('timestamp'))
    return bool(stamp and 0<=(now-stamp).total_seconds()<=180)


def mcx_fill_freshness_errors(result, validation, now):
    from config import settings
    from quant_engine import snapshot_frames_current, snapshot_frame_freshness_errors
    errors=[]
    for label,key in (('option quote','quote_exchange_timestamp'),('exact futures quote','futures_exchange_timestamp')):
        stamp=parse_time(validation.get(key))
        if stamp is None:
            errors.append(f'{label} exchange timestamp missing/invalid')
        else:
            age=(now-stamp).total_seconds()
            max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS
            if not 0<=age<=max_age:
                errors.append(f'{label} exchange timestamp outside 0–{max_age:g}s ({age:.2f}s)')
    snapshot=result.get('execution_market_snapshot') or result['market_snapshot']
    if not snapshot_frames_current(snapshot,now,historical_mcx_bounds):
        errors.extend(snapshot_frame_freshness_errors(snapshot,now,historical_mcx_bounds) or ['completed candles changed'])
    return errors


def assert_mcx_fill_current(result, validation, now):
    if pause_active(now) or not session_active(now) or near_close(now) or _expiry_day_or_later(result,now):
        raise ValueError('MCX entry window closed or option expired before fill')
    if not _verdict_current(result,now):
        raise ValueError('MCX original debate expired before fill')
    if not mcx_operator_ready() or not configured_exact_mapping(result['future'],result['expiry']):
        raise ValueError('MCX commodity verification or exact configured mapping missing.')
    if not validation.get('eligible'):
        raise ValueError('MCX executable quote validation not eligible')
    errors=mcx_fill_freshness_errors(result,validation,now)
    if errors:
        raise McxFillFreshnessExpired('MCX execution data expired before wallet fill: '+'; '.join(errors))


async def execution_candidate(result,lots,*,websocket_only=False):
    from config import settings
    from angel_service import angel_service as service
    from scrip_master import scrip_master
    from quant_engine import snapshot_frames_current
    if is_analysis_only(result['market_snapshot']): raise ValueError('Partial-data MCX debate is analysis only; execution blocked')
    now=datetime.now(IST); j=result['judge']; verdict=j['verdict']
    if verdict not in ('BUY CE','BUY PE'): raise ValueError('No eligible AI proposal')
    if not settings.MCX_SPECIFICATIONS_VERIFIED or not settings.MCX_CALENDAR_VERIFIED: raise ValueError('Commodity specifications and official calendar not verified')
    if not session_active(now) or near_close(now): raise ValueError('MCX entry window closed')
    if not _verdict_current(result,now): raise ValueError('MCX debate expired')
    contracts=scrip_master.mcx_contracts()
    if not resolve_option_future_mapping(contracts,result['expiry'],result['future'],settings.MCX_OPTION_FUTURE_MAP): raise ValueError('Verified option mapping required')
    matches=[c for c in contracts if c.expiry==result['expiry'] and c.strike==j['recommended_strike'] and c.option_type==verdict[-2:]]
    if len(matches)!=1: raise ValueError('Exact MCX option contract unavailable or ambiguous')
    c=matches[0]
    if not any(o.get('symbol')==c.symbol and o.get('token')==c.token for o in result['market_snapshot']['options']): raise ValueError('Option was not in observed debate snapshot')
    if c.expiry<=now.date().isoformat(): raise ValueError('MCX expiry-day auto-entry disabled')
    fut=next((f for f in contracts if f.symbol==result['future'] and f.option_type=='FUT'),None)
    if not fut or fut.expiry<=now.date().isoformat() or fut.expiry<c.expiry: raise ValueError('Exact unexpired futures contract unavailable')
    snapshot=result['market_snapshot']
    if snapshot.get('candle_provenance')=='mixed_observed_websocket':
        quality=snapshot.get('data_quality') or {}
        if (quality.get('websocket_paper_eligible') is not True or quality.get('status')!='FULL'
                or quality.get('analysis_only') or quality.get('websocket_research_only')
                or not mcx_ws_paper_data_allowed(fut,now)):
            raise ValueError('MCX WebSocket evidence is not verified for paper execution')
    # A retry may read only the existing completed WS/cache and exact quote
    # tokens; it never invokes contract discovery, historical REST or a model.
    primary=(snapshot.get('small_capital_affordability') or {}).get('required_for_primary')
    if websocket_only:
        if not primary or not mcx_operator_ready() or not configured_exact_mapping(result['future'],result['expiry']):
            raise ValueError('MCX freshness retry requires verified primary paper authorization.')
        cached=await service.analysis_market_frames('CRUDEOIL',fut)
        now=datetime.now(IST)
        selected,frames,quality=require_analysis_frames(cached,now,historical_mcx_bounds,
              research_only_ws=not mcx_ws_paper_data_allowed(fut,now),paper_ws=mcx_ws_paper_data_allowed(fut,now))
        from quant_engine import complete_session_reference
        _,ref,kind=complete_session_reference(selected['5m'],now,historical_mcx_bounds)
        snapshot={**snapshot,'timeframes':frames,'data_quality':quality,'data_status':'cached',
                  'candle_provenance':'mixed_observed_websocket' if any('websocket' in r.get('provenance','') for rows in selected.values() for r in rows) else 'broker_history',
                  'vwap':ref,'session_reference':kind,'supertrend_direction':frames['5m'].get('supertrend'),
                  'market_regime':market_regime(frames)}
        if is_analysis_only(snapshot) or quality.get('status')!='FULL':
            raise ValueError('MCX freshness retry requires complete current cached candles.')
    quotes=await service.get_token_quotes([('MCX',c.token),('MCX',fut.token)],**({'websocket_only':True} if websocket_only else {}))
    q=quotes.get(c.token); fq=quotes.get(fut.token)
    if not fq or not service._quote_is_current(fq,settings.BROKER_QUOTE_MAX_AGE_SECONDS):
        raise McxFillFreshnessExpired('Fresh exact MCX futures quote unavailable before execution')
    if not q or not service._quote_is_current(q,settings.BROKER_QUOTE_MAX_AGE_SECONDS):
        raise McxFillFreshnessExpired('Fresh MCX option quote unavailable before execution')
    if abs(float(fq['ltp'])/result['spot_price']-1)>.0025: raise ValueError('Futures moved materially since debate; run a new debate')
    updated={**snapshot,'spot_price':float(fq['ltp'])}
    if not snapshot_frames_current(updated,datetime.now(IST),historical_mcx_bounds):
        from quant_engine import snapshot_frame_freshness_errors
        raise McxFillFreshnessExpired('MCX completed candles changed before execution: '+'; '.join(snapshot_frame_freshness_errors(updated,datetime.now(IST),historical_mcx_bounds)))
    result['research_rechecked_direction']=validate_direction(updated,verdict,j['confidence'])
    result['rechecked_direction']=validate_primary_judge(updated,verdict,j['confidence']) if primary else result['research_rechecked_direction']
    if not result['rechecked_direction']['eligible']: result['quantitative_validation']['eligible']=False
    if websocket_only:
        result['execution_market_snapshot']=updated
    book=q.get('depth') or {}; bid=number((book.get('buy') or [{}])[0].get('price'));ask=number((book.get('sell') or [{}])[0].get('price'))
    if not ask or not bid or not 0<bid<=ask: raise ValueError('MCX two-sided quote required')
    # Prices snapped conservatively to contract tick; no inferred lot size.
    tick=c.tick_size; sl=round(math.floor(j['stop_loss']/tick)*tick,2);target=round(math.ceil(j['target']/tick)*tick,2)
    stamp=service._parse_exchange_quote_time(q)
    validation=option_validation({'bid':bid,'ask':ask,'ltp':q['ltp'],'exchange_timestamp':stamp.isoformat() if stamp else None},ask,sl,target,c.lot_size*lots,datetime.now(IST),lambda b,s:calculate_mcx_charges(b,s)['total_charges'],max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS)
    futures_stamp=service._parse_exchange_quote_time(fq)
    validation['quote_exchange_timestamp']=stamp.isoformat() if stamp else None
    validation['futures_exchange_timestamp']=futures_stamp.isoformat() if futures_stamp else None
    if primary:
        premium=ask*c.lot_size*lots
        if premium+calculate_mcx_charges(premium,premium)['total_charges']>MCX_SMALL_POSITION_MAX:
            validation['reasons'].append('MCX NO TRADE: actual lot plus estimated charges exceeds ₹1,500 position cap.')
            validation['eligible']=False
        if bid<=sl:
            validation['reasons'].append('MCX NO TRADE: fresh bid has already reached the planned stop.')
            validation['eligible']=False

    if validation['eligible']:
        errors=mcx_fill_freshness_errors(result,validation,datetime.now(IST))
        if errors:
            raise McxFillFreshnessExpired('MCX execution evidence became stale before wallet: '+'; '.join(errors))
    return c,ask,sl,target,validation


async def run(uid, *, future=None, expiry=None, scheduled=False, claimed=None):
    from config import settings
    if pause_active(): raise ValueError('MCX temporarily paused for NIFTY-only testing until 15:30 IST')
    cfg=claimed or await claim(uid,scheduled)
    if not cfg: raise ValueError('MCX debate already in progress or not due')
    result=None;error=None
    try:
        timings={}
        started=time.monotonic()
        with debate_context(timings):
            selected_future=cfg['future'] if scheduled else future or cfg['future']
            selected_expiry=cfg['expiry'] if scheduled else expiry or cfg['expiry']
            result=await asyncio.wait_for(build_debate(uid,selected_future,selected_expiry),DEBATE_TIMEOUT_SECONDS)
        result['timings']={**timings,'analysis_total_sec':round(time.monotonic()-started,3)}
        result['execution']={'status':'NOT_EXECUTED'}
        if is_analysis_only(result.get('market_snapshot', {})):
            result['execution']={'status':'BLOCKED','reason':'Partial data — analysis only'}
        elif (result.get('market_snapshot',{}).get('small_capital_affordability') or {}).get('required_for_primary') and not result.get('quantitative_validation',{}).get('eligible'):
            result['verdict']='NO_TRADE'
            result['execution']={'status':'BLOCKED','reason':'; '.join(result['quantitative_validation'].get('reasons',[])) or 'MCX NO TRADE: independent market/capital validation failed.'}
        elif settings.MCX_SHADOW_ENABLED or (scheduled and cfg['auto_execute'] and (settings.MCX_AUTO_EXECUTION_ENABLED and automatic_execution_verified())):
            try:
                may_retry=bool(scheduled and cfg['auto_execute'] and mcx_operator_ready() and
                    configured_exact_mapping(result['future'],result['expiry']) and
                    (result['market_snapshot'].get('small_capital_affordability') or {}).get('required_for_primary'))
                retry_used=False
                async def retry_candidate(exc):
                    nonlocal retry_used
                    if not may_retry or retry_used: raise exc
                    retry_used=True
                    result['fill_freshness']={'retry_count':1,'first_error':str(exc),'source':'websocket_only'}
                    return await execution_candidate(result,cfg['lots'],websocket_only=True)
                try:
                    c,entry,sl,target,validation=await execution_candidate(result,cfg['lots'])
                except McxFillFreshnessExpired as exc:
                    c,entry,sl,target,validation=await retry_candidate(exc)
                result['option_validation']=validation
                if not validation['eligible'] or not result['quantitative_validation']['eligible']:
                    result['verdict']='NO_TRADE'
                    result['execution']={'status':'BLOCKED','reason':'; '.join(result['quantitative_validation'].get('reasons',[])+validation.get('reasons',[])) or 'Independent validation rejected the proposal'}
                live_cfg=(await read(ledger_key(uid,'paper'),_empty_mcx_ledger)).get('ai_config',{})
                if settings.MCX_SHADOW_ENABLED and not retry_used and 0 < sl < entry < target and (not scheduled or live_cfg.get('generation')==cfg['generation']):
                    for ledger in ('champion','challenger'):
                        if ledger=='challenger' and not (result.get('research_quantitative_validation',result['quantitative_validation'])['eligible'] and result.get('research_rechecked_direction',result['quantitative_validation'])['eligible'] and validation['eligible']): continue
                        try:
                            def shadow_guard(data):
                                if len(data.get('positions',[]))>=20: raise ValueError('Research concurrency cap')
                            await place_mcx_paper_order(uid,c,cfg['lots'],entry,sl,target,datetime.now(IST),ledger=ledger,debate_id=result['id'],guard=shadow_guard)
                        except ValueError as exc: result.setdefault('shadow_rejections',{})[ledger]=str(exc)
                if scheduled and cfg['auto_execute'] and (settings.MCX_AUTO_EXECUTION_ENABLED and automatic_execution_verified()) and result['quantitative_validation']['eligible'] and validation['eligible']:
                    def auto_guard(data):
                        now=datetime.now(IST)
                        if not small_mcx_active(data): raise ValueError('MCX automatic execution requires activated ₹5,000 paper wallet.')
                        live=data.get('ai_config') or {}
                        if (result['future'],result['expiry'])!=(live.get('future'),live.get('expiry')) or _expiry_day_or_later(live,now):
                            raise ValueError('MCX configured pair changed or option series reached expiry day.')
                        if not mcx_operator_ready() or not configured_exact_mapping(result['future'],result['expiry']):
                            raise ValueError('MCX commodity verification or exact configured mapping missing.')
                        risk_guard(data,c,now,validation['metrics']['net_risk'],max_trades=cfg['max_trades'],
                            max_risk_pct=settings.MCX_MAX_RISK_PCT,max_loss_pct=settings.MCX_MAX_DAILY_LOSS_PCT,generation=cfg['generation'])
                        assert_mcx_fill_current(result,validation,now)
                        return now
                    def before_commit():
                        assert_mcx_fill_current(result,validation,datetime.now(IST))
                    async def fill():
                        return await place_mcx_paper_order(uid,c,cfg['lots'],entry,sl,target,datetime.now(IST),
                            debate_id=result['id'],guard=auto_guard,projected_risk=validation['metrics']['net_risk'],
                            before_commit=before_commit)
                    try:
                        result['execution']=await fill()
                    except McxFillFreshnessExpired as exc:
                        c,entry,sl,target,validation=await retry_candidate(exc)
                        result['option_validation']=validation
                        if not validation['eligible'] or not result['quantitative_validation']['eligible']:
                            raise ValueError('; '.join(validation.get('reasons',[])+result['quantitative_validation'].get('reasons',[])) or 'MCX revalidation rejected the proposal')
                        result['execution']=await fill()
                    if retry_used:
                        result['fill_freshness']['outcome']=result['execution']['status']
            except ValueError as exc:
                if result.get('fill_freshness'):
                    result['fill_freshness']['outcome']='BLOCKED'
                result['verdict']='NO_TRADE';result['execution']={'status':'BLOCKED','reason':str(exc)}
        return result
    except asyncio.TimeoutError as exc:
        error='MCX debate timed out';raise ValueError(error) from exc
    except Exception as exc:
        error=str(exc) if isinstance(exc,ValueError) else 'MCX debate failed; inspect backend logs';raise
    finally:
        async with edit(ledger_key(uid,'paper'),_empty_mcx_ledger) as data:
            live=data.setdefault('ai_config',default_config())
            if result: data.setdefault('debates',[]).insert(0,result)
            if live.get('lease_token')==cfg['lease_token']:
                live.update(lease_until=None,last_error=error)


async def history(uid, limit=30, offset=0):
    data=await read(ledger_key(uid,'paper'),_empty_mcx_ledger)
    debates=data.get('debates',[])
    return {'debates':debates[offset:offset+limit],'total':len(debates)}


async def monitor_once(tick_monitor=None):
    from angel_service import angel_service as service
    from config import settings
    now=datetime.now(IST)
    from mcx_exit_monitor import exact_contract, fresh_bid
    from mcx_market import mark_mcx_exit_due,position_due
    from scrip_master import scrip_master
    active=session_active(now)
    if active: await service.ensure_contracts()
    contracts=scrip_master.mcx_contracts() if active else []
    work=[]; tokens=set(); due_tokens=set()
    for ledger in ('paper','champion','challenger'):
        for key in await keys(f'mcx-{ledger}:'):
            uid=int(key.split(':')[1]); state=await get_mcx_paper_state(uid,ledger=ledger)
            positions=state['positions']
            if not positions: continue
            if any(position_due(p,now) and not p.get('exit_intent') for p in positions):
                await mark_mcx_exit_due(uid,ledger,now)
                positions=(await get_mcx_paper_state(uid,ledger=ledger))['positions']
            work.append((uid,ledger,positions))
            tokens.update(str(p['token']) for p in positions if exact_contract(p,contracts,now))
            due_tokens.update(str(p['token']) for p in positions if p.get('exit_intent') and exact_contract(p,contracts,now))
    if tick_monitor: tick_monitor.refresh(work)
    if not active: return
    # Bounded broker requests. Each position uses a fresh executable bid, not stale LTP.
    quotes={}
    for start in range(0,len(tokens),50):
        pairs=[('MCX',t) for t in sorted(tokens)[start:start+50]]
        service.stream.watch(pairs,priority=True)
        quotes.update(await service.get_token_quotes(pairs,priority=True,websocket_only=True))
    # Routine MTM never uses REST. Only a known durable exit intent or due
    # square-off may recover executable bids via scoped REST fallback.
    missing_due=sorted(due_tokens-set(quotes))
    for start in range(0,len(missing_due),50):
        pairs=[('MCX',t) for t in missing_due[start:start+50]]
        quotes.update(await service.get_token_quotes(pairs,priority=True))
    for uid,ledger,positions in work:
        bids={}; ids=set()
        for p in positions:
            if not exact_contract(p,contracts,now): continue
            bid=fresh_bid(p,quotes.get(str(p['token'])),service,settings.BROKER_QUOTE_MAX_AGE_SECONDS)
            if bid is not None:
                bids[str(p['token'])]=bid; ids.add(p['id'])
        if bids: await settle_mcx_positions(uid,bids,ledger=ledger,eligible_ids=ids,due_only=True)


async def monitor_loop(tick_monitor=None):
    while True:
        try: await monitor_once(tick_monitor)
        except asyncio.CancelledError: raise
        except Exception: logger.exception('MCX position monitor failed; no fabricated exits')
        await asyncio.sleep(10 if session_active(datetime.now(IST)) else 60)


async def scheduler_loop():
    from config import settings
    tasks={}
    async def worker(uid,cfg):
        try: await run(uid,scheduled=True,claimed=cfg)
        except Exception: logger.warning('Scheduled MCX debate failed for account %s',uid)
    try:
        while True:
            try:
                tasks={u:t for u,t in tasks.items() if not t.done()}
                if settings.MCX_RESEARCH_ENABLED and not pause_active() and session_active(datetime.now(IST)):
                    for key in await keys('mcx-paper:'):
                        if len(tasks)>=2: break
                        uid=int(key.split(':')[1])
                        if uid in tasks: continue
                        state=await read(key,_empty_mcx_ledger)
                        if not state.get('ai_config',{}).get('enabled'): continue
                        cfg=await claim(uid,True)
                        if cfg: tasks[uid]=asyncio.create_task(worker(uid,cfg))
            except asyncio.CancelledError: raise
            except Exception: logger.exception('MCX scheduler scan failed')
            await asyncio.sleep(15)
    finally:
        for task in tasks.values(): task.cancel()
        await asyncio.gather(*tasks.values(),return_exceptions=True)
