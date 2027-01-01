import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { validateHistoricalLabInput, summarizeHistoricalCoverage, HISTORICAL_TEMPLATE, CANDLE_ESTIMATE_TEMPLATE, assertDatasetFileSize } from '../src/backtesting/historicalInput.js';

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

test('explicit candle-estimate input previews minute evidence and displays separate estimated research labels', async () => {
  const stamp='2026-02-02T09:20:00+05:30';
  const input = {...CANDLE_ESTIMATE_TEMPLATE,source:'Automated test only',
    spot:[{timestamp:stamp,open:100,high:101,low:99,close:100}],
    contracts:[{symbol:'NIFTY30APR2625000CE',expiry:'2026-04-30',strike:25000,option_type:'CE',lot_size:65,
      bars:[{timestamp:stamp,open:10,high:11,low:9,close:10}],
      minute_bars:[[stamp,10,11,9,10,65],['2026-02-02T09:22:00+05:30',10,11,9,10,0]]}],
  };
  const data = validateHistoricalLabInput(input,{requireDecisions:false});
  assert.equal(data.evaluation_mode,'CANDLE_ESTIMATE');
  const preview = summarizeHistoricalCoverage(data);
  assert.equal(preview.discovery.quote_evidence.evaluation_mode,'CANDLE_ESTIMATED');
  assert.equal(preview.discovery.quote_evidence.minute_observations,2);
  assert.equal(preview.discovery.quote_evidence.usable_volume_minute_count,1);
  assert.equal(preview.discovery.quote_evidence.minute_internal_gap_count,1);
  assert.equal(preview.discovery.quote_evidence.missing_or_zero_volume_minute_count,1);
  assert.equal(preview.discovery.recorded_decisions,0);
  assert.throws(()=>validateHistoricalLabInput(input),/No recorded point-in-time decisions/);
  assert.throws(()=>validateHistoricalLabInput({...input,minute_volume_unit:'lots'},{requireDecisions:false}),/contracts_quantity/);
  const strict=validateHistoricalLabInput({...input,evaluation_mode:undefined},{requireDecisions:false});
  assert.equal(summarizeHistoricalCoverage(strict).discovery.quote_evidence.evaluation_mode,'SIGNAL_ONLY');
  const {createServer}=await import('vite');
  const React=(await import('react')).default;
  const {renderToStaticMarkup}=await import('react-dom/server');
  const server=await createServer({root:new URL('../',import.meta.url).pathname,server:{middlewareMode:true,hmr:false,watch:{ignored:['**/*']}},appType:'custom',logLevel:'silent'});
  try {
    const {EstimatedResearchBanner,StageCard,Metrics,estimatedStageInfo}=await server.ssrLoadModule('/src/components/BacktestingLab.jsx');
    const banner=renderToStaticMarkup(React.createElement(EstimatedResearchBanner));
    assert.match(banner,/ESTIMATED CANDLE-PRICE RESEARCH/);
    assert.match(banner,/Not executable fills/);
    assert.match(banner,/Actual executable verdict remains NO TRADE/);
    assert.match(banner,/not proof that an order would fill/);
    const card=renderToStaticMarkup(React.createElement(StageCard,{info:estimatedStageInfo[0],preview:preview.discovery}));
    assert.match(card,/February · Baseline only/);
    assert.match(card,/Observed option minutes: 2/);
    assert.match(card,/375 expected/);
    assert.match(card,/missing minutes \(including session edges\): 373/);
    assert.match(card,/Internal gaps.*1/);
    assert.match(card,/1 sampled contract-sessions/);
    assert.match(card,/zero-volume rows: 1/);
    assert.match(card,/0 recorded AI decisions/);
    assert.doesNotMatch(card,/Stage evaluated|Net P&amp;L|Quote \+ size evidence/);
    const metrics=renderToStaticMarkup(React.createElement(Metrics,{metrics:{evaluation_mode:'CANDLE_ESTIMATED',net_pnl:10,trades:1,fees:5,executable_no_trade:1,hypothetical_buy_ce:1,hypothetical_buy_pe:0}}));
    assert.match(metrics,/Estimated net P&amp;L/);
    assert.match(metrics,/Estimated fees/);
    assert.match(metrics,/Estimated trades/);
    assert.match(metrics,/Actual executable NO TRADE/);
    assert.match(metrics,/not proof of liquidity/);
  } finally {await server.close();}
});

test('only explicit estimated datasets may use the bounded larger file limit', () => {
  const MiB=1024*1024;
  assert.doesNotThrow(()=>assertDatasetFileSize(50*MiB,HISTORICAL_TEMPLATE));
  assert.throws(()=>assertDatasetFileSize(50*MiB+1,HISTORICAL_TEMPLATE),/50 MiB strict/);
  assert.doesNotThrow(()=>assertDatasetFileSize(100*MiB,CANDLE_ESTIMATE_TEMPLATE));
  assert.throws(()=>assertDatasetFileSize(100*MiB+1,CANDLE_ESTIMATE_TEMPLATE),/100 MiB estimate/);
});

test('actual worker selects February discovery only for explicit baseline estimate and restores its checkpoint', async () => {
  const time='2026-02-02T09:20:00+05:30';
  const bar={timestamp:time,open:100,high:101,low:99,close:100};
  const dataset={...CANDLE_ESTIMATE_TEMPLATE,source:'Automated worker test only',
    spot:[bar],contracts:[{symbol:'NIFTY30APR2625000CE',expiry:'2026-04-30',strike:25000,option_type:'CE',lot_size:65,bars:[bar],minute_bars:[[time,10,11,9,10,65]]}],
    decisions:[{timestamp:time,available_at:time,variant_id:'baseline',verdict:'NO_TRADE',actual_verdict:'NO_TRADE'}],
    decision_provenance:{variants:[{id:'baseline',judge_advice:''}]}};
  let messages=[];
  const previousSelf=globalThis.self;
  globalThis.self={postMessage(message){messages.push(message)}};
  try {
    await import('../src/backtesting/labWorker.js');
    self.onmessage({data:{dataset}});
    assert.equal(messages.at(-1).type,'result',JSON.stringify(messages.at(-1)));
    const result=messages.at(-1).result;
    assert.deepEqual(Object.keys(result.stages.discovery.variants),['baseline']);
    assert.equal(result.stages.comparison.status,'NOT_RUN');
    assert.equal(result.stages.holdout.status,'NOT_RUN');
    assert.equal(result.selected_variant,null);
    assert.equal(result.checkpoint.completed,1);
    messages=[];
    self.onmessage({data:{dataset,checkpoint:result.checkpoint}});
    assert.equal(messages.at(-1).type,'result',JSON.stringify(messages.at(-1)));
    assert.deepEqual(messages.at(-1).result,result);
    messages=[];
    const strict={...dataset,evaluation_mode:undefined,minute_volume_unit:undefined};
    self.onmessage({data:{dataset:strict}});
    assert.equal(messages.at(-1).type,'result',JSON.stringify(messages.at(-1)));
    assert.notEqual(messages.at(-1).result.stages.holdout.status,'NOT_RUN');
    assert.equal(messages.at(-1).result.evaluation_mode,'SIGNAL_ONLY');
    messages=[];
    self.onmessage({data:{dataset:strict,checkpoint:result.checkpoint}});
    assert.equal(messages.at(-1).type,'error');
    assert.match(messages.at(-1).message,/Checkpoint does not match/);
  } finally {if(previousSelf===undefined)delete globalThis.self;else globalThis.self=previousSelf;}
});
