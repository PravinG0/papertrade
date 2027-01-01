"""Focused tests for NIFTY WS candle diagnostics, mismatch reconciliation, and paper execution safeguards.

Offline only: mocked broker frames/quotes, disposable temporary SQLite DB via conftest.py.
No live broker orders, API calls, or production settings changes.
"""
import json
import struct
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from broker_stream import BrokerStream, EXCHANGE
from completed_cache import IST
from config import get_session_bounds, settings
from database import AppKVModel, UserModel, async_session_factory, init_db
from order_integrity import (
    compact_depth,
    compact_execution_evidence,
    prior_response,
    request_identity,
    simulate_executable_fill,
)
from paper_engine import PaperEngine, calculate_trade_charges
from stream_candles import StreamCandles


def _quote_packet(exchange, token, epoch_s, seq, ltp_rs, *, mode=2, depth=None):
    """Build a documented Angel One SmartStream 2.0 binary quote/snapquote packet."""
    size = 123 if mode == 2 else 379
    buf = bytearray(size)
    buf[0] = mode
    buf[1] = EXCHANGE[exchange]
    tok_bytes = str(token).encode("ascii")
    buf[2 : 2 + len(tok_bytes)] = tok_bytes
    struct.pack_into("<q", buf, 27, int(seq))
    struct.pack_into("<q", buf, 35, int(epoch_s * 1000))
    struct.pack_into("<q", buf, 43, int(round(ltp_rs * 100)))
    struct.pack_into("<q", buf, 67, 1000)
    struct.pack_into("<q", buf, 91, int(round(ltp_rs * 100)))
    struct.pack_into("<q", buf, 99, int(round(ltp_rs * 100)))
    struct.pack_into("<q", buf, 107, int(round(ltp_rs * 100)))
    struct.pack_into("<q", buf, 115, int(round(ltp_rs * 100)))
    if mode == 3 and depth:
        for i, lvl in enumerate((depth.get("buy") or [])[:5]):
            struct.pack_into("<hqqh", buf, 147 + i * 20, 1, int(lvl["quantity"]), int(round(lvl["price"] * 100)), 1)
        for i, lvl in enumerate((depth.get("sell") or [])[:5]):
            struct.pack_into("<hqqh", buf, 247 + i * 20, 0, int(lvl["quantity"]), int(round(lvl["price"] * 100)), 1)
    return bytes(buf)


def _feed_complete_minute(sc, key, minute_start_dt, prices):
    """Feed ticks spanning a complete 1m window with valid opening & closing brackets."""
    base = minute_start_dt.timestamp()
    offsets = [0.5 + i * (58.0 / max(1, len(prices) - 1)) for i in range(len(prices))]
    for off, p in zip(offsets, prices):
        sc.ingest(key, {"_feed_epoch": base + off, "ltp": p}, get_session_bounds)


def test_stream_candles_diagnostics_and_late_tick_accounting():
    sc = StreamCandles(max_gap=10, edge=2)
    key = ("NSE", "99926000")
    sc.track(key)
    start = datetime(2026, 11, 30, 12, 25, 0, tzinfo=IST)

    # Invalid & out-of-session ticks
    sc.ingest(key, {"_feed_epoch": start.timestamp(), "ltp": -10}, get_session_bounds)
    sc.ingest(key, {"_feed_epoch": start.timestamp(), "ltp": float("nan")}, get_session_bounds)
    sc.ingest(key, {"_feed_epoch": datetime(2026, 11, 30, 8, 0, 0, tzinfo=IST).timestamp(), "ltp": 25000}, get_session_bounds)

    # Valid minute with one late/out-of-order tick inside the minute
    sc.ingest(key, {"_feed_epoch": start.timestamp() + 0.5, "ltp": 25000.0}, get_session_bounds)
    sc.ingest(key, {"_feed_epoch": start.timestamp() + 5.0, "ltp": 25002.0}, get_session_bounds)
    sc.ingest(key, {"_feed_epoch": start.timestamp() + 3.0, "ltp": 24990.0}, get_session_bounds)  # late -> dropped
    for off in (12, 19, 26, 33, 40, 47, 54, 59.0):
        sc.ingest(key, {"_feed_epoch": start.timestamp() + off, "ltp": 25001.0}, get_session_bounds)
    # Close bracket in next minute
    sc.ingest(key, {"_feed_epoch": start.timestamp() + 60.5, "ltp": 25003.0}, get_session_bounds)

    rows = sc.rows(key)
    assert len(rows) == 1
    assert rows[0]["provenance"] == "websocket_observed"
    assert rows[0]["low"] == 25000.0  # late 24990 tick was NOT applied out of order
    meta = sc.get_bar_meta(key, int(start.timestamp()))
    assert meta is not None
    assert meta["late_ticks"] == 1
    assert meta["ticks"] >= 2
    assert meta["max_gap_s"] <= 10.0

    diag = sc.diagnostics(key)
    assert diag["closed_minutes"] == 1
    assert diag["dropped_invalid"] == 2
    assert diag["dropped_out_of_session"] == 1
    assert diag["dropped_out_of_order"] == 1


