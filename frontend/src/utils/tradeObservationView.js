/** Read-only presentation of saved evidence. Zero is an observed value, null is unknown. */
export function observationValue(value, suffix = '') {
  if (value == null || value === '' || typeof value === 'number' && !Number.isFinite(value)) return 'Unknown';
  if (typeof value === 'number') return value.toLocaleString('en-IN', {maximumFractionDigits: 4}) + suffix;
  return String(value) + suffix;
}

export function observationGroups(row) {
  const e = row.entry || {}, x=row.exit||{}, m=row.market_at_entry||{}, l=m.levels||{};
  const q=row.option_at_entry||{}, p=row.accounting||{}, d=row.debate||{}, g=q.greeks_estimate||{};
  const field=(label, value, suffix='')=>[label,observationValue(value,suffix)];
  return [
    {title:'Recorded fills',fields:[
      field('Entry price ₹',e.price),field('Entry time',e.timestamp),field('Planned SL ₹',e.stop_loss),field('Planned target ₹',e.target),
      field('Exit price ₹',x.price),field('Exit time',x.timestamp),field('Exit reason',x.reason),
      field('Saved trigger price ₹',x.saved_trigger_price),field('Saved trigger time',x.saved_trigger_timestamp),
      field('Trigger to fill',x.trigger_to_fill_seconds,' s'),field('Adverse fill vs actual trigger ₹',x.adverse_fill_vs_observed_trigger_amount),
      field('Gross P&L ₹',p.gross_pnl),field('Charges ₹',p.charges),field('Net P&L ₹',p.net_pnl)]},
    {title:'Stored market context',fields:[
      field('Evidence source',m.source),field('Snapshot time',m.snapshot_timestamp),field('Data quality',m.data_quality),
      field('Underlying price',m.underlying_price),field('RSI (5m)',m.rsi_5m),field('Session reference',m.vwap_or_session_reference),
      field('Session reference type',m.session_reference_kind),field('EMA20 (5m)',m.ema20_5m),field('EMA50 (5m)',m.ema50_5m),
      field('Regime',m.market_regime),field('VIX',m.vix),field('PCR',m.pcr),
      field('Spot minus stored put OI wall',l.spot_minus_put_oi_wall),field('Spot minus stored call OI wall',l.spot_minus_call_oi_wall),
      field('Spot minus prior 20 completed low',l.spot_minus_prior_20_low),field('Spot minus prior 20 completed high',l.spot_minus_prior_20_high),
      field('Completed 5m range context',l.completed_5m_breakout_context),
      ...Object.entries(m.timeframes||{}).map(([frame,value])=>field(frame+' direction',value?.direction))]},
    {title:'Saved option / AI evidence',fields:[
      field('Exact expiry',q.expiry),field('Calendar days to expiry',q.calendar_days_to_expiry_at_entry),
      field('Chain quote source',q.observed_chain_quote_source),field('Chain quote time',q.observed_chain_quote_timestamp),
      field('Chain bid ₹',q.observed_chain_bid),field('Chain ask ₹',q.observed_chain_ask),field('Chain spread %',q.observed_chain_spread_pct),
      field('Execution quote time',q.execution_validation_timestamp),field('Validated spread %',q.execution_validated_spread_pct),
      field('Estimated net R:R',q.execution_estimated_net_rr),field('Greeks estimate source',q.greeks_estimate_source),
      field('Estimated IV',g.iv),field('Estimated delta',g.delta),field('Estimated theta',g.theta),
      field('Estimated gamma',g.gamma),field('Estimated vega',g.vega),
      field('Original verdict',d.original_verdict),field('Final verdict',d.final_verdict),
      field('Bull confidence',d.bull_confidence),field('Bear confidence',d.bear_confidence),field('Judge confidence',d.confidence)]},
  ];
}
