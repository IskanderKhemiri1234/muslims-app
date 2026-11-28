"""Automatic Binance Spot EMA strategy using the existing durable Live order ledger.

The worker is opt-in at deployment, uses only closed 15m candles, and submits
orders through LiveManualOrderService so client IDs, fills, balances, fees,
reconciliation, daily-loss checks and the durable emergency stop stay unified.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import ccxt

from .config import Settings
from .live_orders import LiveManualOrderService, LiveOrderError
from .market_data import BinanceMarketData
from .risk import size_position
from .strategy import ema_crossover

log = logging.getLogger("iskander_trade.live_ema")


def _enabled(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes"}


class LiveEmaStrategyService:
    """Closed-candle EMA20/50 Spot strategy with durable signal de-duplication."""

    def __init__(
        self,
        settings: Settings | None = None,
        orders: LiveManualOrderService | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.orders = orders or LiveManualOrderService()
        self.path = Path(db_path or os.getenv("LIVE_EMA_DB", "data/live_ema.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._cycle_lock = threading.Lock()
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS processed_signals(
                symbol TEXT NOT NULL, candle_timestamp INTEGER NOT NULL,
                action TEXT NOT NULL, reason TEXT NOT NULL, processed_at TEXT NOT NULL,
                PRIMARY KEY(symbol,candle_timestamp)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS strategy_state(
                key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS cycle_lease(
                lease_key TEXT PRIMARY KEY, owner_id TEXT NOT NULL, expires_at REAL NOT NULL
            )""")
            db.execute(
                "INSERT OR IGNORE INTO strategy_state(key,value,updated_at) VALUES('last_cycle','never',?)",
                (datetime.now(UTC).isoformat(),),
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def status(self) -> dict[str, Any]:
        ledger = self.orders.status()
        with self._connect() as db:
            processed = db.execute("SELECT COUNT(*) AS n FROM processed_signals").fetchone()["n"]
            last = db.execute(
                "SELECT value FROM strategy_state WHERE key='last_cycle'"
            ).fetchone()["value"]
        allowed = {
            item.strip().upper()
            for item in os.getenv(
                "BINANCE_ALLOWED_SYMBOLS",
                "BTC/USDT,ETH/USDT,BNB/USDT,SOL/USDT,XRP/USDT,ADA/USDT",
            ).split(",") if item.strip()
        }
        credentials_configured = bool(
            os.getenv("BINANCE_API_KEY", "").strip()
            and os.getenv("BINANCE_API_SECRET", "").strip()
        )
        configured = (
            self.settings.mode == "live"
            and _enabled("ENABLE_LIVE_TRADING")
            and not _enabled("BINANCE_TESTNET", "true")
            and _enabled("LIVE_AUTO_STRATEGY_ENABLED")
            and _enabled("LIVE_MANUAL_ORDERS_ENABLED")
            and credentials_configured
            and set(self.settings.watchlist).issubset(allowed)
        )
        return {
            "strategy": "EMA20/EMA50",
            "mode": "binance_spot_live" if configured else "disabled",
            "timeframe": self.settings.timeframe,
            "watchlist": list(self.settings.watchlist),
            "worker_enabled": _enabled("RUN_BINANCE_LIVE_EMA_WORKER") and configured,
            "credentials_configured": credentials_configured,
            "strategy_enabled": configured,
            "orders_armed": ledger.get("manual_armed", False),
            "emergency_stop": ledger.get("emergency_stop", True),
            "processed_signals": processed,
            "last_cycle": last,
            "order_ledger": ledger,
        }

    def _claim_signal(self, symbol: str, timestamp: int, action: str, reason: str) -> bool:
        with self._connect() as db:
            cursor = db.execute(
                """INSERT OR IGNORE INTO processed_signals
                   (symbol,candle_timestamp,action,reason,processed_at) VALUES(?,?,?,?,?)""",
                (symbol, timestamp, action, reason, datetime.now(UTC).isoformat()),
            )
            return cursor.rowcount == 1

    def _mark_cycle(self) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE strategy_state SET value=?,updated_at=? WHERE key='last_cycle'",
                (datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()),
            )

    def cycle(self) -> dict[str, Any]:
        if not self._cycle_lock.acquire(blocking=False):
            raise RuntimeError("A Live EMA cycle is already running.")
        market_data: BinanceMarketData | None = None
        owner_id = uuid.uuid4().hex
        lease_acquired = False
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                cursor = db.execute(
                    """INSERT INTO cycle_lease(lease_key,owner_id,expires_at)
                       VALUES('live_ema',?,?)
                       ON CONFLICT(lease_key) DO UPDATE SET
                       owner_id=excluded.owner_id,expires_at=excluded.expires_at
                       WHERE cycle_lease.expires_at <= ? OR cycle_lease.owner_id = ?""",
                    (owner_id, now + max(600, self.settings.poll_seconds * 20), now, owner_id),
                )
                lease_acquired = cursor.rowcount == 1
                db.commit()
            if not lease_acquired:
                raise RuntimeError("Another process owns the durable Live EMA cycle lease.")
            if not _enabled("LIVE_AUTO_STRATEGY_ENABLED"):
                raise LiveOrderError("LIVE_AUTO_STRATEGY_ENABLED is not enabled on the server.")
            if not _enabled("ENABLE_LIVE_TRADING") or _enabled("BINANCE_TESTNET", "true"):
                raise LiveOrderError("The strategy requires explicitly configured Binance Spot Live.")
            state = self.orders.status()
            if state["emergency_stop"] or not state["manual_armed"]:
                return {"status": "halted", "reason": "disarmed_or_emergency_stop", **self.status()}

            # Resolve all previously submitted/uncertain orders before evaluating new entries.
            self.orders.reconcile()
            state = self.orders.status()
            if state["emergency_stop"] or not state["manual_armed"]:
                return {"status": "halted", "reason": "safety_latch", **self.status()}

            market_data = BinanceMarketData()
            actions: list[dict[str, Any]] = []
            positions = {row["symbol"]: row for row in state["positions"]}
            pending = [
                row for row in state["orders"]
                if row["status"] in {"intent", "open", "partially_filled", "unknown"}
            ]
            pending_symbols = {row["symbol"] for row in pending}
            free_quote = Decimal(str(
                next((row["free"] for row in state["balances"] if row["asset"] == "USDT"), "0")
            ))
            # Refresh account balance after reconciliation; never size from stale snapshots.
            adapter_balance = self.orders.status()
            free_quote = Decimal(str(
                next((row["free"] for row in adapter_balance["balances"] if row["asset"] == "USDT"), "0")
            ))
            exposure = sum(
                (Decimal(row["amount"]) * Decimal(row["average_entry"]) for row in positions.values()),
                Decimal(0),
            )
            for symbol in self.settings.watchlist:
                try:
                    candles = market_data.fetch_candles(
                        symbol, self.settings.timeframe, self.settings.candle_limit
                    )
                    signal = ema_crossover(
                        symbol, candles, self.settings.ema_fast, self.settings.ema_slow
                    )
                    price = Decimal(str(market_data.fetch_last_price(symbol)))
                    position = positions.get(symbol)
                    if position:
                        entry = Decimal(position["average_entry"])
                        change = (price / entry - Decimal(1)) * Decimal(100)
                        reason = (
                            "stop_loss" if change <= -Decimal(str(self.settings.stop_loss_pct))
                            else "take_profit" if change >= Decimal(str(self.settings.take_profit_pct))
                            else "ema_crossover" if signal and signal.action == "sell"
                            else None
                        )
                        if reason:
                            symbol_pending = [row for row in pending if row["symbol"] == symbol]
                            if any(row["side"] == "sell" for row in symbol_pending):
                                continue
                            pending_buys = [row for row in symbol_pending if row["side"] == "buy"]
                            for pending_buy in pending_buys:
                                self.orders.cancel(pending_buy["client_order_id"])
                            if pending_buys:
                                self.orders.reconcile()
                                refreshed = self.orders.status()
                                unresolved = any(
                                    row["symbol"] == symbol and row["side"] == "buy"
                                    and row["status"] in {"intent", "open", "partially_filled", "unknown"}
                                    for row in refreshed["orders"]
                                )
                                if unresolved:
                                    actions.append({"symbol": symbol, "action": "exit_blocked", "reason": "entry_order_unresolved"})
                                    continue
                                position = next(
                                    (row for row in refreshed["positions"] if row["symbol"] == symbol),
                                    None,
                                )
                                if not position:
                                    continue
                            qty = Decimal(position["amount"])
                            request_id = f"ema-exit-{symbol.replace('/', '')}-{uuid.uuid4().hex[:20]}"
                            self.orders.submit(
                                request_id=request_id, symbol=symbol, side="sell",
                                order_type="market", amount=str(qty),
                            )
                            actions.append({"symbol": symbol, "action": reason})
                            pending_symbols.add(symbol)
                        continue

                    if not signal or signal.action != "buy" or symbol in pending_symbols:
                        continue
                    if not self._claim_signal(
                        symbol, signal.candle_timestamp, signal.action, signal.reason
                    ):
                        continue
                    decision = size_position(
                        price=float(price),
                        capital_usdt=min(float(self.settings.virtual_capital_usdt), float(free_quote + exposure)),
                        risk_per_trade_usdt=self.settings.risk_per_trade_usdt,
                        stop_loss_pct=self.settings.stop_loss_pct,
                        max_position_notional_usdt=self.settings.max_position_notional_usdt,
                        open_positions=len(positions),
                        max_open_positions=self.settings.max_open_positions,
                        daily_pnl_usdt=float(Decimal(state["daily_realized_pnl_quote"])),
                        max_daily_loss_usdt=self.settings.max_daily_loss_usdt,
                        current_exposure_usdt=float(exposure),
                    )
                    if not decision.allowed:
                        actions.append({"symbol": symbol, "action": "rejected", "reason": decision.reason})
                        continue
                    request_id = f"ema-entry-{symbol.replace('/', '')}-{signal.candle_timestamp}"
                    self.orders.submit(
                        request_id=request_id, symbol=symbol, side="buy",
                        order_type="market", amount=str(decision.quantity),
                    )
                    actions.append({
                        "symbol": symbol, "action": "buy",
                        "quantity": str(decision.quantity), "notional_usdt": str(decision.notional_usdt),
                        "candle_timestamp": signal.candle_timestamp,
                    })
                    free_quote -= Decimal(str(decision.notional_usdt))
                    exposure += Decimal(str(decision.notional_usdt))
                except (ccxt.BaseError, LiveOrderError, RuntimeError, ValueError) as exc:
                    log.exception("Live EMA processing failed for %s.", symbol)
                    actions.append({"symbol": symbol, "action": "error", "error": type(exc).__name__})
            self._mark_cycle()
            return {"status": "completed", "mode": "binance_spot_live", "actions": actions, **self.status()}
        finally:
            if market_data is not None:
                market_data.close()
            if lease_acquired:
                with self._connect() as db:
                    db.execute(
                        "DELETE FROM cycle_lease WHERE lease_key='live_ema' AND owner_id=?",
                        (owner_id,),
                    )
            self._cycle_lock.release()