def test_reconcile_observed_5m_mismatches_matches_reported_deltas_without_suppression():
    """Verify bounded reconciliation against cached broker 5m bars records exact signed deltas."""
    svc = MagicMock()
    stream = BrokerStream(svc, enabled=True)
    key = ("NSE", "99926000")
    stream.completed_observations.track(key)

    # Build 12:25 (5 complete 1m bars) and 12:35 (5 complete 1m bars)
    m1225 = datetime(2026, 11, 30, 12, 25, 0, tzinfo=IST)
    m1235 = datetime(2026, 11, 30, 12, 35, 0, tzinfo=IST)
    for i in range(5):
        prices = [25100.0, 25105.0, 25098.0, 25102.0, 25102.0, 25102.0, 25102.0, 25102.0]
        if i == 2:
            prices[1] = 25110.00  # WS 5m high = 25110.00
        _feed_complete_minute(stream.completed_observations, key, m1225 + timedelta(minutes=i), prices)
    # Bracket 12:29 close
    stream.completed_observations.ingest(key, {"_feed_epoch": (m1225 + timedelta(minutes=5)).timestamp() + 0.5, "ltp": 25102.0}, get_session_bounds)

    for i in range(5):
        prices = [25120.0, 25124.0, 25115.0, 25121.0, 25121.0, 25121.0, 25121.0, 25121.0]
        if i == 1:
            prices[1] = 25130.00  # WS 5m high = 25130.00
            prices[2] = 25110.15  # WS 5m low  = 25110.15
        if i == 4:
            prices[-1] = 25119.80  # WS 5m close = 25119.80
        _feed_complete_minute(stream.completed_observations, key, m1235 + timedelta(minutes=i), prices)
    # Bracket 12:39 close
    stream.completed_observations.ingest(key, {"_feed_epoch": (m1235 + timedelta(minutes=5)).timestamp() + 0.5, "ltp": 25119.80}, get_session_bounds)

    # Cached official broker 5m bars exhibiting exact observed deltas:
    # 12:25: H -2.05; 12:35: H -0.90, L +0.15, C -0.20
    broker_5m = [
        {"time": int(m1225.timestamp()), "open": 25100.0, "high": 25112.05, "low": 25098.0, "close": 25102.0, "volume": 0.0, "provenance": "rest"},
        {"time": int(m1235.timestamp()), "open": 25120.0, "high": 25130.90, "low": 25110.00, "close": 25120.0, "volume": 0.0, "provenance": "rest"},
    ]

    first = stream.reconcile_cached_observations("NSE", "99926000", "FIVE_MINUTE", broker_5m)
    assert first == {"compared": 2, "mismatches": 2}
    assert stream.observed_mismatches == 2
    assert len(stream.recent_mismatches) == 2

    d1, d2 = stream.recent_mismatches
    assert d1["high_diff"] == -2.05 and d1["open_diff"] == 0.0 and d1["low_diff"] == 0.0 and d1["close_diff"] == 0.0
    assert d1["range_contained"] is True
    assert d1["cause_note"] == "sampled_quote_vs_broker_ohlc_exact_packet_cause_unproven"

    assert d2["high_diff"] == -0.90 and d2["low_diff"] == 0.15 and d2["close_diff"] == -0.20
    assert d2["range_contained"] is True

    # Deduplication: re-reconciling against the same cached bars must not double-count
    second = stream.reconcile_cached_observations("NSE", "99926000", "FIVE_MINUTE", broker_5m)
    assert second == {"compared": 2, "mismatches": 2}
    assert stream.observed_mismatches == 2


