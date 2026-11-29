"""Read-only browser streaming of broker-cache quotes; never performs REST requests."""
from datetime import datetime
from zoneinfo import ZoneInfo
import math
IST=ZoneInfo('Asia/Kolkata')
MAX_CONTRACTS=125


def selection(items, master, today):
    if not isinstance(items,list) or len(items)>MAX_CONTRACTS:
        raise ValueError('Too many market subscriptions')
    mcx={c.symbol:c for c in master.mcx_contracts()}
    result={}
    for row in items:
        if not isinstance(row,dict): continue
        symbol=row.get('symbol'); token=row.get('token'); ex=row.get('exchange')
        if not isinstance(symbol,str) or len(symbol)>64 or not isinstance(token,str) or not token.isdigit(): continue
        c=mcx.get(symbol) if ex=='MCX' else master.by_symbol(symbol) if ex=='NFO' else None
        if c and c.name in ('NIFTY','CRUDEOIL') and c.expiry>=today and c.exchange==ex and str(c.token)==token:
            result[(ex,token)]=symbol
    return result


def snapshot(stream, wanted, now, nse_bounds, mcx_bounds, max_age):
    if not stream.connected: return []
    rows=[]
    for (exchange,token),symbol in wanted.items():
        span=mcx_bounds(now) if exchange=='MCX' else nse_bounds(now)
        if not span or not span[0]<=now.time()<span[1]: continue
        q=stream.get(exchange,token,max_age=max_age)
        if not q: continue
        try:
            epoch=float(q['_feed_epoch']); age=now.timestamp()-epoch; ltp=float(q['ltp'])
            if not all(math.isfinite(v) for v in (epoch,age,ltp)) or not -2<=age<=max_age or ltp<=0: continue
            book=q.get('depth') or {}; bid=(book.get('buy') or [{}])[0].get('price'); ask=(book.get('sell') or [{}])[0].get('price')
            if not (bid and ask and math.isfinite(bid) and math.isfinite(ask) and 0<bid<=ask): bid=ask=None
            rows.append({'exchange':exchange,'token':token,'symbol':symbol,'ltp':ltp,'bid':bid,'ask':ask,
                         'oi':q.get('opnInterest'),'volume':q.get('tradeVolume'),'net_change':q.get('netChange'),
                         'percent_change':q.get('percentChange'),'exchange_timestamp':q['exchFeedTime'],
                         'age_seconds':max(0,age),'transport':'websocket'})
        except (ValueError,TypeError,KeyError,IndexError,OverflowError): continue
    return rows
