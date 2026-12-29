"""MCX retry must use the existing exact future cache and fresh WebSocket quotes."""
from datetime import datetime
from unittest.mock import AsyncMock
import json
import pytest
from test_mcx_ws_recovery import service,frames,NOW,FUT
from mcx_market import CommodityContract,historical_mcx_bounds
from config import settings


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['fresh','missing_candle','wrong_mapping','stale_future'])
async def test_candidate_retry_reads_current_exact_cache_without_rest(service,monkeypatch,case):
    from analysis_readiness import require_analysis_frames
    import mcx_ai,angel_service,scrip_master
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None): return NOW if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(mcx_ai,'datetime',Frozen)
    monkeypatch.setattr(angel_service,'angel_service',service)
    monkeypatch.setattr(settings,'MCX_AUTO_EXECUTION_ENABLED',True)
    monkeypatch.setattr(mcx_ai,'automatic_execution_verified',lambda:True)
    opt=CommodityContract('CRUDEOIL','2026-12-16',100,'PE','MCX','123','CRUDEOIL16DEC26100PE',100,.1)
    monkeypatch.setattr(settings,'MCX_OPTION_FUTURE_MAP',json.dumps({opt.expiry:FUT.symbol if case!='wrong_mapping' else 'OTHER'}))
    monkeypatch.setattr(scrip_master.scrip_master,'mcx_contracts',lambda:[FUT,opt])
    raw=frames()
    _,features,quality=require_analysis_frames(raw,NOW,historical_mcx_bounds,paper_ws=True)
    # Old debate snapshot retains prior completed timestamp; retry must use
    # current genuine cache, not change the stored original evidence.
    features['1m']['last_start']-=60
    snapshot={'data_quality':quality,'data_status':'cached','timeframes':features,'spot_price':100.,
              'spot_fresh':True,'session_active':True,'candle_provenance':'broker_history','option_mapping_verified':True,
              'options':[{'symbol':opt.symbol,'token':opt.token}],
              'small_capital_affordability':{'required_for_primary':True}}
    result={'id':'exact-retry','timestamp':NOW.isoformat(),'future':FUT.symbol,'expiry':opt.expiry,
            'spot_price':100.,'market_snapshot':snapshot,'quantitative_validation':{'eligible':True,'reasons':[]},
            'judge':{'verdict':'BUY PE','confidence':6,'recommended_strike':opt.strike,'stop_loss':8.0,'target':16.0}}
    for f,key in service._market_keys('CRUDEOIL',FUT).items():
        rows=raw[f]
        if case=='missing_candle' and f=='1m': rows=rows[:-1]
        service._completed_candles[key]=(NOW.timestamp(),rows)
    from datetime import timedelta
    def quote(price,stamp=NOW):
        return {'ltp':price,'depth':{'buy':[{'price':price-.1}],'sell':[{'price':price}]},'exchFeedTime':stamp.isoformat()}
    q=AsyncMock(return_value={FUT.token:quote(100.,NOW-timedelta(seconds=60) if case=='stale_future' else NOW),opt.token:quote(10.1)})
    monkeypatch.setattr(service,'get_token_quotes',q)
    monkeypatch.setattr(service,'_quote_is_current',lambda *_:True)
    post=AsyncMock(side_effect=AssertionError('Retry must not use REST'))
    monkeypatch.setattr(service,'_broker_post',post)
    if case=='fresh':
        c,entry,stop,target,v=await mcx_ai.execution_candidate(result,1,websocket_only=True)
        assert c==opt and entry==10.1 and stop==8 and target==16 and v['eligible']
        assert snapshot['timeframes']['1m']['last_start']!=result['execution_market_snapshot']['timeframes']['1m']['last_start']
        assert result['execution_market_snapshot']['data_quality']['status']=='FULL'
        assert q.await_args.kwargs=={'websocket_only':True}
        assert q.await_args.args[0]==[('MCX',opt.token),('MCX',FUT.token)]
    else:
        with pytest.raises(ValueError):
            await mcx_ai.execution_candidate(result,1,websocket_only=True)
        if case=='wrong_mapping': q.assert_not_awaited()
    post.assert_not_awaited()
    service.authenticate.assert_not_awaited()