def test_broker_stream_tracks_dropped_frames_and_receipt_timestamp():
    svc = MagicMock()
    stream = BrokerStream(svc, enabled=True)
    stream.connected = True
    key = ("NSE", "99926000")
    now = time.time()

    # Unsubscribed frame
    assert stream.ingest(_quote_packet("NSE", "99926000", now, 1, 25000.0)) is False
    assert stream.dropped_unsubscribed == 1

    stream.active.add(key)
    # Valid frame
    assert stream.ingest(_quote_packet("NSE", "99926000", now, 2, 25001.0)) is True
    q = stream.get("NSE", "99926000")
    assert q is not None and q.get("receipt_timestamp")

    # Out-of-order frame
    assert stream.ingest(_quote_packet("NSE", "99926000", now - 1, 3, 24999.0)) is False
    assert stream.dropped_out_of_order == 1

    # Stale frame (older than 10s max_age, newer than previous? No, test stale on a fresh token)
    key2 = ("NSE", "99926001")
    stream.active.add(key2)
    assert stream.ingest(_quote_packet("NSE", "99926001", now - 30, 1, 25000.0)) is False
    assert stream.dropped_stale == 1

    st = stream.status()
    assert st["dropped_unsubscribed"] == 1
    assert st["dropped_out_of_order"] == 1
    assert st["dropped_stale"] == 1
    assert "stream_diagnostics" in st
    assert "recent_ohlc_mismatches" in st


def test_simulate_executable_fill_depth_slippage_partial_and_rejections():
    now = datetime(2026, 12, 30, 11, 0, 10, tzinfo=IST)
    fresh_ts = (now - timedelta(seconds=2)).isoformat()
    stale_ts = (now - timedelta(seconds=45)).isoformat()

    # 1. Fresh top-of-book BUY at ask with conservative slippage, no depth invented
    res = simulate_executable_fill(
        {"bid": 19.50, "ask": 20.00, "ltp": 19.70, "exchange_timestamp": fresh_ts, "receipt_timestamp": fresh_ts},
        "BUY", 65, now=now, slippage_bps=25.0, max_slippage_ticks=2,
    )
    assert res["status"] == "FILLED"
    assert res["base_side_price"] == 20.00
    assert res["executable_price"] == 20.05  # 20.00 + 0.05 (25bps = 0.05)
    assert res["depth_supplied"] is False

    # 2. SELL fills at bid (never LTP), conservative floor rounding
    res_sell = simulate_executable_fill(
        {"bid": 19.50, "ask": 20.00, "ltp": 19.80, "exchange_timestamp": fresh_ts},
        "SELL", 65, now=now, slippage_bps=10.0, max_slippage_ticks=2,
    )
    assert res_sell["status"] == "FILLED"
    assert res_sell["base_side_price"] == 19.50
    assert res_sell["executable_price"] <= 19.50

    # 3. Depth-walking VWAP across multiple levels
    depth = {
        "buy": [{"price": 19.80, "quantity": 100}],
        "sell": [{"price": 20.00, "quantity": 30}, {"price": 20.50, "quantity": 100}],
    }
    res_depth = simulate_executable_fill(
        {"bid": 19.80, "ask": 20.00, "exchange_timestamp": fresh_ts, "depth": depth},
        "BUY", 65, now=now, slippage_bps=0.0,
    )
    assert res_depth["status"] == "FILLED"
    assert res_depth["depth_supplied"] is True
    assert res_depth["levels_used"] == 2
    # VWAP = (30*20.00 + 35*20.50)/65 = 20.2692 -> ceil tick 20.30
    assert res_depth["executable_price"] == 20.30

    # 4. Insufficient depth -> DEFERRED by default, PARTIAL when allow_partial=True
    shallow = {"buy": [{"price": 19.80, "quantity": 50}], "sell": [{"price": 20.00, "quantity": 40}]}
    res_def = simulate_executable_fill(
        {"bid": 19.80, "ask": 20.00, "exchange_timestamp": fresh_ts, "depth": shallow},
        "BUY", 65, now=now, allow_partial=False,
    )
    assert res_def["status"] == "DEFERRED" and res_def["available_qty"] == 40

    res_part = simulate_executable_fill(
        {"bid": 19.80, "ask": 20.00, "exchange_timestamp": fresh_ts, "depth": shallow},
        "BUY", 65, now=now, allow_partial=True,
    )
    assert res_part["status"] == "PARTIAL" and res_part["filled_qty"] == 40 and res_part["remaining_qty"] == 25

    # 5. Stale exchange quote, stale receipt quote, and crossed book rejected
    assert simulate_executable_fill({"bid": 19.8, "ask": 20.0, "exchange_timestamp": stale_ts}, "BUY", 65, now=now)["status"] == "REJECTED"
    assert simulate_executable_fill({"bid": 19.8, "ask": 20.0, "exchange_timestamp": fresh_ts, "receipt_timestamp": stale_ts}, "BUY", 65, now=now)["status"] == "REJECTED"
    assert simulate_executable_fill({"bid": 20.5, "ask": 20.0, "exchange_timestamp": fresh_ts}, "BUY", 65, now=now)["status"] == "REJECTED"
    assert compact_depth({"buy": [{"price": 20.5, "quantity": 10}], "sell": [{"price": 20.0, "quantity": 10}]}) is None


