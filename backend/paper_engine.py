"""
TradeLab Paper Trading Execution and Portfolio Engine with Persistent SQLite Storage.

Provides:
- Virtual cash wallet with ₹10,00,000 starting capital per user.
- Order management: Market, Limit, and Stop-Loss orders (Buy/Sell CE & PE).
- Real-time Mark-to-Market (MTM) P&L calculator and position tracker.
- Automated Stop-Loss and Target monitoring.
- Closed trades journal and calendar heatmap analytics persistently saved in SQLite.
"""

from __future__ import annotations


import asyncio
import logging
import math
import json
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import String, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import require_active_index, INDEX_CONFIG, get_index_spec, get_session_bounds, normalize_index_symbol, settings, is_trading_day
from database import PaperTradeModel, PortfolioModel, PendingOrderModel, AppKVModel, AITradeEvidenceModel, async_session_factory
from adaptive_memory import parse_time
from wallet_accounting import wallet_accounting, position_margin
from order_integrity import prior_response, remember_response, wallet_event, finish_pending

logger = logging.getLogger("paper_engine")
IST = ZoneInfo("Asia/Kolkata")


# ── Statutory charge rates for index OPTIONS (premium turnover) ─────────────────────────────
# Rates change: re-check against NSE/BSE circulars and the Finance Act before relying on net P&L.
#   STT        0.15% of premium on the SELL side only       (Budget 2026, effective 1 Apr 2026;
#                                                            was 0.10% from 1 Oct 2024)
#   Exchange   NSE index options 0.03553% of premium per side (NSE circular FA73061, from 1 Mar 2026,
#              includes the 0.0001% investor-protection fund);
#              BSE (SENSEX) options 0.0325% per side          (BSE, from 1 Oct 2024)
#   SEBI fee   Rs 10 per crore (0.0001%)
#   Stamp duty 0.003% of premium on the BUY side only
#   GST        18% on brokerage + exchange charge + SEBI fee
#   Brokerage  flat Rs 20 per executed order (Angel One)
STT_OPTIONS_SELL = 0.0015
EXCHANGE_CHARGE_RATE = {"NSE": 0.0003553, "BSE": 0.000325}
SEBI_FEE_RATE = 0.000001
STAMP_DUTY_BUY = 0.00003
GST_RATE = 0.18
BROKERAGE_PER_ORDER = 20.0


def calculate_trade_charges(
    buy_turnover: float,
    sell_turnover: float,
    orders_count: int = 2,
    underlying: str = "NIFTY",
) -> dict[str, float]:
    """Realistic Indian broker and statutory charges for one round trip in index options."""
    exch = "BSE" if normalize_index_symbol(underlying) == "SENSEX" else "NSE"
    brokerage = round(BROKERAGE_PER_ORDER * orders_count, 2)
    stt = round(sell_turnover * STT_OPTIONS_SELL, 2)
    tot_turnover = buy_turnover + sell_turnover
    exchange_charges = round(tot_turnover * EXCHANGE_CHARGE_RATE[exch], 2)
    sebi_charges = round(tot_turnover * SEBI_FEE_RATE, 2)
    stamp_duty = round(buy_turnover * STAMP_DUTY_BUY, 2)
    gst = round((brokerage + exchange_charges + sebi_charges) * GST_RATE, 2)

    total_charges = round(brokerage + stt + exchange_charges + sebi_charges + stamp_duty + gst, 2)
    return {
        "brokerage": brokerage,
        "stt": stt,
        "exchange_charges": exchange_charges,
        "sebi_charges": sebi_charges,
        "stamp_duty": stamp_duty,
        "gst": gst,
        "total_charges": total_charges,
    }


def compute_drawdown(closed_trades: list[dict[str, Any]], starting_capital: float) -> tuple[float, float]:
    """Compute max drawdown in currency and percentage from trade history."""
    if not closed_trades:
        return 0.0, 0.0
    equity = starting_capital
    peak = starting_capital
    max_dd = 0.0
    max_dd_pct = 0.0

    sorted_trades = sorted(closed_trades, key=lambda t: t.get("exit_time", "") or t.get("closed_at", ""))
    for t in sorted_trades:
        equity += t.get("realized_pnl", 0.0)
        if equity > peak:
            peak = equity
        dd = peak - equity
        dd_pct = (dd / peak) * 100.0 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct

    return round(max_dd, 2), round(max_dd_pct, 2)


