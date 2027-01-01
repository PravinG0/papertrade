"""NSE tick-triggered exit intents, persisted before execution. No broker order calls.
The first observed crossing is retained even if price rebounds. If a fill cannot be
validated, the intent remains due; the next fresh executable quote is used, not a
historical trigger price. Transport downtime cannot be reconstructed from this queue.
"""
import asyncio
import logging
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from adaptive_memory import parse_time

IST=ZoneInfo('Asia/Kolkata')
LOG=logging.getLogger(__name__)
PREFIX='exit-intent-v621:'


def trigger_reason(position, price):
    if not math.isfinite(price) or price<=0: return None
    long=position['side']=='BUY'
    stop=position.get('stop_loss'); target=position.get('target')
    if stop and (price<=stop if long else price>=stop): return 'STOP_LOSS_HIT'
    if target and (price>=target if long else price<=target): return 'TARGET_HIT'
    return None


def exit_due(position, now, bounds):
    entered=parse_time(position.get('created_at') or position.get('entry_time'))
    if entered is None: return False
    if entered.date()<now.date(): return True
    return bool(bounds and now>=datetime.combine(now.date(),bounds[1],IST)-timedelta(minutes=15))


def executable_side(quote, side):
    try:
        depth=quote['depth']; bid=float(depth['buy'][0]['price']); ask=float(depth['sell'][0]['price'])
        if math.isfinite(bid) and math.isfinite(ask) and 0<bid<=ask:
            return bid if side=='BUY' else ask
    except (KeyError,IndexError,TypeError,ValueError,OverflowError): pass
    return None


