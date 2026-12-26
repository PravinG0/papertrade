import pytest
from agents.report_agent import ReportAgent


def test_fallback_does_not_invent_judge_or_final_outcome():
    agent = ReportAgent(api_key="")
    metrics = {"report_date": "2026-12-24", "total_trades": 2, "closed_trades_count": 1,
               "open_trades_count": 1, "net_pnl": 50, "total_charges": 10, "win_rate": 0,
               "sl_hit_count": 0, "profit_factor": 1}
    trades = [
        {"trade_id": "closed", "symbol": "NIFTY", "entry_price": 20, "exit_price": 20,
         "realized_pnl": 0, "unrealized_pnl": 50, "position_status": "CLOSED"},
        {"trade_id": "open", "symbol": "NIFTY", "entry_price": 20,
         "unrealized_pnl": 50, "position_status": "ACTIVE", "trade_status": "OPEN"},
    ]
    out = agent._generate_quantitative_analysis(trades, metrics)["trade_decision_analysis"]
    assert "Break-even" in out[0]["alignment_evaluation"]
    assert "₹0.00" in out[0]["actual_market_movement"]
    assert out[0]["initial_verdict"] == "No linked Judge verdict"
    assert "No recorded confidence" in out[0]["agent_calibration_feedback"]
    assert "pending" in out[1]["alignment_evaluation"]
