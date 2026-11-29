"""Durable, account-scoped manual order idempotency and forward wallet journal.
Uses existing app_kv; no schema changes or historic balance adjustments.
"""
import hashlib
import json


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
