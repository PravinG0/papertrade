"""Fail-closed risk budget helpers (paper estimates, not guaranteed maximum loss)."""
import math

def long_risk(entry, stop, qty, fees):
    entry=float(entry); stop=float(stop or 0); qty=int(qty)
    if not (math.isfinite(entry) and math.isfinite(stop) and entry>0 and qty>0 and stop>=0):
        raise ValueError('invalid risk inputs')
    # No stop means full premium at risk; trailing stop above entry cannot eliminate fees/gap risk.
    effective=min(entry,stop)
    return (entry-effective)*qty+fees(entry*qty,effective*qty)

def budget_rejection(cfg,risk,open_risk,daily_pnl,reward,confidence,*,require_min_confidence=True,enforce_daily_loss=True):
    if not all(math.isfinite(float(v)) for v in (risk,open_risk,daily_pnl,reward,confidence)) or risk<=0:
        return 'Invalid risk evidence.'
    if risk>float(cfg['max_risk_per_trade_inr']): return 'Per-trade risk budget exceeded.'
    if risk+open_risk>float(cfg['max_open_risk_inr']): return 'Aggregate open risk budget exceeded.'
    if enforce_daily_loss and max(0,-daily_pnl)+risk+open_risk>float(cfg['max_daily_loss_inr']): return 'Projected daily loss budget exceeded.'
    if require_min_confidence and float(confidence)<float(cfg['min_confidence']): return 'Configured minimum confidence not met.'
    if not require_min_confidence and not 1<=float(confidence)<=10: return 'Invalid Judge conviction metadata.'
    if reward/risk<float(cfg['min_net_rr']): return 'Configured net reward/risk not met.'
    return None
