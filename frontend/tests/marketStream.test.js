import test from 'node:test';
import assert from 'node:assert/strict';
import {overlayQuote,quoteIsFresh,stampQuote,hasStreamQuote} from '../src/utils/marketStream.js';
const base={exchange:'NFO',token:'1',symbol:'NIFTY',age_seconds:1,exchange_timestamp:'2026-11-27T10:00:00+05:30',bid:100,ask:101};
const key='NFO:1:NIFTY';
test('stale fallback loses executable sides',()=>{
 const old=stampQuote(base,Date.now()-20000);const q=overlayQuote(old,new Map());
 assert.equal(q.stale,true);assert.equal(q.ask,null);assert.equal(q.bid,null);
});
test('missing timestamp age is never fresh',()=>assert.equal(quoteIsFresh(stampQuote({...base,age_seconds:null})),false));
test('newer exact contract stream overlays snapshot',()=>{
 const q=stampQuote({...base,bid:110,ask:111,exchange_timestamp:'2026-11-27T10:00:01+05:30'});
 assert.equal(overlayQuote(stampQuote(base),new Map([[key,q]])).bid,110);
});
test('older stream cannot replace newer REST snapshot',()=>{
 const q=stampQuote({...base,exchange_timestamp:'2026-11-27T09:59:59+05:30'});
 assert.equal(hasStreamQuote(stampQuote(base),new Map([[key,q]])),false);
});
test('contract identity includes symbol, exchange and token',()=>assert.equal(hasStreamQuote(stampQuote(base),new Map([['MCX:1:NIFTY',stampQuote(base)]])),false));
