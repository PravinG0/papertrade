// Optional built-app browser smoke test (requires Playwright and Chromium).
// Runs against the local preview server only. External requests are intercepted.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

(async () => {
  const origin = process.env.LAB_TEST_ORIGIN || 'http://127.0.0.1:4189';
  assert.match(origin, /^http:\/\/(localhost|127\.0\.0\.1):\d+$/);
  const browser = await chromium.launch({
    headless: true,
    ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}),
    args: ['--no-sandbox'],
  });
  try {
    const context = await browser.newContext({ acceptDownloads: true, viewport: { width: 390, height: 844 }, serviceWorkers: 'block' });
    const attempts = [];
    await context.route('**/*', async route => {
      const url = new URL(route.request().url());
      attempts.push(url.href);
      if (url.origin !== origin || url.pathname.startsWith('/api/')) return route.abort();
      return route.continue();
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    await page.goto(origin + '/backtesting-lab');
    await page.getByRole('heading', { name: 'Backtesting Lab', exact: true }).waitFor();
    assert.equal(await page.getByRole('button', { name: 'Run replay', exact: true }).isDisabled(), true);
    assert.equal(await page.getByText('Awaiting verified historical input', { exact: true }).count(), 1);
    assert.equal(await page.getByText('February · Baseline & discovery', { exact: true }).count(), 1);
    assert.equal(await page.getByText('March · Candidate comparison', { exact: true }).count(), 1);
    assert.equal(await page.getByText('April · Final holdout', { exact: true }).count(), 1);
    assert.equal(await page.getByRole('button', { name: /demo|fixture/i }).count(), 0);
    await page.getByLabel('Import backtesting dataset JSON').setInputFiles({
      name: 'invalid-fixture.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ schema_version: 1, provenance: 'synthetic_fixture' })),
    });
    await page.getByRole('alert').getByText(/Only real/).waitFor();
    assert.equal(await page.getByRole('button', { name: 'Run replay', exact: true }).isDisabled(), true);
    // Test-only candle shape with no recorded decisions or bid/ask/depth.
    const bar = timestamp => ({timestamp,open:100,high:101,low:99,close:100});
    const dataOnly = {schema_version:1,provenance:'historical_exact_options',source:'Automated test only',
      spot:['2026-02-02','2026-03-02','2026-04-01'].map(d=>bar(d+'T09:20:00+05:30')),
      contracts:[{symbol:'NIFTY30APR2625000CE',expiry:'2026-04-30',strike:25000,option_type:'CE',lot_size:65,
        bars:[bar('2026-04-01T09:20:00+05:30')]}],decisions:[]};
    await page.getByLabel('Import backtesting dataset JSON').setInputFiles({name:'test-only.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify(dataOnly))});
    await page.getByText(/Market data imported for coverage preview only/).waitFor();
    assert.equal(await page.getByRole('button', {name:'Run replay',exact:true}).isDisabled(),true);
    assert.equal(await page.getByText(/0 recorded AI decisions. No replay results/).count(),3);
    assert.equal(await page.getByText(/Net P&L/).count(),0);
    const downloadPromise = page.waitForEvent('download');
    await page.getByRole('button', { name: 'Download empty template', exact: true }).click();
    const download = await downloadPromise;
    assert.equal(download.suggestedFilename(), 'backtesting-empty-schema-v1.json');
    const data = JSON.parse(require('node:fs').readFileSync(await download.path(), 'utf8'));
    assert.deepEqual(data.spot, []);
    assert.deepEqual(data.contracts, []);
    assert.deepEqual(data.decisions, []);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, 'mobile width should not overflow');
    assert.deepEqual(errors, []);
    assert.ok(!attempts.some(url => new URL(url).pathname.startsWith('/api/') || url.includes('accounts.google.com/gsi/client') || /\/assets\/(?:App|AuthContext)-/.test(url)), 'lab must not request live API, auth client, or terminal modules');
    console.log('PASS: mobile lab route, empty state, disabled run, synthetic rejection, empty template, no live API/auth/terminal requests, no overflow or JS errors.');
    // A separate local context can verify the live route still exposes navigation;
    // all API/auth traffic is intercepted, so no broker or Gemini calls can occur.
    const live = await context.newPage();
    const before = attempts.length;
    await live.goto(origin + '/');
    await live.getByRole('link', { name: 'Backtesting Lab' }).waitFor();
    assert.equal(await live.getByRole('link', { name: 'Backtesting Lab' }).getAttribute('href'), '/backtesting-lab');
    assert.ok(attempts.slice(before).some(url => url.includes('accounts.google.com/gsi/client')), 'live Google sign-in script remains loaded');
    console.log('PASS: live route still exposes Backtesting Lab navigation and loads existing Google sign-in client (network intercepted).');
  } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
