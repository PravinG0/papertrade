"""Durable, account-scoped manual order idempotency and forward wallet journal.
Uses existing app_kv; no schema changes or historic balance adjustments.
"""
import hashlib
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

_IST = ZoneInfo('Asia/Kolkata')


def compact_depth(depth, max_levels=5):
    """Return a validated compact top-N order book, or None if unavailable/crossed."""
    if not isinstance(depth, dict):
        return None
    def _levels(raw, descending):
        out = []
        for lvl in (raw or []):
            if not isinstance(lvl, dict):
                continue
            try:
                price = float(lvl['price'])
                qty = int(lvl['quantity'])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(price) or price <= 0 or qty <= 0:
                continue
            out.append({'price': round(price, 2), 'quantity': qty})
        out.sort(key=lambda x: -x['price'] if descending else x['price'])
        return out[:max_levels]
    buys = _levels(depth.get('buy'), True)
    sells = _levels(depth.get('sell'), False)
    if not buys and not sells:
        return None
    if buys and sells and buys[0]['price'] > sells[0]['price']:
        return None
    return {'buy': buys, 'sell': sells}


def _round_tick(price, tick_size=0.05):
    if not math.isfinite(price) or price <= 0:
        return price
    steps = round(price / tick_size)
    return round(max(tick_size, steps * tick_size), 2)


def simulate_executable_fill(
    quote,
    side,
    quantity,
    *,
    now=None,
    max_age=30.0,
    slippage_bps=0.0,
    max_slippage_ticks=2,
    tick_size=0.05,
    allow_partial=False,
):
    """Conservative paper fill simulation at fresh ask (BUY) or bid (SELL).

    - Rejects stale, missing, non-finite, zero, or crossed quotes (no LTP fallback).
    - Walks supplied depth book when present; never invents unavailable depth.
    - When displayed depth < quantity, returns PARTIAL (if allow_partial) or DEFERRED.
    - Applies conservative adverse slippage rounded to tick size.
    """
    from adaptive_memory import parse_time
    side = str(side or '').upper()
    if side not in ('BUY', 'SELL'):
        return {'status': 'REJECTED', 'reject_reason': 'invalid_side', 'filled_qty': 0, 'remaining_qty': int(quantity or 0)}
    try:
        qty = int(quantity)
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0:
        return {'status': 'REJECTED', 'reject_reason': 'invalid_quantity', 'filled_qty': 0, 'remaining_qty': 0}
    if not isinstance(quote, dict):
        return {'status': 'REJECTED', 'reject_reason': 'missing_quote', 'filled_qty': 0, 'remaining_qty': qty}

    ref_now = now or datetime.now(_IST)
    exch_dt = parse_time(quote.get('exchange_timestamp') or quote.get('exchFeedTime'))
    if exch_dt is None:
        return {'status': 'REJECTED', 'reject_reason': 'missing_exchange_timestamp', 'filled_qty': 0, 'remaining_qty': qty}
    age = (ref_now - exch_dt).total_seconds()
    if not math.isfinite(age) or age < -2.0 or age > max_age:
        return {'status': 'REJECTED', 'reject_reason': 'stale_exchange_quote', 'quote_age_seconds': round(age, 3), 'filled_qty': 0, 'remaining_qty': qty}

    # Receipt timestamp check when supplied: never claim a fresh receipt if stale.
    receipt_dt = parse_time(quote.get('receipt_timestamp')) if quote.get('receipt_timestamp') else None
    if receipt_dt is not None:
        rx_age = (ref_now - receipt_dt).total_seconds()
        if not math.isfinite(rx_age) or rx_age < -2.0 or rx_age > max_age:
            return {'status': 'REJECTED', 'reject_reason': 'stale_receipt_quote', 'receipt_age_seconds': round(rx_age, 3), 'filled_qty': 0, 'remaining_qty': qty}

    try:
        bid = float(quote.get('bid') or 0)
        ask = float(quote.get('ask') or 0)
    except (TypeError, ValueError, OverflowError):
        return {'status': 'REJECTED', 'reject_reason': 'invalid_bid_ask', 'filled_qty': 0, 'remaining_qty': qty}
    if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
        return {'status': 'REJECTED', 'reject_reason': 'missing_or_crossed_bid_ask', 'filled_qty': 0, 'remaining_qty': qty}

    base_side = ask if side == 'BUY' else bid
    book = compact_depth(quote.get('depth_top') or quote.get('depth'))
    book_side = (book.get('sell') if side == 'BUY' else book.get('buy')) if book else []
    depth_supplied = bool(book_side)

    if depth_supplied:
        remaining = qty
        cost = 0.0
        levels_used = 0
        for lvl in book_side:
            if remaining <= 0:
                break
            take = min(remaining, lvl['quantity'])
            cost += take * lvl['price']
            remaining -= take
            levels_used += 1
        available_qty = qty - remaining
        if remaining > 0:
            if not allow_partial or available_qty <= 0:
                return {
                    'status': 'DEFERRED',
                    'reject_reason': 'insufficient_displayed_depth',
                    'base_side_price': round(base_side, 2),
                    'available_qty': available_qty,
                    'filled_qty': 0,
                    'remaining_qty': qty,
                    'depth_supplied': True,
                    'levels_used': levels_used,
                }
            vwap = cost / available_qty
            filled_qty = available_qty
            status = 'PARTIAL'
            partial_fill = True
        else:
            vwap = cost / qty
            filled_qty = qty
            status = 'FILLED'
            partial_fill = False
    else:
        vwap = base_side
        filled_qty = qty
        remaining = 0
        levels_used = 0
        status = 'FILLED'
        partial_fill = False

    # Conservative adverse slippage beyond base/VWAP price (never favorable).
    bps_slip = base_side * max(0.0, float(slippage_bps)) / 10000.0
    max_slip = max(0, int(max_slippage_ticks)) * tick_size
    extra_slip = min(bps_slip, max_slip) if max_slip > 0 else bps_slip
    raw_exec = vwap + extra_slip if side == 'BUY' else max(tick_size, vwap - extra_slip)
    # Round conservatively: ceiling for BUY, floor for SELL relative to tick size.
    if side == 'BUY':
        exec_price = round(math.ceil((raw_exec - 1e-9) / tick_size) * tick_size, 2)
    else:
        exec_price = round(max(tick_size, math.floor((raw_exec + 1e-9) / tick_size) * tick_size), 2)
    slip_per_unit = round((exec_price - base_side) if side == 'BUY' else (base_side - exec_price), 4)
    return {
        'status': status,
        'partial_fill': partial_fill,
        'base_side_price': round(base_side, 2),
        'executable_price': exec_price,
        'slippage_per_unit': slip_per_unit,
        'slippage_total': round(slip_per_unit * filled_qty, 2),
        'filled_qty': filled_qty,
        'remaining_qty': remaining,
        'depth_supplied': depth_supplied,
        'levels_used': levels_used,
    }