class PaperEngine:
    """Paper Trading Engine with MTM tracking and SQLite persistence."""

    _instance: Optional[PaperEngine] = None

    def __init__(self, initial_capital: float = 1000000.0) -> None:
        self.initial_capital = initial_capital
        # Active in-memory tracking for real-time MTM and fast order management
        self.active_positions: dict[str, dict[str, Any]] = {}  # pos_id -> Position
        self.active_orders: dict[str, dict[str, Any]] = {}     # order_id -> Order
        self._lock = asyncio.Lock()
        self._change_callbacks: list[Any] = []

    def register_change_callback(self, cb: Any) -> None:
        if cb not in self._change_callbacks:
            self._change_callbacks.append(cb)

    async def _notify_change(self, user_id: Optional[int] = None) -> None:
        for cb in list(self._change_callbacks):
            try:
                if asyncio.iscoroutinefunction(cb):
                    asyncio.create_task(cb(user_id))
                else:
                    cb(user_id)
            except Exception as exc:
                logger.debug("Change callback error: %s", exc)

    @classmethod
    def get_instance(cls) -> PaperEngine:
        if cls._instance is None:
            cls._instance = cls(initial_capital=getattr(settings, "VIRTUAL_STARTING_CAPITAL", 1000000.0))
        return cls._instance

    def _now_ist(self) -> str:
        return datetime.now(tz=IST).strftime("%Y-%m-%d %H:%M:%S")

    def _today_date(self) -> str:
        return datetime.now(tz=IST).strftime("%Y-%m-%d")

    async def _get_or_create_portfolio(self, session: AsyncSession, user_id: Optional[int]) -> PortfolioModel:
        """Fetch or initialize persistent user portfolio in database."""
        if user_id is not None:
            stmt = select(PortfolioModel).where(PortfolioModel.user_id == user_id)
        else:
            stmt = select(PortfolioModel).where(PortfolioModel.user_id.is_(None))

        port = (await session.execute(stmt)).scalars().first()
        if not port:
            candidate = PortfolioModel(
                user_id=user_id,
                initial_capital=self.initial_capital,
                cash_balance=self.initial_capital,
                margin_used=0.0,
                updated_at=self._now_ist(),
            )
            try:
                async with session.begin_nested():
                    session.add(candidate)
                await session.commit()
                await session.refresh(candidate)
                port = candidate
            except IntegrityError:
                port = (await session.execute(stmt)).scalars().first()
                if port is None:
                    raise
        return port

    @staticmethod
    def _owner(model, user_id):
        return model.user_id.is_(None) if user_id is None else model.user_id == user_id

    async def _lock_portfolio(self, session, user_id):
        # UPDATE acquires a PostgreSQL row lock or SQLite writer lock until commit.
        # Acquire before reading balances/trade status; refresh any cached ORM values.
        result = await session.execute(update(PortfolioModel).where(self._owner(PortfolioModel, user_id))
                                       .values(updated_at=PortfolioModel.updated_at))
        port = await self._get_or_create_portfolio(session, user_id)
        if result.rowcount == 0:
            await session.execute(update(PortfolioModel).where(PortfolioModel.id == port.id)
                                  .values(updated_at=PortfolioModel.updated_at))
        await session.refresh(port)
        return port

    async def _active_margin(self, session, user_id):
        await session.flush()
        rows = (await session.execute(select(PaperTradeModel).where(
            self._owner(PaperTradeModel, user_id), PaperTradeModel.status == "ACTIVE"))).scalars().all()
        return position_margin([row.to_dict() for row in rows])

    async def restore_from_db(self) -> None:
        """Restore active positions from SQLite into memory on server startup."""
        try:
            async with async_session_factory() as session:
                stmt = select(PaperTradeModel).where(PaperTradeModel.status == "ACTIVE")
                res = await session.execute(stmt)
                trades = res.scalars().all()
                pending = (await session.execute(select(PendingOrderModel))).scalars().all()
                restored_orders = {}
                for row in pending:
                    order = json.loads(row.payload)
                    if order.get("replay") or not str(order.get("timestamp", "")).startswith(self._today_date()):
                        await session.delete(row)
                        await finish_pending(session,order,{**order,'status':'EXPIRED','expired_time':self._now_ist()})
                    else:
                        restored_orders[row.id] = order
                await session.commit()
                async with self._lock:
                    self.active_orders.update(restored_orders)
                    for t in trades:
                        td = t.to_dict()
                        td["trade_status"] = "OPEN"
                        self.active_positions[t.id] = td
                logger.info("Restored %d active paper positions from DB.", len(trades))
        except Exception as exc:
            logger.warning("Could not restore active positions from DB: %s", exc)
            if settings.CLOUD_PRODUCTION: raise

    async def get_state(self, user_id: Optional[int] = None, *, include_history: bool = True) -> dict[str, Any]:
        """Return full (or lightweight aggregate when include_history=False) snapshot of trading account."""
        async with self._lock:
            async with async_session_factory() as session:
                port = await self._get_or_create_portfolio(session, user_id)
                # A lightweight poll needs full active positions but only the narrow
                # accounting columns of closed trades. Never transfer the entire
                # closed trade record or repeat the wallet row for every closed trade.
                trade_join = self._owner(PaperTradeModel, user_id)
                if not include_history:
                    trade_join = trade_join & (PaperTradeModel.status == "ACTIVE")
                snapshot = (await session.execute(select(PortfolioModel, PaperTradeModel, AppKVModel)
                    .select_from(PortfolioModel)
                    .outerjoin(PaperTradeModel, trade_join)
                    .outerjoin(AppKVModel, AppKVModel.key == f"wallet-reset-baseline:{port.id}")
                    .where(PortfolioModel.id == port.id)
                    .execution_options(populate_existing=True))).all()
                port, _, baseline_record = snapshot[0]
                cash_balance = port.cash_balance
                stored_margin = port.margin_used
                initial_capital = port.initial_capital
                reset_baseline = float(baseline_record.value) if baseline_record else 0.0
                rows = [row.to_dict() for _, row, _ in snapshot if row is not None]
                if not include_history:
                    accounting_rows = (await session.execute(select(
                        PaperTradeModel.realized_pnl, PaperTradeModel.gross_pnl,
                        PaperTradeModel.total_charges, PaperTradeModel.closed_at,
                        PaperTradeModel.exit_reason,
                    ).where(self._owner(PaperTradeModel, user_id),
                            PaperTradeModel.status == "CLOSED"))).all()
                    # Preserve the per-trade rounding and time semantics of to_dict().
                    rows.extend({"status": "CLOSED", "realized_pnl": round(r.realized_pnl, 2),
                                 "gross_pnl": round(r.gross_pnl, 2), "total_charges": round(r.total_charges, 2),
                                 "closed_at": r.closed_at, "exit_time": r.closed_at or "",
                                 "exit_reason": r.exit_reason} for r in accounting_rows)
                pending = (await session.execute(select(PendingOrderModel).where(self._owner(PendingOrderModel, user_id)))).scalars().all()
                user_orders = [json.loads(row.payload) for row in pending]

            today_str = self._today_date()
            user_positions = []
            closed_trades = []
            for row in rows:
                if row["status"] == "ACTIVE":
                    cached = self.active_positions.get(row["id"])
                    if cached and cached.get("user_id") == user_id:
                        for key in ("current_ltp", "ltp", "live_price", "unrealized_pnl", "pnl", "quote_stale", "exit_due"):
                            if key in cached:
                                row[key] = cached[key]
                    from exit_monitor import exit_due
                    now=datetime.now(IST)
                    row['exit_due']=bool(row.get('exit_due') or exit_due(row,now,get_session_bounds(now)))
                    row["stale_prior_day"] = str(row.get("created_at", ""))[:10] < today_str
                    user_positions.append(row)
                elif row["status"] == "CLOSED":
                    closed_trades.append(row)
            closed_trades.sort(key=lambda t: t.get("closed_at") or "", reverse=True)
            used_margin = position_margin(user_positions)

            # Combined chronological list of ALL executed trades (open + completed)
            all_trades = (list(user_positions) + list(closed_trades)) if include_history else []
            if include_history:
                all_trades.sort(
                    key=lambda t: t.get("entry_time") or t.get("created_at") or "",
                    reverse=True,
                )

            unrealized_pnl = sum(p.get("unrealized_pnl", 0.0) for p in user_positions)
            realized_pnl = sum(t.get("realized_pnl", 0.0) for t in closed_trades)
            gross_realized_pnl = sum(t.get("gross_pnl", t.get("realized_pnl", 0.0)) for t in closed_trades)
            total_charges = sum(t.get("total_charges", 0.0) for t in closed_trades)
            total_pnl = round(realized_pnl + unrealized_pnl, 2)

            today_realized = sum(
                t.get("realized_pnl", 0.0)
                for t in closed_trades
                if (t.get("exit_time") or t.get("closed_at") or "").startswith(today_str)
            )
            today_pnl = round(today_realized + unrealized_pnl, 2)

            accounting = wallet_accounting(initial_capital, cash_balance, used_margin, realized_pnl, unrealized_pnl, reset_baseline)
            total_trades = len(closed_trades)
            profit_trades = [t for t in closed_trades if t.get("realized_pnl", 0.0) > 0]
            loss_trades = [t for t in closed_trades if t.get("realized_pnl", 0.0) < 0]
            winning_trades = len(profit_trades)
            losing_trades = len(loss_trades)
            win_rate = round((winning_trades / total_trades) * 100, 1) if total_trades > 0 else 0.0

            gross_profit = sum(t.get("realized_pnl", 0.0) for t in profit_trades)
            gross_loss = abs(sum(t.get("realized_pnl", 0.0) for t in loss_trades))
            profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (round(gross_profit, 2) if gross_profit > 0 else 1.0)
            avg_win = round(gross_profit / winning_trades, 2) if winning_trades > 0 else 0.0
            avg_loss = round(gross_loss / losing_trades, 2) if losing_trades > 0 else 0.0
            max_dd, max_dd_pct = compute_drawdown(closed_trades, initial_capital)

            sl_hit_count = len([t for t in closed_trades if t.get("exit_reason") == "STOP_LOSS_HIT"])
            target_hit_count = len([t for t in closed_trades if t.get("exit_reason") == "TARGET_HIT"])
            manual_exit_count = len([t for t in closed_trades if t.get("exit_reason") in ("MANUAL_EXIT", "EXIT_ALL", "AUTO_SQUAREOFF_315PM", "WALLET_RESET")])

            wallet_dict = {
                "initial_capital": initial_capital,
                "capital": round(cash_balance, 2),
                "cash_balance": round(cash_balance, 2),
                "available_margin": round(cash_balance, 2),
                "used_margin": round(used_margin, 2),
                "stored_margin": round(stored_margin, 2),
                "margin_discrepancy": round(stored_margin - used_margin, 2),
                "margin_model": "simplified_premium_reserve",
                **accounting,
                "realized_pnl": round(realized_pnl, 2),
                "gross_realized_pnl": round(gross_realized_pnl, 2),
                "total_charges": round(total_charges, 2),
                "unrealized_pnl": round(unrealized_pnl, 2),
                "total_pnl": total_pnl,
                "today_pnl": today_pnl,
            }

            return {
                "wallet": wallet_dict,
                "portfolio": wallet_dict,
                "positions": user_positions,
                "closed_positions": closed_trades if include_history else [],
                "recent_closed_positions": closed_trades[:50] if include_history else [],
                "all_trades": all_trades,
                "history_omitted": not include_history,
                "active_orders": user_orders,
                "orders": user_orders,
                "statistics": {
                    "total_trades": total_trades,
                    "total_executed_trades": len(user_positions) + total_trades,
                    "winning_trades": winning_trades,
                    "losing_trades": losing_trades,
                    "win_rate": win_rate,
                    "profit_factor": profit_factor,
                    "average_win": avg_win,
                    "average_loss": avg_loss,
                    "max_drawdown": max_dd,
                    "max_drawdown_pct": max_dd_pct,
                    "total_charges": round(total_charges, 2),
                    "open_positions_count": len(user_positions),
                    "sl_hit_count": sl_hit_count,
                    "target_hit_count": target_hit_count,
                    "manual_exit_count": manual_exit_count,
                    "pending_orders_count": len(user_orders),
                },
                "timestamp": self._now_ist(),
            }

    @staticmethod
    def entry_window_open() -> bool:
        """Intraday entries allowed Mon-Fri 09:15-15:15 IST (respecting configured holidays and special sessions)."""
        if getattr(settings, "ALLOW_OFFHOURS_TRADING", False):
            return True
        now = datetime.now(tz=IST)
        bounds = get_session_bounds(now)
        if not bounds:
            return False
        start_t, end_t = bounds
        # Stop entries 15 minutes before session close for intraday square-off
        close_dt = datetime.combine(now.date(), end_t, tzinfo=IST) - timedelta(minutes=15)
        return start_t <= now.time() < close_dt.time()

    async def place_order(
        self,
        order_req: dict[str, Any],
        user_id: Optional[int] = None,
        enforce_hours: bool = True,
        *, ai_evidence: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Place a paper trade order (Market, Limit, SL) linked to user."""
        if str(order_req.get("underlying", "")).upper().strip().startswith(("MCX", "CRUDEOIL", "CRUDE OIL")) or str(order_req.get("symbol", "")).upper().startswith(("MCX", "CRUDEOIL")):
            return {"status":"REJECTED", "reject_reason":"MCX research only; commodity execution disabled."}
        if order_req.get("replay"):
            return {"status": "REJECTED", "reject_reason": "Replay playback is available; replay trading is paused until an isolated ledger is implemented."}
        if (
            enforce_hours
            and not self.entry_window_open()
        ):
            return {
                "status": "REJECTED",
                "user_id": user_id,
                "reject_reason": (
                    "Market is closed. Intraday paper trades can be opened Mon-Fri 09:15-15:15 IST "
                    "(all positions are auto-squared-off at 15:15)."
                ),
            }
        progress = (ai_evidence or {}).get("progress")
        if progress: progress("WAITING_WALLET_LOCK")
        async with self._lock:
            from replay_engine import replay_engine
            if replay_engine.is_replaying:
                return {"status": "REJECTED", "reject_reason": "Live orders are blocked during playback."}
            uid = user_id if user_id is not None else order_req.get("user_id")
            symbol = str(order_req.get("symbol", "")).strip().upper()
            try:
                underlying = require_active_index(order_req.get("underlying", "NIFTY"))
            except ValueError as exc:
                return {"status":"REJECTED", "reject_reason":str(exc)}
            spec = get_index_spec(underlying)
            lot_size = int(order_req.get("lot_size") or spec["lot_size"])

            def _safe_float(val, default=0.0):
                if val is None:
                    return default
                try:
                    return float(val)
                except (ValueError, TypeError):
                    return default

            lots = max(1, int(order_req.get("lots") or 1))
            quantity = lots * lot_size
            side = str(order_req.get("side") or "BUY").strip().upper()  # BUY or SELL
            order_type = str(order_req.get("order_type") or "MARKET").strip().upper()  # MARKET, LIMIT, SL
            strike = _safe_float(order_req.get("strike"), 0.0)
            option_type = str(order_req.get("option_type") or "CE").strip().upper()

            price = _safe_float(order_req.get("price"), 0.0)
            trigger_price = _safe_float(order_req.get("trigger_price"), 0.0)
            current_ltp = _safe_float(order_req.get("current_ltp"), price if price > 0 else 0.0)
            stop_loss = _safe_float(order_req.get("stop_loss")) if order_req.get("stop_loss") is not None else None
            target = _safe_float(order_req.get("target")) if order_req.get("target") is not None else None

            numeric = [strike, price, trigger_price, current_ltp] + [v for v in (stop_loss, target) if v is not None]
            if (not all(math.isfinite(v) and v >= 0 for v in numeric)
                or strike <= 0 or lot_size <= 0 or side not in ("BUY", "SELL")
                or option_type not in ("CE", "PE") or order_type not in ("MARKET", "LIMIT", "SL")
                or (order_type == "MARKET" and max(price, current_ltp) <= 0)
                or (order_type == "LIMIT" and price <= 0)
                or (order_type == "SL" and trigger_price <= 0)):
                return {"status": "REJECTED", "reject_reason": "Invalid order parameters or price."}
            if side == "SELL" and (settings.CLOUD_PRODUCTION or not settings.ALLOW_SHORT_OPTIONS):
                return {"status": "REJECTED", "reject_reason": "Short option orders are disabled (ALLOW_SHORT_OPTIONS=false) because clearing margin is unavailable."}

            # Generate unique Order ID
            order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
            now_time = self._now_ist()

            order_record = {
                "order_id": order_id,
                "user_id": uid,
                "timestamp": now_time,
                "symbol": symbol or f"{underlying}{strike}{option_type}",
                "underlying": underlying,
                "strike": strike,
                "option_type": option_type,
                "lots": lots,
                "lot_size": lot_size,
                "quantity": quantity,
                "side": side,
                "order_type": order_type,
                "price": price,
                "trigger_price": trigger_price,
                "stop_loss": stop_loss,
                "target": target,
                "status": "PENDING",
                "replay": bool(order_req.get("replay")),
                "_idempotency_key":order_req.get('_idempotency_key'),
                "_fingerprint":order_req.get('_fingerprint'),
                "_execution_evidence":order_req.get('_execution_evidence'),
            }

            # Check execution
            if order_type == "MARKET":
                fill_price = current_ltp if current_ltp > 0 else price
                required_margin = round(fill_price * quantity, 2)

                if progress: progress("READING_WALLET")
                async with async_session_factory() as session:
                    port = await self._get_or_create_portfolio(session, uid)
                    cash_balance = port.cash_balance
                    from small_capital import continuous_nifty_paper
                    continuous_paper = continuous_nifty_paper(port.initial_capital, underlying, side)

                if required_margin > cash_balance and not continuous_paper:
                    order_record["status"] = "REJECTED"
                    order_record["reject_reason"] = f"Insufficient margin. Required: ₹{required_margin:.2f}, Available: ₹{cash_balance:.2f}"
                    return order_record

                return await self._execute_fill(order_record, fill_price, now_time, user_id=uid, ai_evidence=ai_evidence)
            else:
                # Add to active pending orders
                async with async_session_factory() as session:
                    await self._lock_portfolio(session, uid)
                    old=await prior_response(session,order_record.get('_idempotency_key'),order_record.get('_fingerprint'))
                    if old: return old
                    session.add(PendingOrderModel(id=order_id, user_id=uid, payload=json.dumps(order_record)))
                    remember_response(session,order_record.get('_idempotency_key'),order_record.get('_fingerprint'),order_record)
                    await session.commit()
                self.active_orders[order_id] = order_record
                await self._notify_change(uid)
                return order_record

    async def _execute_fill(
        self,
        order: dict[str, Any],
        fill_price: float,
        fill_time: str,
        user_id: Optional[int] = None,
        *, ai_evidence: Optional[dict[str, Any]] = None, require_pending: bool = False,
    ) -> dict[str, Any]:
        """Internal helper to fill order, update wallet in DB, and create persistent active trade."""
        uid = user_id if user_id is not None else order.get("user_id")
        order["user_id"] = uid

        quantity = order["quantity"]
        side = order["side"]
        if side == 'SELL' and (settings.CLOUD_PRODUCTION or not settings.ALLOW_SHORT_OPTIONS):
            return {**order,'status':'REJECTED','reject_reason':'Short options disabled pending verified margin model.'}
        if order.get('underlying') != 'NIFTY':
            return {**order,'status':'REJECTED','reject_reason':'Retired instrument: new fills disabled.'}
        fill_price = round(fill_price, 2)
        order_cost = round(fill_price * quantity, 2)

        # Create Position
        pos_id = f"POS-{uuid.uuid4().hex[:8].upper()}"
        stop_loss_val = round(float(order["stop_loss"]), 2) if order.get("stop_loss") is not None else None
        target_val = round(float(order["target"]), 2) if order.get("target") is not None else None
        if not math.isfinite(fill_price) or fill_price <= 0:
            return {**order,'status':'REJECTED','reject_reason':'Invalid fill price'}
        if side == 'BUY' and ((stop_loss_val is not None and not 0 < stop_loss_val < fill_price) or (target_val is not None and not target_val > fill_price)):
            return {**order,'status':'REJECTED','reject_reason':'Require stop below entry and target above entry.'}

        position = {
            "id": pos_id,
            "pos_id": pos_id,
            "position_id": pos_id,
            "order_id": order["order_id"],
            "user_id": uid,
            "symbol": order["symbol"],
            "underlying": order["underlying"],
            "strike": order["strike"],
            "option_type": order["option_type"],
            "side": side,
            "lots": order["lots"],
            "lot_size": order["lot_size"],
            "quantity": quantity,
            "entry_price": round(fill_price, 2),
            "exit_price": None,
            "current_ltp": round(fill_price, 2),
            "ltp": round(fill_price, 2),
            "live_price": round(fill_price, 2),
            "unrealized_pnl": 0.0,
            "pnl": 0.0,
            "realized_pnl": 0.0,
            "gross_pnl": 0.0,
            "total_charges": 0.0,
            "status": "ACTIVE",
            "trade_status": "OPEN",
            "stop_loss": stop_loss_val,
            "target": target_val,
            "exit_reason": None,
            "entry_time": fill_time,
            "created_at": fill_time,
            "exit_time": "",
            "closed_at": None,
            "pnl_pct": 0.0,
        }

        # Update wallet cash & used margin in DB
        progress = (ai_evidence or {}).get("progress")
        if progress: progress("LOCK_PORTFOLIO")
        async with async_session_factory() as session:
            port = await self._lock_portfolio(session, uid)
            if progress: progress("RISK_AND_DUPLICATE_CHECKS")
            if not require_pending:
                old=await prior_response(session,order.get('_idempotency_key'),order.get('_fingerprint'))
                if old: return old
            # The fresh ₹5,000 main wallet uses the prior isolated strategy's
            # tighter capital caps; all existing execution guards still apply.
            from small_capital import CAPITAL, main_wallet_entry_rejection, continuous_nifty_paper
            continuous_paper = continuous_nifty_paper(port.initial_capital, order["underlying"], side)
            reason = None
            if port.initial_capital == CAPITAL:
                from sqlalchemy import or_, func
                now = datetime.now(IST)
                cutoff=(now.date()-timedelta(days=1)).isoformat()
                existing=(await session.scalars(select(PaperTradeModel).where(
                    self._owner(PaperTradeModel,uid),
                    or_(PaperTradeModel.status=='ACTIVE',
                        func.substr(PaperTradeModel.created_at,1,10)>=cutoff,
                        func.substr(PaperTradeModel.closed_at,1,10)>=cutoff)))).all()
                reason=main_wallet_entry_rejection(order=order,fill_price=fill_price,cash=port.cash_balance,
                    existing_rows=existing,now=now,fee_fn=lambda b,s: calculate_trade_charges(b,s,underlying=order['underlying'])['total_charges'],continuous_paper=continuous_paper)
            if not reason and settings.CLOUD_PRODUCTION and not (ai_evidence and ai_evidence.get('auto_executed')):
                from adaptive_store import guard_manual_fill
                reason = await guard_manual_fill(session, uid, {**order, 'fill_price': fill_price},continuous_paper=continuous_paper)
            if reason:
                rejected = {**order, 'status':'REJECTED', 'reject_reason':reason}
                if require_pending:
                    pending = await session.get(PendingOrderModel, order['order_id'])
                    if pending is not None and pending.user_id == uid:
                        await session.delete(pending)
                        await finish_pending(session, order, rejected)
                        await session.commit()
                return rejected
            if ai_evidence:
                from adaptive_store import guard_auto_fill
                from adaptive_memory import trend_rejection
                reason = None
                if uid is None:
                    reason = "AI fills require a signed-in account."
                elif await session.get(AITradeEvidenceModel, ai_evidence["debate_id"]):
                    reason = "This debate verdict already has a durable fill."
                elif ai_evidence.get("auto_executed"):
                    if not self.entry_window_open():
                        return {**order, "status": "REJECTED", "reject_reason": "Market entry window closed before fill."}
                    snap = ai_evidence["snapshot"]
                    from quant_engine import NIFTY_JUDGE_PAPER_POLICY, validate_paper_judge
                    nifty_policy = order["underlying"]=="NIFTY" and snap.get("quant_policy")==NIFTY_JUDGE_PAPER_POLICY
                    if nifty_policy:
                        # Internal server-generated proof; never infer new policy
                        # for old persisted/legacy evidence.
                        if snap.get("symbol")!="NIFTY" or snap.get("quant_version")!="quant-v1" or snap.get("all_agents_gemini") is not True:
                            return {**order,"status":"REJECTED","reject_reason":"NIFTY paper Judge-policy proof missing."}
                        readiness=validate_paper_judge(snap,"BUY "+order["option_type"],ai_evidence.get("confidence"))
                        if not readiness["eligible"]:
                            return {**order,"status":"REJECTED","reject_reason":"NIFTY paper data validation: "+" ".join(readiness["reasons"])}
                    if not nifty_policy:
                        reason = trend_rejection(snap, order["option_type"], settings.AUTO_TREND_THRESHOLD_PCT)
                    if not reason:
                        reason = await guard_auto_fill(session, uid, {**order, "fill_price":fill_price, "confidence":ai_evidence.get("confidence")}, nifty_judge_policy=nifty_policy, continuous_paper=continuous_paper)
                if reason:
                    return {**order, "status": "REJECTED", "reject_reason": reason}
            # BUY pays the premium; SELL blocks the same amount as margin. Both are released on
            # exit together with the realised P&L, so the wallet always reconciles.
            pending = await session.get(PendingOrderModel, order["order_id"])
            if require_pending and (pending is None or pending.user_id != uid):
                return {**order, "status": "REJECTED", "reject_reason": "Pending order already filled or cancelled."}
            # Database/lock waits may invalidate a previously fresh quote or cross a
            # candle boundary. Recheck after all awaited reads, before mutation.
            fresh_required = bool(ai_evidence and ai_evidence.get("auto_executed") and ai_evidence["snapshot"].get("quant_version") == "quant-v1")
            def freshness_rejection(fill_now):
                if not self.entry_window_open():
                    return {**order, "status":"REJECTED", "reject_reason":"Market entry window closed before fill."}
                # The scheduler's cutoff is 30 minutes before close, stricter
                # than manual entry. Recheck it after the database wait, too.
                if not settings.ALLOW_OFFHOURS_TRADING and order.get("underlying")=="NIFTY":
                    span=get_session_bounds(fill_now)
                    if not span or fill_now>=datetime.combine(fill_now.date(),span[1],IST)-timedelta(minutes=30):
                        return {**order,"status":"REJECTED","reject_reason":"Session automatic-entry cutoff reached before fill."}
                from quant_engine import fill_freshness_errors
                evidence_snapshot = ai_evidence["snapshot"]
                stale = fill_freshness_errors(evidence_snapshot, fill_now, get_session_bounds)
                if stale:
                    logger.warning("AUTO_FILL_FRESHNESS_REJECTED debate=%s %s", ai_evidence["debate_id"], "; ".join(stale))
                    return {**order, "status":"REJECTED",
                            "reject_code":"FILL_FRESHNESS_EXPIRED" if (evidence_snapshot.get("execution_validation") or {}).get("eligible") else "FILL_EVIDENCE_INVALID",
                            "reject_reason":"Execution data expired before database fill: " + "; ".join(stale)}
                if verdict_time := ai_evidence.get("verdict_timestamp"):
                    original = parse_time(verdict_time)
                    if not original or not 0 <= (fill_now-original).total_seconds() <= settings.QUANT_MAX_VERDICT_AGE_SECONDS:
                        return {**order, "status":"REJECTED", "reject_reason":"AI verdict expired before database fill."}
                return None
            if fresh_required:
                if progress: progress("PRE_WRITE_FRESHNESS")
                fill_now = datetime.now(IST)
                if rejection := freshness_rejection(fill_now):
                    return rejection
                fill_time = fill_now.strftime("%Y-%m-%d %H:%M:%S")
                position["entry_time"] = position["created_at"] = fill_time
            if pending is not None:
                await session.delete(pending)
            if not math.isfinite(fill_price) or fill_price <= 0 or (order_cost > port.cash_balance and not continuous_paper):
                order["status"] = "REJECTED"
                order["reject_reason"] = "Invalid fill price or insufficient available balance."
                if require_pending:
                    await finish_pending(session,order,order)
                await session.commit()
                await self._notify_change(uid)
                return order
            if progress: progress("STAGING_WALLET_TRADE_EVIDENCE")
            before = port.cash_balance
            port.cash_balance = round(port.cash_balance - order_cost, 2)
            port.updated_at = fill_time
            entry_extra = {}
            manual_ev = order.get('_execution_evidence')
            ev = ((ai_evidence or {}).get("snapshot") or {}).get("execution_validation") if ai_evidence else None
            if isinstance(manual_ev, dict):
                entry_extra['execution_evidence'] = {**manual_ev, 'fill_price': round(fill_price, 2), 'charges_counted_once': True}
            elif isinstance(ev, dict):
                from order_integrity import compact_execution_evidence
                entry_extra['execution_evidence'] = compact_execution_evidence(
                    symbol=order['symbol'],
                    underlying=order['underlying'],
                    expiry=ev.get('expiry'),
                    strike=order['strike'],
                    option_type=order['option_type'],
                    side=side,
                    quantity=quantity,
                    lots=order['lots'],
                    lot_size=order['lot_size'],
                    exchange_quote_timestamp=ev.get('quote_exchange_timestamp'),
                    receipt_timestamp=ev.get('receipt_timestamp'),
                    quote_transport=ev.get('quote_transport'),
                    bid=ev.get('bid'),
                    ask=ev.get('ask'),
                    depth=ev.get('depth_top'),
                    decision_price=ev.get('decision_price'),
                    fill_price=fill_price,
                    base_side_price=ev.get('base_side_price') if ev.get('base_side_price') is not None else (ev.get('ask') if side == 'BUY' else ev.get('bid')),
                    slippage_per_unit=ev.get('slippage_per_unit'),
                    charges_counted_once=True,
                )
            wallet_event(session,pos_id,'ENTRY',uid,before,port.cash_balance,fill_time,
                         symbol=order['symbol'],quantity=quantity,entry_price=fill_price,reserved_premium=order_cost,**entry_extra)

            # Record active trade in SQLite DB
            db_trade = PaperTradeModel(
                id=pos_id,
                user_id=uid,
                symbol=order["symbol"],
                underlying=order["underlying"],
                strike=order["strike"],
                option_type=order["option_type"],
                side=side,
                lots=order["lots"],
                quantity=quantity,
                entry_price=round(fill_price, 2),
                current_ltp=round(fill_price, 2),
                pnl=0.0,
                gross_pnl=0.0,
                realized_pnl=0.0,
                total_charges=0.0,
                status="ACTIVE",
                stop_loss=stop_loss_val,
                target=target_val,
                pnl_pct=0.0,
                created_at=fill_time,
            )
            session.add(db_trade)
            port.margin_used = await self._active_margin(session, uid)
            if ai_evidence:
                await session.flush()
                session.add(AITradeEvidenceModel(
                    debate_id=ai_evidence["debate_id"], position_id=pos_id, user_id=uid,
                    auto_executed=int(bool(ai_evidence.get("auto_executed"))),
                    snapshot=json.dumps(ai_evidence["snapshot"]), confidence=ai_evidence["confidence"],
                    created_at=fill_time,
                ))
            completed={**order,'status':'EXECUTED','filled_price':round(fill_price,2),'filled_time':fill_time,'position_id':pos_id}
            if require_pending:
                await finish_pending(session,order,completed)
            else:
                remember_response(session,order.get('_idempotency_key'),order.get('_fingerprint'),completed)
            # Staging the trade/AI evidence and re-reading active margin itself
            # involve DB awaits. Flush the complete transaction, then make the
            # final freshness check immediately before commit. A stale staged
            # trade is rolled back; it never enters the wallet or memory.
            if fresh_required:
                await session.flush()
                if progress: progress("FINAL_FRESHNESS")
                if rejection := freshness_rejection(datetime.now(IST)):
                    await session.rollback()
                    return rejection
            if progress: progress("COMMITTING_FILL")
            if fresh_required:
                # Once the freshness-checked transaction starts committing,
                # cancellation must drain it under the wallet lock. The DB
                # driver/pool timeouts bound this already-started operation.
                commit_task=asyncio.create_task(session.commit())
                try:
                    await asyncio.shield(commit_task)
                except asyncio.CancelledError:
                    while not commit_task.done():
                        try: await asyncio.shield(commit_task)
                        except asyncio.CancelledError: continue
                        except Exception: break
                    if not commit_task.cancelled() and commit_task.exception() is None:
                        self.active_positions[pos_id]=position
                        order.update(completed)
                        if progress: progress("COMMITTED_FILL")
                    else:
                        logger.warning("Paper fill commit outcome uncertain for %s",ai_evidence["debate_id"])
                    raise
            else:
                await session.commit()
            # Publish confirmed state before async session cleanup can be
            # interrupted after commitment.
            self.active_positions[pos_id]=position
            order.update(completed)
            if progress: progress("COMMITTED_FILL")

        await self._notify_change(uid)
        logger.info(
            "Order %s filled: %s %d qty %s @ ₹%.2f (user_id=%s)",
            order["order_id"], side, quantity, order["symbol"], fill_price, uid,
        )
        return order

    async def cancel_order(self, order_id: str, user_id: Optional[int] = None) -> dict[str, Any]:
        """Cancel a pending paper trade order."""
        async with self._lock:
            if order_id in self.active_orders:
                order = self.active_orders[order_id]
                if order.get("user_id") != user_id:
                    return {"status": "ERROR", "message": f"Order {order_id} not found or already filled."}
                async with async_session_factory() as session:
                    await self._lock_portfolio(session, user_id)
                    row = await session.get(PendingOrderModel, order_id)
                    if row is None or row.user_id != user_id:
                        self.active_orders.pop(order_id, None)
                        return {"status": "ERROR", "message": "Order no longer pending."}
                    await session.delete(row)
                    order["status"] = "CANCELLED"
                    order["cancelled_time"] = self._now_ist()
                    await finish_pending(session,order,order)
                    await session.commit()
                self.active_orders.pop(order_id)
                order["status"] = "CANCELLED"
                order["cancelled_time"] = self._now_ist()
                await self._notify_change(user_id)
                logger.info("Order %s cancelled.", order_id)
                return {"status": "SUCCESS", "order": order}
            return {"status": "ERROR", "message": f"Order {order_id} not found or already filled."}

    async def exit_all_positions(
        self, reason: str = "EXIT_ALL", user_id: Optional[int] = None, system: bool = False
    ) -> list[dict[str, Any]]:
        """Close all of ONE account's positions (guest = its own account), or every account's
        when called by the system itself (system=True, e.g. the 15:15 auto square-off)."""
        results = []
        targets = [
            (pid, pos.get("user_id")) for pid, pos in list(self.active_positions.items())
            if system or pos.get("user_id") == user_id
        ]
        for pid, owner in targets:
            res = await self.exit_position(pid, reason=reason, user_id=owner, system=system)
            results.append(res)
        return results

    async def exit_position(
        self,
        pos_id: str,
        exit_price: Optional[float] = None,
        reason: str = "MANUAL_EXIT",
        user_id: Optional[int] = None,
        system: bool = False,
        *,
        exit_evidence: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Close an active paper trade position and persist trade outcome to DB.

        Only the owning account can close it (guest positions belong to the guest account);
        system=True is for the engine's own exits (e.g. auto square-off).
        """
        async with self._lock:
            return await self._settle_position(pos_id, exit_price, reason, user_id, system, exit_evidence=exit_evidence)

    async def _settle_position(self, pos_id, exit_price, reason, user_id, system=False, *, exit_evidence: Optional[dict[str, Any]] = None):
        """One settlement path for all exits; caller holds the process lock."""
        not_found = {"status": "ERROR", "message": f"Position {pos_id} not found or already closed."}
        cached = self.active_positions.get(pos_id)
        if cached and not system and cached.get("user_id") != user_id:
            return not_found
        async with async_session_factory() as session:
            # Resolve owner before locking; re-read status after the wallet lock.
            uid = cached.get("user_id") if cached else user_id
            if system and cached is None:
                row = await session.get(PaperTradeModel, pos_id)
                if row is None:
                    return not_found
                uid = row.user_id
            port = await self._lock_portfolio(session, uid)
            trade = (await session.execute(select(PaperTradeModel).where(
                PaperTradeModel.id == pos_id, self._owner(PaperTradeModel, uid),
                PaperTradeModel.status == "ACTIVE").execution_options(populate_existing=True))).scalars().first()
            if trade is None:
                if cached and cached.get("user_id") == uid:
                    self.active_positions.pop(pos_id, None)
                return not_found
            # A durable earlier trigger takes precedence over later sampled triggers.
            from exit_monitor import PREFIX
            intent=await session.get(AppKVModel,PREFIX+pos_id)
            if intent:
                data=json.loads(intent.value)
                if data.get('state')=='EXIT_DUE':
                    reason=data['reason'] if data['reason']!='SESSION_EXIT_DUE' else 'AUTO_SQUAREOFF_315PM'
            price = exit_price
            if price is None or not math.isfinite(price) or price <= 0 or round(price, 2) <= 0:
                return {"status": "ERROR", "message": "Invalid exit price."}
            exit_p = round(price, 2)
            entry = trade.entry_price
            quantity = trade.quantity
            premium = round(entry * quantity, 2)
            exit_turnover = round(exit_p * quantity, 2)
            buy, sell = (premium, exit_turnover) if trade.side == "BUY" else (exit_turnover, premium)
            gross = round(sell - buy, 2)
            charges = calculate_trade_charges(buy, sell, underlying=trade.underlying)
            realized = round(gross - charges["total_charges"], 2)
            now = self._now_ist()
            trade.status = "CLOSED"
            trade.exit_price = trade.current_ltp = exit_p
            trade.gross_pnl = gross
            trade.realized_pnl = trade.pnl = realized
            trade.total_charges = charges["total_charges"]
            trade.closed_at = now
            trade.exit_reason = reason
            trade.pnl_pct = round(realized / premium * 100, 2) if premium else 0.0
            before=port.cash_balance
            port.cash_balance = round(port.cash_balance + premium + realized, 2)
            exit_extra = {'charges_counted_once': True}
            if intent and data.get('state')=='EXIT_DUE':
                exit_extra['trigger_price'] = data.get('observed_price')
                exit_extra['trigger_timestamp'] = data.get('observed_at')
            if isinstance(exit_evidence, dict):
                exit_extra['exit_evidence'] = {
                    **exit_evidence,
                    'fill_price': exit_p,
                    'trigger_price': exit_extra.get('trigger_price', exit_evidence.get('trigger_price')),
                    'trigger_timestamp': exit_extra.get('trigger_timestamp', exit_evidence.get('trigger_timestamp')),
                    'charges_counted_once': True,
                }
            wallet_event(session,pos_id,'EXIT',uid,before,port.cash_balance,now,
                         symbol=trade.symbol,quantity=quantity,exit_price=exit_p,charges=charges,
                         realized_pnl=realized,released_premium=premium,reason=reason,**exit_extra)
            if intent and data.get('state')=='EXIT_DUE':
                data.update(state='SETTLED',settled_at=now,exit_price=exit_p)
                intent.value=json.dumps(data,allow_nan=False)
            port.margin_used = await self._active_margin(session, uid)
            port.updated_at = now
            record = trade.to_dict()
            record["charges"] = charges
            await session.commit()
        self.active_positions.pop(pos_id, None)
        await self._notify_change(uid)
        return {"status": "SUCCESS", "message": f"Position {pos_id} exited @ ₹{exit_p:.2f}",
                "realized_pnl": realized, "gross_pnl": gross, "charges": charges,
                "exit_price": exit_p, "trade": record}

    async def check_intraday_squareoff(
        self, current_time_str: Optional[str] = None, only_user: Optional[int] = None,
        *, fresh_quotes: Optional[dict[str, float]] = None
    ) -> list[dict[str, Any]]:
        """Auto square off intraday MIS positions at 15:15 IST."""
        if not self.active_positions:
            return []
        if getattr(settings, "ALLOW_OFFHOURS_TRADING", False) and not current_time_str:
            return []  # testing mode: no automatic square-off
        t_check = current_time_str
        if not t_check:
            now_dt = datetime.now(tz=IST)
            t_check = now_dt.strftime("%H:%M:%S")
        now = datetime.now(IST)
        bounds = get_session_bounds(now)
        cutoff = (datetime.combine(now.date(), bounds[1], tzinfo=IST)-timedelta(minutes=15)).strftime('%H:%M:%S') if bounds else None
        if current_time_str is not None:
            # Playback is not allowed to settle a live wallet.
            return []
        if not bounds or now.time() < bounds[0] or now.time() >= bounds[1]:
            return []
        if t_check >= cutoff or any((entered := parse_time(p.get('created_at') or p.get('entry_time'))) and entered.date() < now.date() for p in self.active_positions.values()):
            logger.info("Auto-squareoff triggered at %s for %d active positions", t_check, len(self.active_positions))
            # Never settle a live position using a restored entry price or stale cache.
            results = []
            for pid, pos in list(self.active_positions.items()):
                if only_user is not None and pos.get('user_id') != only_user: continue
                entered = parse_time(pos.get('created_at') or pos.get('entry_time'))
                if t_check < cutoff and not (entered and entered.date() < now.date()): continue
                price = (fresh_quotes or {}).get(pid)
                if price is None and not settings.CLOUD_PRODUCTION:
                    price = (fresh_quotes or {}).get(pos["symbol"])
                if price is None or not math.isfinite(price) or price <= 0:
                    logger.warning("Square-off deferred for %s: current quote unavailable", pid)
                    continue
                results.append(await self.exit_position(pid, exit_price=price,
                    reason="AUTO_SQUAREOFF_315PM", user_id=pos.get("user_id"), system=True))
            return results
        return []

    async def update_sl(
        self,
        pos_id: str,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        user_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Modify stop loss and/or target for an active position."""
        async with self._lock:
            if pos_id not in self.active_positions:
                return {"status": "ERROR", "message": f"Position {pos_id} not found."}

            pos = self.active_positions[pos_id]
            if pos.get("user_id") != user_id:
                return {"status": "ERROR", "message": f"Position {pos_id} not found."}

            if any(v is not None and (not math.isfinite(v) or v < 0) for v in (stop_loss, target)):
                return {"status": "ERROR", "message": "Invalid stop loss or target."}
            async with async_session_factory() as session:
                await self._lock_portfolio(session, user_id)
                db_trade = await session.get(PaperTradeModel, pos_id)
                if db_trade is None or db_trade.user_id != user_id or db_trade.status != "ACTIVE":
                    return {"status": "ERROR", "message": "Position no longer active."}
                if settings.CLOUD_PRODUCTION:
                    if db_trade.side != 'BUY':
                        return {'status':'ERROR','message':'Legacy short exposure: exit only.'}
                    if stop_loss is not None and (stop_loss <= 0 or (db_trade.stop_loss is not None and stop_loss < db_trade.stop_loss)):
                        return {'status':'ERROR','message':'Cannot remove or widen an existing protective stop.'}
                    new_stop=stop_loss if stop_loss is not None else db_trade.stop_loss
                    new_target=target if target is not None else db_trade.target
                    if new_target is not None and (new_target<=db_trade.entry_price or (new_stop is not None and new_target<=new_stop)):
                        return {'status':'ERROR','message':'Target must exceed entry and stop.'}
                if stop_loss is not None:
                    db_trade.stop_loss = round(stop_loss, 2)
                if target is not None:
                    db_trade.target = round(target, 2)
                await session.commit()
            if stop_loss is not None:
                pos["stop_loss"] = round(stop_loss, 2)
            if target is not None:
                pos["target"] = round(target, 2)

            await self._notify_change(user_id)
            return {"status": "SUCCESS", "position": pos}

    async def reset_portfolio(self, initial_capital: float = 1000000.0, user_id: Optional[int] = None) -> dict[str, Any]:
        """Reset virtual paper trading wallet back to initial virtual funds in DB."""
        async with self._lock:
            # Clear active positions in memory for this user
            pids_to_remove = [
                pid for pid, pos in self.active_positions.items()
                if pos.get("user_id") == user_id
            ]

            # Clear active orders in memory for this user
            oids_to_remove = [
                oid for oid, ord_rec in self.active_orders.items()
                if ord_rec.get("user_id") == user_id
            ]

            # Update portfolio in SQLite DB
            async with async_session_factory() as session:
                port = await self._lock_portfolio(session, user_id)
                port.initial_capital = initial_capital
                port.cash_balance = initial_capital
                port.margin_used = 0.0
                port.updated_at = self._now_ist()

                order_owner = PendingOrderModel.user_id.is_(None) if user_id is None else PendingOrderModel.user_id == user_id
                pending = (await session.execute(select(PendingOrderModel).where(order_owner))).scalars().all()
                for row in pending:
                    await session.delete(row)
                # Close this account's still-open DB positions too, or they would be restored
                # (and re-tracked) the next time the server restarts.
                owner = PaperTradeModel.user_id.is_(None) if user_id is None else PaperTradeModel.user_id == user_id
                stale = (await session.execute(
                    select(PaperTradeModel).where(PaperTradeModel.status == "ACTIVE", owner)
                )).scalars().all()
                for t in stale:
                    t.status = "CLOSED"
                    t.exit_reason = "WALLET_RESET"
                    t.exit_price = t.entry_price
                    t.current_ltp = t.entry_price
                    t.gross_pnl = t.realized_pnl = t.pnl = t.total_charges = t.pnl_pct = 0.0
                    t.closed_at = self._now_ist()
                await session.flush()
                # Keep the historic ledger but exclude pre-reset realized P&L from the new cycle.
                from sqlalchemy import func
                baseline = (await session.execute(select(func.coalesce(func.sum(PaperTradeModel.realized_pnl), 0.0)).where(owner, PaperTradeModel.status == "CLOSED"))).scalar_one()
                key = f"wallet-reset-baseline:{port.id}"
                record = await session.get(AppKVModel, key)
                if record is None:
                    session.add(AppKVModel(key=key, value=str(float(baseline))))
                else:
                    record.value = str(float(baseline))
                await session.commit()

            for pid in pids_to_remove:
                self.active_positions.pop(pid, None)
            for oid in oids_to_remove:
                self.active_orders.pop(oid, None)
            logger.info("Paper trading wallet reset to ₹%.2f (user_id=%s)", initial_capital, user_id)
            await self._notify_change(user_id)
            return {
                "status": "SUCCESS",
                "message": f"Portfolio reset to ₹{initial_capital:,.2f}",
                "wallet": {
                    "initial_capital": initial_capital,
                    "cash_balance": initial_capital,
                    "available_margin": initial_capital,
                    "used_margin": 0.0,
                },
            }

    async def get_history(
        self,
        user_id: Optional[int] = None,
        *,
        limit: Optional[int] = None,
        offset: int = 0,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        status_filter: Optional[str] = None,
        underlying: Optional[str] = None,
        search: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return closed trades journal, pushing safe filters/paging into SQL.

        Legacy rows may carry explicit UTC offsets rather than naive IST timestamps.
        For a date-filtered query, bound the SQL candidate range generously, then
        apply the existing exact IST conversion before pagination. Unfiltered
        history requests and status/search filters page directly in the database.
        """
        q = (search or "").strip().lower()
        st = (status_filter or "").strip().upper()
        async with async_session_factory() as session:
            stmt = select(PaperTradeModel).where(
                PaperTradeModel.status == "CLOSED",
                self._owner(PaperTradeModel, user_id),
            )
            if underlying:
                stmt = stmt.where(PaperTradeModel.underlying == normalize_index_symbol(underlying))
            if st in ("STOP_LOSS_HIT", "TARGET_HIT"):
                stmt = stmt.where(PaperTradeModel.exit_reason == st)
            elif st == "CLOSED":
                stmt = stmt.where(or_(PaperTradeModel.exit_reason.is_(None),
                    PaperTradeModel.exit_reason.not_in(("STOP_LOSS_HIT", "TARGET_HIT"))))
            elif st and st != "ALL":
                return []
            # Filter symbol/strike candidates in SQL. Keep exact legacy float
            # formatting checks in Python (Postgres may omit a whole float's .0).
            if q:
                strike_text = cast(PaperTradeModel.strike, String)
                stmt = stmt.where(or_(func.lower(PaperTradeModel.symbol).contains(q, autoescape=True),
                    strike_text.contains(q, autoescape=True),
                    (strike_text + '.0').contains(q, autoescape=True)))
            # Restrict candidate date range without dropping offset timestamps.
            for value, is_start in ((from_date, True), (to_date, False)):
                if value:
                    try:
                        day = datetime.fromisoformat(value[:10]).date()
                    except ValueError:
                        continue
                    bound = (day + timedelta(days=-2 if is_start else 2)).isoformat()
                    date_prefix = func.substr(PaperTradeModel.closed_at, 1, 10)
                    stmt = stmt.where(date_prefix >= bound if is_start else date_prefix <= bound)
            stmt = stmt.order_by(PaperTradeModel.closed_at.desc(), PaperTradeModel.id.desc())
            needs_exact_filter = bool(from_date or to_date or q)
            if not needs_exact_filter:
                if offset > 0:
                    stmt = stmt.offset(offset)
                if limit is not None and limit >= 0:
                    stmt = stmt.limit(limit)
            res = await session.execute(stmt)
            items = [t.to_dict() for t in res.scalars().all()]

        if needs_exact_filter:
            filtered = []
            for t in items:
                dt = self._ist_date_str(t.get("closed_at") or t.get("exit_time") or "")
                if from_date and (not dt or dt < from_date[:10]):
                    continue
                if to_date and (not dt or dt > to_date[:10]):
                    continue
                if q and q not in (t.get("symbol") or "").lower() and q not in str(t.get("strike") or ""):
                    continue
                filtered.append(t)
            items = filtered[offset:] if offset > 0 else filtered
            if limit is not None and limit >= 0:
                items = items[:limit]
        return items

    @staticmethod
    def _ist_date_str(value: Any) -> str:
        parsed = parse_time(value)
        if parsed is not None:
            return parsed.date().isoformat()
        return str(value or "")[:10]

    async def get_pnl_calendar(self, user_id: Optional[int] = None) -> list[dict[str, Any]]:
        """Generate calendar heatmap data grouped by IST closing date from persistent DB."""
        trades = await self.get_history(user_id=user_id)
        daily_stats: dict[str, dict[str, Any]] = {}
        for t in trades:
            if t.get("exit_reason") == "REPLAY_STOPPED":
                continue
            exit_time = t.get("closed_at") or t.get("exit_time") or ""
            date_key = self._ist_date_str(exit_time)
            if not date_key:
                continue
            if date_key not in daily_stats:
                daily_stats[date_key] = {
                    "date": date_key,
                    "pnl": 0.0,
                    "trades_count": 0,
                    "wins": 0,
                    "losses": 0,
                }
            pnl = t.get("realized_pnl", 0.0)
            daily_stats[date_key]["pnl"] += pnl
            daily_stats[date_key]["trades_count"] += 1
            if pnl > 0:
                daily_stats[date_key]["wins"] += 1
            elif pnl < 0:
                daily_stats[date_key]["losses"] += 1

        calendar_data = []
        for d_key, data in sorted(daily_stats.items()):
            data["pnl"] = round(data["pnl"], 2)
            calendar_data.append(data)
        return calendar_data

    async def get_all_trades(self, user_id: Optional[int] = None) -> list[dict[str, Any]]:
        """Return all trades (open active positions and closed history) for user or guest."""
        state = await self.get_state(user_id)
        all_t = state["all_trades"]
        return all_t

    async def get_daily_trades(
        self, date_str: Optional[str] = None, user_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Return all trades executed on or closed on date_str (default today YYYY-MM-DD)."""
        target_date = (date_str or self._today_date())[:10]
        all_t = await self.get_all_trades(user_id=user_id)
        daily = []
        for t in all_t:
            created = self._ist_date_str(t.get("created_at") or t.get("entry_time") or "")
            closed = self._ist_date_str(t.get("closed_at") or t.get("exit_time") or "")
            if closed == target_date:
                daily.append(t)
            elif created == target_date:
                if closed and closed > target_date:
                    # Earlier reports must not use a later closing outcome or price.
                    t = dict(t, status="ACTIVE", trade_status="OPEN", pnl_pct=0.0, closed_at=None, exit_time=None,
                             exit_price=None, exit_reason=None, gross_pnl=0.0,
                             realized_pnl=0.0, total_charges=0.0, unrealized_pnl=0.0,
                             pnl=0.0, current_ltp=t.get("entry_price"), ltp=t.get("entry_price"),
                             live_price=t.get("entry_price"))
                daily.append(t)
        return daily

    @staticmethod
    def _queue_price_exit(exits, pos_id, pos, ltp):
        """Preserve the same immediate SL-before-target rules for a fresh price."""
        side = pos["side"]
        sl = pos.get("stop_loss")
        if sl is not None and sl > 0 and ((side == "BUY" and ltp <= sl) or (side == "SELL" and ltp >= sl)):
            exits.append((pos_id, round(ltp, 2), "STOP_LOSS_HIT", pos.get("user_id")))
            return
        tgt = pos.get("target")
        if tgt is not None and tgt > 0 and ((side == "BUY" and ltp >= tgt) or (side == "SELL" and ltp <= tgt)):
            exits.append((pos_id, round(ltp, 2), "TARGET_HIT", pos.get("user_id")))

    async def update_market_prices(self, quotes: dict[str, float], *, replay_owner: Optional[int] = None, replay: bool = False) -> None:
        """Update active positions MTM and execute pending SL / Target triggers."""
        async with self._lock:
            if not self.active_positions and not self.active_orders:
                return

            exited_positions: list[tuple[str, float, str, Optional[int]]] = []
            now_time = self._now_ist()

            # Resolve executable quotes first, then synchronize one batch per account.
            # SL/target values are read fresh on every valid tick, as before; no
            # trigger or quote-source rules change. One transaction per account
            # replaces one row lock and connection acquisition per position.
            live_updates: dict[Optional[int], list[tuple[str, dict, float]]] = {}
            # 1. Update Positions MTM and check SL/Target
            for pos_id, pos in list(self.active_positions.items()):
                if replay and (replay_owner is None or pos.get("user_id") != replay_owner):
                    continue
                sym = pos["symbol"]
                ltp = quotes.get(pos_id)
                if ltp is None and (replay or not settings.CLOUD_PRODUCTION):
                    ltp = quotes.get(sym)
                if ltp is None and (replay or not settings.CLOUD_PRODUCTION):
                    alt_key = f"{pos['underlying']}{int(pos['strike'])}{pos['option_type']}"
                    if replay or sym == alt_key:
                        ltp = quotes.get(alt_key)

                if ltp is not None and math.isfinite(ltp) and ltp > 0:
                    pos["quote_stale"] = False
                    pos["current_ltp"] = round(ltp, 2)
                    pos["ltp"] = round(ltp, 2)
                    pos["live_price"] = round(ltp, 2)
                    side = pos["side"]
                    qty = pos["quantity"]

                    if side == "BUY":
                        unrealized = round((ltp - pos["entry_price"]) * qty, 2)
                    else:
                        unrealized = round((pos["entry_price"] - ltp) * qty, 2)
                    pos["unrealized_pnl"] = unrealized
                    pos["pnl"] = unrealized

                    if not replay:
                        live_updates.setdefault(pos.get("user_id"), []).append((pos_id, pos, ltp))
                    else:
                        self._queue_price_exit(exited_positions, pos_id, pos, ltp)
                elif not replay:
                    pos["quote_stale"] = True

            for uid, updates in live_updates.items():
                async with async_session_factory() as session:
                    await self._lock_portfolio(session, uid)
                    records = (await session.execute(select(PaperTradeModel).where(
                        PaperTradeModel.id.in_([pos_id for pos_id, _, _ in updates]),
                        self._owner(PaperTradeModel, uid),
                        PaperTradeModel.status == "ACTIVE").execution_options(populate_existing=True))).scalars().all()
                    rows = {row.id: row for row in records}
                    for pos_id, pos, ltp in updates:
                        row = rows.get(pos_id)
                        if row is None:
                            self.active_positions.pop(pos_id, None)
                            continue
                        pos["stop_loss"] = round(row.stop_loss, 2) if row.stop_loss is not None else None
                        pos["target"] = round(row.target, 2) if row.target is not None else None
                        if row.current_ltp != pos["current_ltp"]:
                            row.current_ltp = pos["current_ltp"]
                            row.pnl = pos["unrealized_pnl"]
                        self._queue_price_exit(exited_positions, pos_id, pos, ltp)
                    await session.commit()

            # Use the same transactional settlement for SL, target and manual exits.
            for pos_id, exit_p, reason, uid in exited_positions:
                await self._settle_position(pos_id, exit_p, reason, uid)

            # 2. Check Pending Limit / Stop-Loss orders
            executed_orders: list[tuple[str, float]] = []
            for order_id, order in list(self.active_orders.items()):
                if replay and (replay_owner is None or order.get("user_id") != replay_owner):
                    continue
                if not replay and (order.get("replay") or not str(order.get("timestamp", "")).startswith(self._today_date())):
                    async with async_session_factory() as session:
                        await self._lock_portfolio(session, order.get("user_id"))
                        row = await session.get(PendingOrderModel, order_id)
                        if row is not None:
                            await session.delete(row)
                            await finish_pending(session,order,{**order,'status':'EXPIRED','expired_time':self._now_ist()})
                            await session.commit()
                    self.active_orders.pop(order_id, None)
                    await self._notify_change(order.get("user_id"))
                    continue
                if not replay and (not self.entry_window_open() or order.get('underlying') != 'NIFTY' or (order.get('side')=='SELL' and (settings.CLOUD_PRODUCTION or not settings.ALLOW_SHORT_OPTIONS))):
                    continue
                sym = order["symbol"]
                ltp = quotes.get(order_id)
                if ltp is None and (replay or not settings.CLOUD_PRODUCTION):
                    ltp = quotes.get(sym)
                if ltp is None and (replay or not settings.CLOUD_PRODUCTION):
                    alt_key = f"{order['underlying']}{int(order['strike'])}{order['option_type']}"
                    if replay or sym == alt_key:
                        ltp = quotes.get(alt_key)

                if ltp is not None and math.isfinite(ltp) and ltp > 0:
                    order_type = order["order_type"]
                    side = order["side"]
                    limit_p = order["price"]
                    trig_p = order["trigger_price"]

                    should_fill = False
                    fill_p = ltp

                    if order_type == "LIMIT":
                        if side == "BUY" and ltp <= limit_p:
                            should_fill = True
                            fill_p = ltp
                        elif side == "SELL" and ltp >= limit_p:
                            should_fill = True
                            fill_p = ltp
                    elif order_type == "SL":
                        if side == "BUY" and ltp >= trig_p:
                            should_fill = True
                            fill_p = ltp
                        elif side == "SELL" and ltp <= trig_p:
                            should_fill = True
                            fill_p = ltp

                    if should_fill:
                        executed_orders.append((order_id, fill_p))

            for order_id, fill_p in executed_orders:
                order = self.active_orders.get(order_id)
                if order:
                    result = await self._execute_fill(order, fill_p, now_time, user_id=order.get("user_id"), require_pending=True)
                    if result.get('status') == 'EXECUTED':
                        self.active_orders.pop(order_id, None)
                    else:
                        # If the fill transaction removed the pending row, reflect that; otherwise leave it pending.
                        async with async_session_factory() as session:
                            if await session.get(PendingOrderModel, order_id) is None:
                                self.active_orders.pop(order_id, None)
                    await self._notify_change(order.get("user_id"))


# Singleton accessor
paper_engine = PaperEngine.get_instance()
