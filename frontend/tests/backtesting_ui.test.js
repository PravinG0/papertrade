import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { validateHistoricalLabInput, summarizeHistoricalCoverage, HISTORICAL_TEMPLATE } from '../src/backtesting/historicalInput.js';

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
    assert.match(html, /February · Baseline &amp; discovery/);
    assert.match(html, /March · Candidate comparison/);
    assert.match(html, /April · Final holdout/);
    assert.match(html, /<button[^>]*disabled=""[^>]*>[^<]*(?:<svg[\s\S]*?<\/svg>)? Run replay<\/button>/);
    assert.doesNotMatch(html, /Load synthetic demo|Export versioned results|Trade &amp; decision audit|Net P&amp;L/);
    assert.match(html, /Back to live terminal/);
  } finally {
    await server.close();
  }
});

test('Feb-Apr data-only import reports expected coverage and blocks replay without decisions', async () => {
  const bar = timestamp => ({timestamp, open: 100, high: 101, low: 99, close: 100});
  const input = {schema_version: 1, provenance:'historical_exact_options', source:'Automated test only',
    spot: ['2026-02-02','2026-03-02','2026-04-01'].map(d=>bar(d+'T09:20:00+05:30')),
    contracts:[{symbol:'NIFTY30APR2625000CE',expiry:'2026-04-30',strike:25000,option_type:'CE',lot_size:65,
      bars: [bar('2026-04-01T09:20:00+05:30')]}], decisions:[]};
  const dataset = validateHistoricalLabInput(input, {requireDecisions:false});
  const preview = summarizeHistoricalCoverage(dataset);
  assert.deepEqual(Object.values(preview).map(p=>p.coverage.expected_sessions), [21,19,20]);
  assert.deepEqual(Object.values(preview).map(p=>p.coverage.observed_sessions), [1,1,1]);
  assert.equal(preview.holdout.quote_evidence.observed_quote_size_count,0);
  assert.equal(preview.holdout.recorded_decisions,0);
  assert.throws(()=>validateHistoricalLabInput(input),/No recorded point-in-time decisions/);
  const {createServer} = await import('vite');
  const React = (await import('react')).default;
  const {renderToStaticMarkup} = await import('react-dom/server');
  const server = await createServer({root:new URL('../',import.meta.url).pathname,server:{middlewareMode:true,hmr:false,watch:{ignored:['**/*']}},appType:'custom',logLevel:'silent'});
  try {
    const {StageCard} = await server.ssrLoadModule('/src/components/BacktestingLab.jsx');
    const html = renderToStaticMarkup(React.createElement(StageCard,{info:{id:'holdout',number:'03',label:'April',description:'Holdout'},preview:preview.holdout}));
    assert.match(html,/Data coverage preview only/);
    assert.match(html,/0 recorded AI decisions/);
    assert.match(html,/No replay results/);
    assert.doesNotMatch(html,/Stage evaluated|Frozen variant|Net P&amp;L/);
  } finally { await server.close(); }
});
