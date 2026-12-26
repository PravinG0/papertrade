import { test } from 'node:test';
import assert from 'node:assert/strict';
import { canConfirmSmallCapital } from '../src/utils/smallCapitalEntry.js';

const now = Date.parse('2026-12-28T10:02:00+05:30');
const debate = {
  id: 'deb-test', symbol: 'NIFTY', timestamp: '2026-12-28 10:01:00 IST',
  quantitative_validation: { small_capital: { eligible: true, contract: { symbol: 'test' } } },
  market_snapshot: { session_active: true, spot_fresh: true, data_status: 'live' },
};
const ctx = { debate, latestDebateId: debate.id, authenticated: true, marketOpen: true, currentSymbol: 'NIFTY', now };

test('only current eligible live paper proposal can show confirm button', () => {
  assert.equal(canConfirmSmallCapital(ctx), true);
  for (const overrides of [
    { archived: true }, { authenticated: false }, { marketOpen: false },
    { currentSymbol: 'MCX' }, { alreadyEntered: true }, { latestDebateId: 'other' },
    { now: now + 200000 }, { now: now - 120000 },
    { debate: { ...debate, market_snapshot: { ...debate.market_snapshot, spot_fresh: false } } },
    { debate: { ...debate, market_snapshot: { ...debate.market_snapshot, data_quality: { mode: 'RECORDED_TEST' } } } },
    { debate: { ...debate, quantitative_validation: { small_capital: { eligible: false } } } },
  ]) assert.equal(canConfirmSmallCapital({ ...ctx, ...overrides }), false);
});
