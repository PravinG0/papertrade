"""Fail-closed risk budget helpers (paper estimates, not guaranteed maximum loss)."""
import math

def long_risk(entry, stop, qty, fees):
    entry=float(entry); stop=float(stop or 0); qty=int(qty)
    if not (math.isfinite(entry) and math.isfinite(stop) and entry>0 and qty>0 and stop>=0):
        raise ValueError('invalid risk inputs')
    # No stop means full premium at risk; trailing stop above entry cannot eliminate fees/gap risk.
    effective=min(entry,stop)
    return (entry-effective)*qty+fees(entry*qty,effective*qty)

def budget_rejection(cfg,risk,open_risk,daily_pnl,reward,confidence):
    if not all(math.isfinite(float(v)) for v in (risk,open_risk,daily_pnl,reward,confidence)) or risk<=0:
        return 'Invalid risk evidence.'
    if risk>float(cfg['max_risk_per_trade_inr']): return 'Per-trade risk budget exceeded.'
    if risk+open_risk>float(cfg['max_open_risk_inr']): return 'Aggregate open risk budget exceeded.'
    if max(0,-daily_pnl)+risk+open_risk>float(cfg['max_daily_loss_inr']): return 'Projected daily loss budget exceeded.'
    if float(confidence)<float(cfg['min_confidence']): return 'Configured minimum confidence not met.'
    if reward/risk<float(cfg['min_net_rr']): return 'Configured net reward/risk not met.'
    return None
