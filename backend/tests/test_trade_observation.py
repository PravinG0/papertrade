"""Deterministic observation-only reports use saved, account-scoped evidence."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
import json
import uuid
import pytest
from sqlalchemy import select
from config import settings
from database import AITradeEvidenceModel, AppKVModel, DebateRecordModel, PaperTradeModel, UserModel, async_session_factory, init_db
from trade_observation import cached_5m_observation, daily_observations, summarize_trade, observation_markdown
from adaptive_memory import IST
from mcx_market import ledger_key, _empty_mcx_ledger
from mcx_storage import edit

DAY="2026-12-29"
START=f"{DAY} 11:41:04"
END=f"{DAY} 11:44:26"
SYMBOL="NIFTY29DEC2625200PE"


def trade(**changes):
    return dict(id="pos-test",symbol=SYMBOL,underlying="NIFTY",option_type="PE",side="BUY",
        quantity=65,entry_price=16.5,exit_price=13.1,stop_loss=12,target=28,status="CLOSED",
        created_at=START,closed_at=END,exit_reason="STOP_LOSS_HIT",gross_pnl=-221,total_charges=49.31,realized_pnl=-270.31,**changes)


def snapshot():
    return {"symbol":"NIFTY","data_status":"live","spot_fresh":True,"data_quality":{"status":"FULL"},"spot_price":25212,
            "rsi":28.3,"put_oi_wall":25200,"call_oi_wall":25300,"option_expiry":DAY,"timestamp":START,
            "market_regime":"BEAR_TREND","quant_version":"quant-v1","execution_validation":{"eligible":True,
            "quote_exchange_timestamp":START,"metrics":{"spread_pct":.5,"net_risk":340.0}},
            "affordable_contracts":[{"symbol":SYMBOL,"bid":16,"ask":16.2,"ltp":16.1,"exchange_timestamp":START}]}


def test_exact_trigger_rebound_is_not_assumed_from_exit_price():
    t=trade()
    row=summarize_trade(t,market="NIFTY",entry_snapshot=snapshot())
    assert row["exit"]["saved_trigger_price"] is None
    assert row["exit"]["exit_minus_planned_level"]==1.1
    assert row["exit"]["adverse_fill_vs_observed_trigger_amount"] is None
    e={"reason":"STOP_LOSS_HIT","observed_price":11.9,"observed_at":f"{DAY} 11:44:20","symbol":SYMBOL}
    row=summarize_trade(t,market="NIFTY",entry_snapshot=snapshot(),exit_intent=e)
    assert row["exit"]["saved_trigger_price"]==11.9
    assert row["exit"]["adverse_fill_vs_observed_trigger_amount"]==-78
    assert row["exit"]["trigger_to_fill_seconds"]==6
    assert row["market_at_entry"]["levels"]["spot_minus_put_oi_wall"]==12
    assert row["option_at_entry"]["execution_validated_spread_pct"]==.5
    assert row["option_at_entry"]["observed_chain_ask"]==16.2
    assert row["option_at_entry"]["greeks_estimate"] is None
    assert row["accounting"]["net_pnl"]==-270.31


def test_missing_and_wrong_contract_evidence_stays_unknown():
    t=trade()
    row=summarize_trade(t,market="NIFTY",exit_intent={"symbol":"different","reason":"STOP_LOSS_HIT","observed_price":11.9,"observed_at":END})
    assert row["market_at_entry"]["source"]=="unavailable"
    assert row["market_at_entry"]["rsi_5m"] is None
    assert row["option_at_entry"]["expiry"] is None
    assert row["exit"]["saved_trigger_price"] is None
    assert "Unknown" in "\n".join(observation_markdown([row]))


def test_completed_bar_metadata_no_current_data_needed():
    now=datetime(2026,12,29,12,0,tzinfo=IST)
    bars=[dict(time=(now+timedelta(minutes=5*i)).timestamp(),open=5000-i,high=5001-i,low=4999-i,close=5000-i) for i in range(21)]
    result=cached_5m_observation(bars)
    assert result["rsi_14"]==0 and result["last_close_vs_prior_20_range"]=="WITHIN"
    assert result["prior_20_completed_low"]==4980
    assert cached_5m_observation(bars[:20])=={}


@pytest.mark.asyncio
async def test_readonly_review_two_markets_owner_scope_and_future_outcome(monkeypatch):
    # Even if called from the existing endpoint, no broker, LLM or automatic agent should run.
    import angel_service, gemini_gateway, debate_engine
    async def fail(*a,**kw): raise AssertionError("Network/or agent execution forbidden")
    monkeypatch.setattr(angel_service.angel_service,"get_token_quotes",fail)
    monkeypatch.setattr(angel_service.angel_service,"get_candles_with_meta",fail)
    monkeypatch.setattr(gemini_gateway,"generate",fail)
    monkeypatch.setattr(debate_engine.debate_engine,"run_debate",fail)
    await init_db()
    async with async_session_factory() as db:
        n='observe-'+uuid.uuid4().hex[:12]
        a,b=(UserModel(username=n+suffix,email=n+suffix+'@example.invalid',hashed_password='unused') for suffix in ('a','b'))
        db.add_all([a,b]);await db.flush();owner,other=a.id,b.id
        ids=[]
        for uid,when in [(owner,END),(owner,"2026-12-30 09:20:00"),(other,END)]:
            pid='pos-'+uuid.uuid4().hex
            ids.append(pid)
            db.add(PaperTradeModel(id=pid,user_id=uid,symbol=SYMBOL,underlying='NIFTY',strike=25200,option_type='PE',
                side='BUY',lots=1,quantity=65,entry_price=16.5,exit_price=13.1,current_ltp=13.1,pnl=-270.31,
                gross_pnl=-221,total_charges=49.31,realized_pnl=-270.31,status='CLOSED',stop_loss=12,target=28,
                created_at=START,closed_at=when,exit_reason='STOP_LOSS_HIT'))
        await db.flush()
        did='deb-'+uuid.uuid4().hex
        db.add(AITradeEvidenceModel(debate_id=did,position_id=ids[0],user_id=owner,auto_executed=1,snapshot=json.dumps(snapshot()),confidence=8,created_at=START))
        db.add(DebateRecordModel(id=did,user_id=owner,symbol='NIFTY',position_id=ids[0],payload=json.dumps({"id":did,"judge":{"verdict":"BUY PE","confidence":8}}),created_at=START))
        db.add(AppKVModel(key='exit-intent-v621:'+ids[0],value=json.dumps({"user_id":owner,"position_id":ids[0],
            "symbol":SYMBOL,"reason":"STOP_LOSS_HIT","observed_price":11.9,"observed_at":f"{DAY} 11:44:20"})))
        await db.commit()
    mcx_symbol="CRUDEOIL19JAN275000PE"
    async with edit(ledger_key(owner,"paper"),_empty_mcx_ledger) as data:
        data["trades"]=[{"id":"mcx-owner","symbol":mcx_symbol,"token":"abc","expiry":"2027-01-19","option_type":"PE","side":"BUY",
            "status":"CLOSED","quantity":100,"entry_price":10,"exit_price":8,"stop_loss":8.1,"target":14,"entered_at":START,
            "closed_at":END,"exit_reason":"STOP_LOSS_HIT","charges":50,"net_pnl":-250,"debate_id":"mcx-deb",
            "exit_intent":{"symbol":mcx_symbol,"reason":"STOP_LOSS_HIT","observed_price":8.1,"observed_at":f"{DAY} 11:44:20"}}]
        data["debates"]=[{"id":"mcx-deb","timestamp":START,"verdict":"BUY PE","judge":{"verdict":"BUY PE"},
            "market_snapshot":{"data_status":"cached","spot_fresh":True,"data_quality":{"status":"FULL"},"spot_price":5000,"expiry":"2027-01-19",
                "options":[{"symbol":mcx_symbol,"token":"abc","bid":9.95,"ask":10,"exchange_timestamp":START}]},
            "observation_cached_5m":{"rsi_14":23.5,"prior_20_completed_low":4990,"prior_20_completed_high":5010,
                                     "last_close_vs_prior_20_range":"WITHIN"},
            "option_validation":{"metrics":{"spread_pct":.5}}}]
    # Exercise the exact authenticated endpoint the frontend button uses, and
    # make any attempt to generate a new existing-style AI report fail.
    from auth import create_access_token
    from main import app
    from agents.report_agent import report_agent
    from httpx import AsyncClient, ASGITransport
    monkeypatch.setattr(report_agent,"get_or_generate_report",fail)
    token=create_access_token({"sub":str(owner),"username":n+"a"})
    async with AsyncClient(transport=ASGITransport(app=app),base_url="http://test") as ac:
        denied=await ac.get("/api/reports/daily/observations",params={"date":DAY})
        assert denied.status_code==401
        headers={"Authorization":"Bearer "+token}
        bad=await ac.get("/api/reports/daily/observations",params={"date":DAY,"market":"BAD"},headers=headers)
        assert bad.status_code==400
        response=await ac.get("/api/reports/daily/observations",params={"date":DAY,"market":"ALL"},headers=headers)
        assert response.status_code==200
        mcx_only=await ac.get("/api/reports/daily/observations",params={"date":DAY,"market":"MCX"},headers=headers)
        assert mcx_only.status_code==200 and [r["trade_id"] for r in mcx_only.json()["trades"]]==["mcx-owner"]
    result=response.json()
    assert result["observation_only"] and len(result["trades"])==3
    by_id={r["trade_id"]:r for r in result["trades"]}
    assert ids[2] not in by_id
    assert by_id[ids[0]]["exit"]["saved_trigger_price"]==11.9
    assert by_id[ids[1]]["status"]=="OPEN" and by_id[ids[1]]["accounting"]["net_pnl"] is None
    assert by_id[ids[1]]["exit"]["price"] is None
    mcx=by_id["mcx-owner"]
    assert mcx["market_at_entry"]["source"]=="debate_snapshot"
    assert mcx["market_at_entry"]["rsi_5m"]==23.5
    assert mcx["market_at_entry"]["levels"]["spot_minus_prior_20_low"]==10
    assert mcx["option_at_entry"]["observed_chain_ask"]==10
    assert mcx["accounting"]["gross_source"]=="derived_from_saved_net_plus_charges"
    assert mcx["exit"]["adverse_fill_vs_observed_trigger_amount"]==10
    # Read-only, no outcome mutation.
    async with async_session_factory() as db:
        assert (await db.get(PaperTradeModel,ids[1])).status=="CLOSED"