def test_compact_execution_evidence_never_invents_missing_fields():
    ev = compact_execution_evidence(
        symbol="NIFTY31DEC2625200CE",
        underlying="NIFTY",
        expiry="2026-12-31",
        strike=25200,
        option_type="CE",
        side="BUY",
        quantity=65,
        lots=1,
        lot_size=65,
        bid=19.80,
        ask=20.00,
        fill_price=20.00,
    )
    assert ev["depth_supplied"] is False
    assert ev["depth_top"] is None
    assert ev["receipt_timestamp"] is None
    assert ev["exchange_quote_timestamp"] is None
    assert ev["charges_counted_once"] is True
    assert ev["spread_pct"] == round(100.0 * 0.20 / 19.90, 3)


@pytest.mark.asyncio
async def test_paper_engine_persists_compact_evidence_idempotency_and_mcx_off(monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "ALLOW_OFFHOURS_TRADING", True)
    wallet = PaperEngine(initial_capital=5000.0)
    async with async_session_factory() as db:
        u = UserModel(username="safeguard-" + uuid.uuid4().hex, email=uuid.uuid4().hex + "@example.invalid", hashed_password="test")
        db.add(u)
        await db.flush()
        uid = u.id
        await db.commit()

    # MCX must remain blocked
    mcx = await wallet.place_order({"underlying": "CRUDEOIL", "symbol": "CRUDEOIL19JAN27FUT", "strike": 6000, "option_type": "CE", "lots": 1, "price": 100}, user_id=uid)
    assert mcx["status"] == "REJECTED" and "MCX" in mcx["reject_reason"]

    # Idempotent NIFTY BUY order persists compact evidence in wallet-event
    idem_key, fp = request_identity(uid, "req-" + uuid.uuid4().hex, {"symbol": "NIFTY31DEC2625200CE", "lots": 1})
    order = {
        "symbol": "NIFTY31DEC2625200CE",
        "underlying": "NIFTY",
        "strike": 25200,
        "option_type": "CE",
        "lots": 1,
        "lot_size": 65,
        "side": "BUY",
        "order_type": "MARKET",
        "price": 15.0,
        "current_ltp": 15.0,
        "stop_loss": 10.0,
        "target": 25.0,
        "_idempotency_key": idem_key,
        "_fingerprint": fp,
    }
    res1 = await wallet.place_order(order, user_id=uid)
    assert res1["status"] == "EXECUTED"
    pos_id = res1["position_id"]

    # Duplicate retry returns prior response without creating a second position
    res2 = await wallet.place_order(order, user_id=uid)
    assert res2["position_id"] == pos_id

    # Exit position and verify single round-trip charge accounting & durable wallet event
    exit_res = await wallet.exit_position(pos_id, exit_price=18.0, reason="TARGET_HIT", user_id=uid)
    assert exit_res["status"] == "SUCCESS"
    expected_charges = calculate_trade_charges(15.0 * 65, 18.0 * 65, underlying="NIFTY")["total_charges"]
    assert exit_res["charges"]["total_charges"] == expected_charges
    assert exit_res["realized_pnl"] == round((18.0 - 15.0) * 65 - expected_charges, 2)

    async with async_session_factory() as db:
        ev_exit = await db.get(AppKVModel, f"wallet-event:{pos_id}:EXIT")
        assert ev_exit is not None
        payload = json.loads(ev_exit.value)
        assert payload["charges_counted_once"] is True
        assert payload["charges"]["total_charges"] == expected_charges


