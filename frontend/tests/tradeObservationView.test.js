import test from 'node:test';
import assert from 'node:assert/strict';
import {observationValue, observationGroups} from '../src/utils/tradeObservationView.js';

test('Unknown is distinct from a real zero and honest missing trigger',()=>{
  assert.equal(observationValue(null),'Unknown');
  assert.equal(observationValue(0),'0');
  assert.equal(observationValue(-78),'-78');
  const fields=observationGroups({entry:{price:16.5},exit:{saved_trigger_price:null},accounting:{net_pnl:0}})
    .flatMap(g=>g.fields);
  assert.equal(fields.find(([k])=>k==='Saved trigger price ₹')[1],'Unknown');
  assert.equal(fields.find(([k])=>k==='Net P&L ₹')[1],'0');
});
test('Entry/fill quote and earlier chain quote are separate',()=>{
  const fields=observationGroups({entry:{price:13.1},option_at_entry:{observed_chain_ask:12.8,observed_chain_quote_source:'debate_snapshot',execution_validated_spread_pct:.5}})
    .flatMap(g=>g.fields);
  assert.equal(fields.find(([k])=>k==='Entry price ₹')[1],'13.1');
  assert.equal(fields.find(([k])=>k==='Chain ask ₹')[1],'12.8');
  assert.equal(fields.find(([k])=>k==='Chain quote source')[1],'debate_snapshot');
});
