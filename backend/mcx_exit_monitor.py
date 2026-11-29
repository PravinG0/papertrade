"""Commodity tick triggers and exact-contract recovery for existing MCX ledgers.
The first observed executable-side crossing is retained before a fill is attempted.
No inference of expired contracts or token reuse.
"""
import asyncio
from datetime import datetime
import logging
from zoneinfo import ZoneInfo
from adaptive_memory import parse_time
from exit_monitor import executable_side, trigger_reason
IST=ZoneInfo('Asia/Kolkata')
LOG=logging.getLogger(__name__)
_active_monitor=None


def exact_contract(position, contracts, now):
    today=now.astimezone(IST).date().isoformat()
    return next((c for c in contracts if c.symbol==position.get('symbol') and
        str(c.token)==str(position.get('token')) and c.expiry==position.get('expiry') and
        c.expiry>=today and c.exchange=='MCX' and c.option_type==position.get('option_type') and
        c.lot_size==position.get('lot_size')),None)


def fresh_bid(position, quote, service, max_age):
    if not quote or not service._quote_is_current(quote,max_age): return None
    stamp=service._parse_exchange_quote_time(quote); entered=parse_time(position.get('entered_at'))
    if not stamp or not entered or stamp<entered: return None
    return executable_side(quote,'BUY')


def notify_position(uid,ledger,p):
    if _active_monitor is not None:
        _active_monitor.positions[(uid,ledger,p['id'])]=dict(p)


def record_trigger(data,pid,evidence):
    p=next((p for p in data.get('positions',[]) if p['id']==pid),None)
    if not p: return False
    if p.get('exit_intent'): return True
    if evidence['reason']!='MCX_SESSION_SQUAREOFF':
        observed=parse_time(evidence.get('observed_at')); entered=parse_time(p.get('entered_at'))
        if (not observed or not entered or observed<entered or evidence.get('symbol')!=p.get('symbol') or
            trigger_reason(p,evidence['observed_price'])!=evidence['reason']): return False
    p['exit_intent']=dict(evidence)
    return True


class McxExitMonitor:
    def __init__(self,service):
        self.service=service; self.positions={}; self.pending={}; self.wake=asyncio.Event(); self.errors=0

    def refresh(self,work):
        # Merge newly committed entries that appeared while the scanner was running.
        current={(uid,ledger,p['id']):dict(p) for uid,ledger,positions in work for p in positions}
        self.positions=current

    def on_tick(self,key,quote):
        from broker_stream import fresh
        from config import settings
        from mcx_market import configured_mcx_bounds
        from scrip_master import scrip_master
        if key[0]!='MCX' or not fresh(quote,max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS): return
        stamp=datetime.fromtimestamp(quote['_feed_epoch'],IST)
        span=configured_mcx_bounds(stamp)
        if not span or not span[0]<=stamp.time()<span[1]: return
        contracts=scrip_master.mcx_contracts()
        for identity,p in tuple(self.positions.items()):
            if identity in self.pending or p.get('exit_intent') or str(p.get('token'))!=key[1]: continue
            if not exact_contract(p,contracts,stamp): continue
            entered=parse_time(p.get('entered_at'))
            if not entered or stamp<entered: continue
            bid=executable_side(quote,'BUY'); reason=trigger_reason(p,bid) if bid is not None else None
            if reason:
                self.pending[identity]={'reason':reason,'observed_price':bid,'observed_at':stamp.isoformat(),'symbol':p['symbol']}
                self.wake.set()

    async def run(self):
        from mcx_storage import edit
        from mcx_market import ledger_key,_empty_mcx_ledger,settle_mcx_positions,configured_mcx_bounds
        from scrip_master import scrip_master
        from config import settings
        global _active_monitor
        _active_monitor=self
        self.service.stream.tick_listeners.append(self.on_tick)
        try:
            while True:
                await self.wake.wait(); self.wake.clear()
                for identity,evidence in list(self.pending.items()):
                    uid,ledger,pid=identity
                    try:
                        p=None
                        async with edit(ledger_key(uid,ledger),_empty_mcx_ledger) as data:
                            if record_trigger(data,pid,evidence):
                                p=dict(next(p for p in data['positions'] if p['id']==pid))
                        self.pending.pop(identity,None)
                        if not p: continue
                        self.positions[identity]=p
                        now=datetime.now(IST); span=configured_mcx_bounds(now)
                        if not span or not span[0]<=now.time()<span[1]: continue
                        c=exact_contract(p,scrip_master.mcx_contracts(),now)
                        if not c: continue
                        q=self.service.stream.get('MCX',c.token,max_age=settings.BROKER_QUOTE_MAX_AGE_SECONDS)
                        bid=fresh_bid(p,q,self.service,settings.BROKER_QUOTE_MAX_AGE_SECONDS)
                        if bid is not None:
                            await settle_mcx_positions(uid,{str(c.token):bid},ledger=ledger,eligible_ids={pid})
                        # The regular recovery monitor retries all unresolved intents with REST fallback.
                    except asyncio.CancelledError: raise
                    except Exception:
                        self.errors+=1;LOG.exception('MCX tick trigger failed; retaining pending evidence')
                        await asyncio.sleep(1)
                        self.wake.set()
        finally:
            _active_monitor=None
            self.service.stream.tick_listeners.remove(self.on_tick)
