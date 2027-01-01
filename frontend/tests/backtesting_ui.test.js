import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { validateHistoricalLabInput, HISTORICAL_TEMPLATE } from '../src/backtesting/historicalInput.js';

const read = name => readFileSync(new URL(name, import.meta.url), 'utf8');

test('research route branches before mounting live authentication or application', () => {
  const code = read('../src/main.jsx');
  assert.match(code, /const isBacktestingLab = \/\^\\\/backtesting-lab\\\/\?\$\//);
  assert.doesNotMatch(code, /^import (?:App|\{ AuthProvider \})/m);
  assert.match(code, /isBacktestingLab \? <BacktestingLab \/> : <LiveTerminal \/>/);
  const header = read('../src/components/Header.jsx');
  assert.match(header, /href="\/backtesting-lab"/);
  const index = read('../index.html');
  assert.match(index, /if \(!\/\^\\\/backtesting-lab/);
  assert.match(index, /googleClient\.src = 'https:\/\/accounts\.google\.com\/gsi\/client'/);
});

test('production research UI has no fixture or demo controls and rejects synthetic data', () => {
  const ui = read('../src/components/BacktestingLab.jsx');
  assert.doesNotMatch(ui, /createFixtureDataset|Load synthetic demo/);
  assert.match(ui, /Download empty template/);
  assert.match(ui, /disabled=\{!readyToRun \|\| busy\}/);
  const worker = read('../src/backtesting/labWorker.js');
  assert.match(worker, /validateHistoricalLabInput\(data\.dataset\)/);
  for (const file of [ui, worker]) {
    assert.doesNotMatch(file, /from ['"][^'"]*(?:api|AuthContext|App\.jsx)['"]/);
    assert.doesNotMatch(file, /\b(?:fetch|axios|XMLHttpRequest|WebSocket)\s*\(/);
  }
  assert.throws(() => validateHistoricalLabInput({ provenance: 'synthetic_fixture' }), /Only real/);
  assert.deepEqual(HISTORICAL_TEMPLATE.spot, []);
  assert.deepEqual(HISTORICAL_TEMPLATE.contracts, []);
  assert.deepEqual(HISTORICAL_TEMPLATE.decisions, []);
  assert.throws(() => validateHistoricalLabInput(HISTORICAL_TEMPLATE));
});

test('actual initial React lab render is empty, gated, and contains the three month stages', async () => {
  const { createServer } = await import('vite');
  const React = (await import('react')).default;
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({
    root: new URL('../', import.meta.url).pathname,
    server: { middlewareMode: true, hmr: false, watch: { ignored: ['**/*'] } },
    appType: 'custom',
    logLevel: 'silent',
  });
  try {
    const { default: Lab } = await server.ssrLoadModule('/src/components/BacktestingLab.jsx');
    const html = renderToStaticMarkup(React.createElement(Lab));
    assert.match(html, /Awaiting verified historical input/);
    assert.match(html, /October · Baseline &amp; discovery/);
    assert.match(html, /November · Candidate comparison/);
    assert.match(html, /December · Final holdout/);
    assert.match(html, /<button[^>]*disabled=""[^>]*>[^<]*(?:<svg[\s\S]*?<\/svg>)? Run replay<\/button>/);
    assert.doesNotMatch(html, /Load synthetic demo|Export versioned results|Trade &amp; decision audit|Net P&amp;L/);
    assert.match(html, /Back to live terminal/);
  } finally {
    await server.close();
  }
});