def compact_execution_evidence(
    *,
    symbol,
    underlying,
    expiry=None,
    strike=None,
    option_type=None,
    side=None,
    quantity=None,
    lots=None,
    lot_size=None,
    exchange_quote_timestamp=None,
    receipt_timestamp=None,
    quote_transport=None,
    bid=None,
    ask=None,
    ltp=None,
    depth=None,
    decision_price=None,
    fill_price=None,
    base_side_price=None,
    slippage_per_unit=None,
    trigger_price=None,
    trigger_timestamp=None,
    charges_counted_once=True,
):
    """Compact durable evidence payload; missing fields remain None (never invented)."""
    book = compact_depth(depth)
    spread_pct = None
    if bid is not None and ask is not None:
        try:
            b, a = float(bid), float(ask)
            if math.isfinite(b) and math.isfinite(a) and 0 < b <= a:
                spread_pct = round(100.0 * (a - b) / ((a + b) / 2.0), 3)
        except (TypeError, ValueError, OverflowError):
            pass
    return {
        'symbol': symbol,
        'underlying': underlying,
        'expiry': expiry,
        'strike': strike,
        'option_type': option_type,
        'side': side,
        'quantity': quantity,
        'lots': lots,
        'lot_size': lot_size,
        'exchange_quote_timestamp': exchange_quote_timestamp,
        'receipt_timestamp': receipt_timestamp,
        'quote_transport': quote_transport,
        'bid': round(float(bid), 2) if bid is not None and math.isfinite(float(bid)) else None,
        'ask': round(float(ask), 2) if ask is not None and math.isfinite(float(ask)) else None,
        'ltp': round(float(ltp), 2) if ltp is not None and math.isfinite(float(ltp)) else None,
        'spread_pct': spread_pct,
        'depth_supplied': book is not None,
        'depth_top': book,
        'decision_price': round(float(decision_price), 2) if decision_price is not None and math.isfinite(float(decision_price)) else None,
        'fill_price': round(float(fill_price), 2) if fill_price is not None and math.isfinite(float(fill_price)) else None,
        'base_side_price': round(float(base_side_price), 2) if base_side_price is not None and math.isfinite(float(base_side_price)) else None,
        'slippage_per_unit': round(float(slippage_per_unit), 4) if slippage_per_unit is not None and math.isfinite(float(slippage_per_unit)) else None,
        'trigger_price': round(float(trigger_price), 2) if trigger_price is not None and math.isfinite(float(trigger_price)) else None,
        'trigger_timestamp': trigger_timestamp,
        'charges_counted_once': bool(charges_counted_once),
    }


def request_identity(user_id, request_id, payload):
    key='order-idem:'+hashlib.sha256(f'{user_id}:{request_id}'.encode()).hexdigest()[:48]
    fingerprint=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    return key,fingerprint


async def prior_response(db, key, fingerprint):
    from database import AppKVModel
    if not key: return None
    row=await db.get(AppKVModel,key)
    if row is None: return None
    data=json.loads(row.value)
    if data['fingerprint']!=fingerprint:
        return {'status':'REJECTED','reject_reason':'Request ID already used with different order parameters.'}
    return data['response']


def remember_response(db,key,fingerprint,response):
    if not key: return
    from database import AppKVModel
    db.add(AppKVModel(key=key,value=json.dumps({'fingerprint':fingerprint,'response':response},allow_nan=False)))


def wallet_event(db, position_id, event, user_id, before, after, stamp, **evidence):
    from database import AppKVModel
    data={'version':1,'position_id':position_id,'event':event,'user_id':user_id,
          'cash_before':round(before,2),'cash_after':round(after,2),'cash_delta':round(after-before,2),
          'timestamp':stamp,**evidence}
    db.add(AppKVModel(key=f'wallet-event:{position_id}:{event}',value=json.dumps(data,allow_nan=False)))


async def finish_pending(db, order, response):
    """Retain terminal outcomes and update idempotent retries atomically."""
    from database import AppKVModel
    key=order.get('_idempotency_key')
    if key:
        row=await db.get(AppKVModel,key)
        if row:
            record=json.loads(row.value)
            record['response']=response
            row.value=json.dumps(record,allow_nan=False)
    archive_key='order-final:'+order['order_id']
    if not await db.get(AppKVModel,archive_key):
        db.add(AppKVModel(key=archive_key,value=json.dumps(response,allow_nan=False)))