class ExitMonitor:
    def __init__(self, engine, service):
        self.engine=engine; self.service=service
        self.pending={}; self.wake=asyncio.Event()
        self.durable={}; self.errors=0

    def on_tick(self, key, quote):
        """Synchronous callback: no network, no DB writes, no unbounded tick queue."""
        from config import get_session_bounds
        from broker_stream import fresh
        from config import settings
        if key[0] not in ('NFO','BFO') or not fresh(quote,max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS): return
        stamp=datetime.fromtimestamp(quote['_feed_epoch'],IST)
        bounds=get_session_bounds(stamp)
        if not bounds or not bounds[0]<=stamp.time()<bounds[1]: return
        for pid,p in tuple(self.engine.active_positions.items()):
            if pid in self.pending or pid in self.durable: continue
            contract=self.service._pick_contract(p['symbol'],p['underlying'],p['strike'],p['option_type'])
            if not contract or contract.symbol!=p['symbol'] or (contract.exchange,str(contract.token))!=key: continue
            entered=parse_time(p.get('created_at') or p.get('entry_time'))
            if entered is None or stamp<entered: continue
            price=executable_side(quote,p['side'])
            reason=trigger_reason(p,price) if price is not None else None
            if reason:
                self.pending[pid]={'reason':reason,'observed_price':price,'observed_at':stamp.isoformat(),'symbol':p['symbol']}
                self.wake.set()

    async def restore(self):
        from mcx_storage import keys, read
        for key in await keys(PREFIX):
            pid=key[len(PREFIX):]
            if pid not in self.engine.active_positions: continue
            data=await read(key,dict)
            if data.get('state')=='EXIT_DUE':
                self.durable[pid]=data
                self.engine.active_positions[pid]['exit_due']=True

    async def persist(self, pid, evidence):
        """Validate trigger using current DB thresholds under the same wallet lock as fills."""
        from database import async_session_factory, PaperTradeModel, AppKVModel
        import json
        p=self.engine.active_positions.get(pid)
        if not p: return None
        async with self.engine._lock:
            async with async_session_factory() as db:
                await self.engine._lock_portfolio(db,p.get('user_id'))
                row=await db.get(PaperTradeModel,pid)
                if not row or row.status!='ACTIVE' or row.user_id!=p.get('user_id'): return None
                old=await db.get(AppKVModel,PREFIX+pid)
                if old:
                    data=json.loads(old.value)
                    if data.get('state')=='EXIT_DUE': return data
                    return None
                if evidence['reason']!='SESSION_EXIT_DUE':
                    stamp=parse_time(evidence.get('observed_at')); entered=parse_time(row.created_at)
                    if not stamp or not entered or stamp<entered or evidence.get('symbol')!=row.symbol: return None
                    if trigger_reason(row.to_dict(),evidence['observed_price'])!=evidence['reason']: return None
                data={**evidence,'state':'EXIT_DUE','position_id':pid,'user_id':row.user_id,'symbol':row.symbol}
                db.add(AppKVModel(key=PREFIX+pid,value=json.dumps(data,allow_nan=False)))
                await db.commit()
                return data

    async def run(self):
        from config import settings,get_session_bounds
        from replay_engine import replay_engine
        while True:
            try:
                await self.restore(); break
            except asyncio.CancelledError: raise
            except Exception:
                LOG.exception("Exit intent restore failed; retrying")
                await asyncio.sleep(2)
        self.service.stream.tick_listeners.append(self.on_tick)
        try:
            while True:
                try:
                    try: await asyncio.wait_for(self.wake.wait(),timeout=1)
                    except asyncio.TimeoutError: pass
                    self.wake.clear()
                    if replay_engine.is_replaying or not self.service.is_configured(): continue
                    now=datetime.now(IST); bounds=get_session_bounds(now)
                    for pid,p in tuple(self.engine.active_positions.items()):
                        if pid not in self.pending and pid not in self.durable and exit_due(p,now,bounds):
                            self.pending[pid]={'reason':'SESSION_EXIT_DUE','observed_at':now.isoformat(),'symbol':p['symbol']}
                    for pid,evidence in list(self.pending.items()):
                        data=await self.persist(pid,evidence)
                        self.pending.pop(pid,None)
                        if data:
                            self.durable[pid]=data
                            if pid in self.engine.active_positions: self.engine.active_positions[pid]['exit_due']=True
                    for pid in list(self.durable):
                        if pid not in self.engine.active_positions: self.durable.pop(pid,None)
                    if not bounds or not bounds[0]<=now.time()<bounds[1] or not self.durable: continue
                    legs=[self.engine.active_positions[pid] for pid in self.durable if pid in self.engine.active_positions]
                    from order_integrity import simulate_executable_fill, compact_execution_evidence
                    quotes=await self.service.executable_quotes(legs)
                    for pid,q in quotes.items():
                        data=self.durable.get(pid)
                        pos=self.engine.active_positions.get(pid)
                        if data and pos:
                            exit_side='SELL' if pos.get('side','BUY')=='BUY' else 'BUY'
                            sim=simulate_executable_fill(q,exit_side,pos['quantity'],now=now,
                                max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS,allow_partial=False)
                            if sim['status']!='FILLED':
                                LOG.info('NIFTY_EXIT_DEFERRED pos=%s status=%s reason=%s',pid,sim['status'],sim.get('reject_reason'))
                                continue
                            ev=compact_execution_evidence(
                                symbol=q.get('symbol') or pos['symbol'],
                                underlying=pos['underlying'],
                                expiry=q.get('expiry'),
                                strike=pos.get('strike'),
                                option_type=pos.get('option_type'),
                                side=exit_side,
                                quantity=pos['quantity'],
                                lots=pos.get('lots'),
                                lot_size=pos.get('lot_size'),
                                exchange_quote_timestamp=q.get('exchange_timestamp'),
                                receipt_timestamp=q.get('receipt_timestamp'),
                                quote_transport=q.get('quote_transport'),
                                bid=q.get('bid'),
                                ask=q.get('ask'),
                                ltp=q.get('ltp'),
                                depth=q.get('depth_top'),
                                decision_price=sim['base_side_price'],
                                fill_price=sim['executable_price'],
                                base_side_price=sim['base_side_price'],
                                slippage_per_unit=sim['slippage_per_unit'],
                                trigger_price=data.get('observed_price'),
                                trigger_timestamp=data.get('observed_at'),
                                charges_counted_once=True,
                            )
                            reason=data['reason'] if data['reason']!='SESSION_EXIT_DUE' else 'AUTO_SQUAREOFF_315PM'
                            await self.engine.exit_position(pid,exit_price=sim['executable_price'],reason=reason,user_id=data['user_id'],system=True,exit_evidence=ev)
                except asyncio.CancelledError: raise
                except Exception:
                    self.errors+=1; LOG.exception('Exit monitor failed; durable intents retained')
                    await asyncio.sleep(1)
        finally:
            self.service.stream.tick_listeners.remove(self.on_tick)