@pytest.mark.asyncio
async def test_manual_api_entry_and_exit_wire_fill_simulator_and_durable_evidence(monkeypatch):
    """Real FastAPI endpoints exercise simulate_executable_fill + compact evidence persistence."""
    from fastapi.testclient import TestClient
    import main as main_mod
    from unittest.mock import AsyncMock

    await init_db()
    monkeypatch.setattr(settings, "ALLOW_OFFHOURS_TRADING", True)
    monkeypatch.setattr(main_mod, "_is_market_open", lambda: True)
    monkeypatch.setattr(main_mod.angel_service, "is_configured", lambda: True)
    monkeypatch.setattr(main_mod.angel_service, "ensure_contracts", AsyncMock())

    async with async_session_factory() as db:
        u = UserModel(username="api-int-" + uuid.uuid4().hex, email=uuid.uuid4().hex + "@example.invalid", hashed_password="test")
        db.add(u)
        await db.flush()
        uid = u.id
        await db.commit()

    # Override auth dependency to isolate user
    async def _fake_user():
        return UserModel(id=uid, username="api-int", email="api@example.invalid", hashed_password="test")

    main_mod.app.dependency_overrides[main_mod.get_current_user] = _fake_user
    try:
        client = TestClient(main_mod.app)
        now = datetime.now(IST)
        fresh_ts = now.isoformat()
        stale_ts = (now - timedelta(seconds=60)).isoformat()

        # 1. Stale quote fails closed (503)
        monkeypatch.setattr(main_mod.angel_service, "get_option_quote", AsyncMock(return_value={
            "symbol": "NIFTY31DEC2625200CE", "expiry": "2026-12-31", "lot_size": 65,
            "ltp": 20.0, "bid": 19.8, "ask": 20.0, "bid_qty": 100, "ask_qty": 100,
            "depth_top": {"buy": [{"price": 19.8, "quantity": 100}], "sell": [{"price": 20.0, "quantity": 100}]},
            "exchange_timestamp": stale_ts, "receipt_timestamp": fresh_ts, "quote_transport": "websocket",
        }))
        r_stale = client.post("/api/trading/order", json={
            "underlying": "NIFTY", "strike": 25200, "option_type": "CE",
            "side": "BUY", "order_type": "MARKET", "lots": 1, "stop_loss": 10.0, "target": 35.0,
        })
        assert r_stale.status_code == 503
        assert "stale_exchange_quote" in r_stale.json()["detail"]

        # 2. Insufficient displayed depth defers/blocks (503)
        monkeypatch.setattr(main_mod.angel_service, "get_option_quote", AsyncMock(return_value={
            "symbol": "NIFTY31DEC2625200CE", "expiry": "2026-12-31", "lot_size": 65,
            "ltp": 20.0, "bid": 19.8, "ask": 20.0, "bid_qty": 100, "ask_qty": 30,
            "depth_top": {"buy": [{"price": 19.8, "quantity": 100}], "sell": [{"price": 20.0, "quantity": 30}]},
            "exchange_timestamp": fresh_ts, "receipt_timestamp": fresh_ts, "quote_transport": "websocket",
        }))
        r_def = client.post("/api/trading/order", json={
            "underlying": "NIFTY", "strike": 25200, "option_type": "CE",
            "side": "BUY", "order_type": "MARKET", "lots": 1, "stop_loss": 10.0, "target": 35.0,
        })
        assert r_def.status_code == 503
        assert "insufficient_displayed_depth" in r_def.json()["detail"]

        # 3. Valid multi-level depth fills at depth-walked VWAP ask (NOT flat top ask 20.00)
        #    (30 * 20.00 + 35 * 20.50) / 65 = 20.2692 -> ceil tick 20.30
        monkeypatch.setattr(main_mod.angel_service, "get_option_quote", AsyncMock(return_value={
            "symbol": "NIFTY31DEC2625200CE", "expiry": "2026-12-31", "lot_size": 65,
            "ltp": 19.90, "bid": 19.80, "ask": 20.00, "bid_qty": 100, "ask_qty": 30,
            "depth_top": {
                "buy": [{"price": 19.80, "quantity": 100}],
                "sell": [{"price": 20.00, "quantity": 30}, {"price": 20.50, "quantity": 100}],
            },
            "exchange_timestamp": fresh_ts, "receipt_timestamp": fresh_ts, "quote_transport": "websocket",
        }))
        req_id = "api-idem-" + uuid.uuid4().hex
        r_ok = client.post("/api/trading/order", json={
            "underlying": "NIFTY", "strike": 25200, "option_type": "CE",
            "side": "BUY", "order_type": "MARKET", "lots": 1, "stop_loss": 10.0, "target": 35.0,
            "request_id": req_id,
        })
        assert r_ok.status_code == 200, r_ok.text
        filled = r_ok.json()
        assert filled["status"] == "EXECUTED"
        assert filled["filled_price"] == 20.30
        pos_id = filled["position_id"]

        # Verify durable compact entry evidence
        async with async_session_factory() as db:
            ev_row = await db.get(AppKVModel, f"wallet-event:{pos_id}:ENTRY")
            assert ev_row is not None
            ev_data = json.loads(ev_row.value)["execution_evidence"]
            assert ev_data["symbol"] == "NIFTY31DEC2625200CE"
            assert ev_data["expiry"] == "2026-12-31"
            assert ev_data["exchange_quote_timestamp"] == fresh_ts
            assert ev_data["receipt_timestamp"] == fresh_ts
            assert ev_data["quote_transport"] == "websocket"
            assert ev_data["depth_supplied"] is True
            assert ev_data["base_side_price"] == 20.00
            assert ev_data["fill_price"] == 20.30
            assert ev_data["slippage_per_unit"] == 0.30
            assert ev_data["charges_counted_once"] is True

        # 4. Manual exit with insufficient depth fails closed (503), position remains open
        monkeypatch.setattr(main_mod.angel_service, "executable_quotes", AsyncMock(return_value={
            pos_id: {
                "symbol": "NIFTY31DEC2625200CE", "expiry": "2026-12-31",
                "bid": 24.00, "ask": 24.20, "ltp": 24.10,
                "depth_top": {"buy": [{"price": 24.00, "quantity": 20}], "sell": [{"price": 24.20, "quantity": 100}]},
                "exchange_timestamp": fresh_ts, "receipt_timestamp": fresh_ts, "quote_transport": "websocket",
                "executable_price": 24.00,
            }
        }))
        r_exit_def = client.post(f"/api/trading/position/{pos_id}/exit")
        assert r_exit_def.status_code == 503
        assert pos_id in main_mod.paper_engine.active_positions

        # 5. Manual exit with multi-level depth settles at depth-walked VWAP bid
        #    (35 * 24.00 + 30 * 23.50) / 65 = 23.7692 -> floor tick 23.75
        monkeypatch.setattr(main_mod.angel_service, "executable_quotes", AsyncMock(return_value={
            pos_id: {
                "symbol": "NIFTY31DEC2625200CE", "expiry": "2026-12-31",
                "bid": 24.00, "ask": 24.20, "ltp": 24.10,
                "depth_top": {
                    "buy": [{"price": 24.00, "quantity": 35}, {"price": 23.50, "quantity": 100}],
                    "sell": [{"price": 24.20, "quantity": 100}],
                },
                "exchange_timestamp": fresh_ts, "receipt_timestamp": fresh_ts, "quote_transport": "websocket",
                "executable_price": 24.00,
            }
        }))
        r_exit_ok = client.post(f"/api/trading/position/{pos_id}/exit")
        assert r_exit_ok.status_code == 200, r_exit_ok.text
        ex = r_exit_ok.json()
        assert ex["exit_price"] == 23.75
        expected_charges = calculate_trade_charges(20.30 * 65, 23.75 * 65, underlying="NIFTY")["total_charges"]
        assert ex["charges"]["total_charges"] == expected_charges

        async with async_session_factory() as db:
            ev_exit_row = await db.get(AppKVModel, f"wallet-event:{pos_id}:EXIT")
            assert ev_exit_row is not None
            ex_data = json.loads(ev_exit_row.value)["exit_evidence"]
            assert ex_data["exchange_quote_timestamp"] == fresh_ts
            assert ex_data["receipt_timestamp"] == fresh_ts
            assert ex_data["depth_supplied"] is True
            assert ex_data["base_side_price"] == 24.00
            assert ex_data["fill_price"] == 23.75
            assert ex_data["slippage_per_unit"] == 0.25
            assert ex_data["charges_counted_once"] is True
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_current_user, None)
