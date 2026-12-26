import test from 'node:test';
import assert from 'node:assert/strict';
import { shouldPollMarket, shouldPollReplay, schedulerPollInterval, shouldRefreshOptionChain, mcxPollInterval } from '../src/utils/pollingPolicy.js';

test('REST market fallback never polls when closed or hidden', () => {
  assert.equal(shouldPollMarket(true, false, 0, 30000), false);
  assert.equal(shouldPollMarket(false, true, 0, 30000), false);
});
test('fresh websocket suppresses fallback; stale or missing ticks enable it', () => {
  assert.equal(shouldPollMarket(true, true, 20000, 30000), false);
  assert.equal(shouldPollMarket(true, true, 1000, 30000), true);
  assert.equal(shouldPollMarket(true, true, 0, 30000), true);
});
test('replay polls only when active and visible', () => {
  assert.equal(shouldPollReplay(true, false), false);
  assert.equal(shouldPollReplay(false, true), false);
  assert.equal(shouldPollReplay(true, true), true);
});
test('scheduler is paused when hidden and slows down off-hours or while inactive', () => {
  assert.equal(schedulerPollInterval(false, true, true, true), 0);
  assert.equal(schedulerPollInterval(true, false, true, true), 60000);
  assert.equal(schedulerPollInterval(true, true, false, true), 60000);
  assert.equal(schedulerPollInterval(true, true, true, true), 15000);
  assert.equal(schedulerPollInterval(true, true, false, false), 15000);
});

test('option chain does not repeat off-hours or hidden, even with a missing stream', () => {
  assert.equal(shouldRefreshOptionChain(true, false, false, false, true, 300000), false);
  assert.equal(shouldRefreshOptionChain(false, true, true, false, true, 300000), false);
});
test('option chain uses slow REST fallback and conservative metadata refresh', () => {
  assert.equal(shouldRefreshOptionChain(true, true, false, false, false, 14999), false);
  assert.equal(shouldRefreshOptionChain(true, true, false, false, false, 15000), true);
  assert.equal(shouldRefreshOptionChain(true, true, false, true, false, 300000), false);
  assert.equal(shouldRefreshOptionChain(true, true, false, true, true, 119999), false);
  assert.equal(shouldRefreshOptionChain(true, true, false, true, true, 120000), true);
  assert.equal(shouldRefreshOptionChain(true, false, true, false, false, 15000), true);
});

test('MCX polling pauses hidden views and limits off-hours refresh', () => {
  assert.equal(mcxPollInterval(false, true, false, 'market'), 0);
  assert.equal(mcxPollInterval(true, false, false, 'wallet'), 0);
  assert.equal(mcxPollInterval(true, false, false, 'candles'), 0);
  assert.equal(mcxPollInterval(true, false, false, 'market'), 60000);
  assert.equal(mcxPollInterval(true, false, false, 'debate'), 60000);
  assert.equal(mcxPollInterval(true, true, true, 'market'), 60000);
  assert.equal(mcxPollInterval(true, true, false, 'market'), 15000);
});
