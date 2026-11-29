"""Conservative local Gemini input-token budget (not a provider billing meter).
Reserve text bytes plus framing before generation; reconcile actual prompt token
metadata when supplied. Failed/cancelled requests retain their reservation.
"""
import math
import time
import uuid
from api_quota import QuotaExceeded


def estimated_input(contents, config):
    # Current callers use text prompts only. Refuse multimodal/unknown structures.
    instruction=config.get('system_instruction') if isinstance(config,dict) else getattr(config,'system_instruction',None)
    if not isinstance(contents,str) or instruction is not None and not isinstance(instruction,str):
        raise ValueError('Token reservation requires text-only prompt and system instruction')
    return len(contents.encode('utf-8'))+len((instruction or '').encode('utf-8'))+256


def reserve(data, now, count, limit):
    if type(count) is not int or count<=0: raise ValueError('Invalid token reservation')
    rows=data.setdefault('input_tokens',[])
    rows[:]=[r for r in rows if r['time']>now-60]
    if sum(r['tokens'] for r in rows)+count>limit:
        data['token_denied']=data.get('token_denied',0)+1
        return None
    ident=uuid.uuid4().hex
    rows.append({'id':ident,'time':now,'tokens':count,'estimated':True})
    return ident


def reconcile(data, ident, count):
    if type(count) is not int or count<=0: return
    for row in data.get('input_tokens',[]):
        if row['id']==ident:
            row['tokens']=count; row['estimated']=False; break


def summary(data,limit,now=None):
    now=time.time() if now is None else now
    rows=[r for r in data.get('input_tokens',[]) if r['time']>now-60]
    return {'used_or_reserved':sum(r['tokens'] for r in rows),'measured':sum(r['tokens'] for r in rows if not r['estimated']),
            'limit':limit,'denied':data.get('token_denied',0),'window_seconds':60}
