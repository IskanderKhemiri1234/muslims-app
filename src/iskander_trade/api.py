"""FastAPI dashboard API with isolated Paper, Testnet and manual Live controls."""
from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import ccxt
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import require_dashboard_token
from .config import Settings
from .engine import PaperTradingEngine
from .live_api import router as live_router
from .live_ema_service import LiveEmaStrategyService
from .live_execution import ExecutionDisabled
from .market_data import BinanceMarketData
from .paper_ledger import PaperLedger
from .state import load_state
from .testnet_trade_service import TestnetTradeService

log = logging.getLogger("iskander_trade.api")
settings = Settings()
settings.validate()
dashboard_dir = Path(__file__).resolve().parents[2] / "dashboard"
cycle_lock = threading.Lock()
worker_stop = threading.Event()
worker_thread: threading.Thread | None = None
testnet_stop = threading.Event()
testnet_thread: threading.Thread | None = None
testnet_service = TestnetTradeService()
live_ema_service = LiveEmaStrategyService()
live_ema_stop = threading.Event()
live_ema_thread: threading.Thread | None = None


class TradeConfigRequest(BaseModel):
    symbol: str = Field(min_length=3, max_length=24)
    quantity: str = Field(min_length=1, max_length=40)
    entry_price: str = Field(min_length=1, max_length=40)
    stop_loss_price: str = Field(min_length=1, max_length=40)
    take_profit_price: str = Field(min_length=1, max_length=40)


def testnet_worker_loop() -> None:
    while not testnet_stop.is_set():
        try:
            testnet_service.cycle()
        except Exception:
            log.exception("Binance Testnet worker cycle failed; will retry.")
        testnet_stop.wait(max(settings.poll_seconds, 10))


def live_ema_worker_loop() -> None:
    while not live_ema_stop.is_set():
        try:
            live_ema_service.cycle()
        except Exception:
            log.exception("Binance Spot Live EMA worker cycle failed; it will retry.")
        live_ema_stop.wait(max(settings.poll_seconds, 5))


def _close_client(client: BinanceMarketData | None) -> None:
    if client is not None:
        try:
            client.close()
        except Exception:
            log.exception("Market-data client cleanup failed.")


def paper_worker_loop() -> None:
    """Run the existing paper engine continuously inside the API process."""
    while not worker_stop.is_set():
        client: BinanceMarketData | None = None
        try:
            client = BinanceMarketData()
            engine = PaperTradingEngine(settings, client, load_state(settings.state_path))
            while not worker_stop.is_set():
                if cycle_lock.acquire(blocking=False):
                    try:
                        engine.state = load_state(settings.state_path)
                        engine.run_cycle()
                    except Exception:
                        log.exception("Background paper cycle failed; the worker will retry.")
                    finally:
                        cycle_lock.release()
                worker_stop.wait(max(settings.poll_seconds, 5))
        except Exception:
            log.exception("Paper worker could not initialize; retrying after 15 seconds.")
            worker_stop.wait(15)
        finally:
            _close_client(client)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global worker_thread
    global testnet_thread
    global live_ema_thread
    live_ema_requested = os.getenv("RUN_BINANCE_LIVE_EMA_WORKER", "false").strip().lower() in {"1", "true", "yes"}
    live_ema_enabled = (
        live_ema_requested
        and settings.mode == "live"
        and os.getenv("ENABLE_LIVE_TRADING", "false").strip().lower() in {"1", "true", "yes"}
        and os.getenv("BINANCE_TESTNET", "true").strip().lower() not in {"1", "true", "yes"}
        and os.getenv("LIVE_AUTO_STRATEGY_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
        and os.getenv("LIVE_MANUAL_ORDERS_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
        and bool(os.getenv("BINANCE_API_KEY", "").strip())
        and bool(os.getenv("BINANCE_API_SECRET", "").strip())
    )
    if live_ema_requested and not live_ema_enabled:
        log.warning("Live EMA worker requested but configuration is incomplete; worker remains stopped.")
    enabled = (
        os.getenv("RUN_PAPER_WORKER", "true" if settings.mode == "paper" else "false").strip().lower()
        in {"1", "true", "yes"}
    ) and settings.mode == "paper" and not live_ema_enabled
    testnet_enabled = (os.getenv("RUN_BINANCE_TESTNET_WORKER", "false").strip().lower() in {"1", "true", "yes"}) and not live_ema_enabled
    if live_ema_enabled:
        live_ema_stop.clear()
        live_ema_thread = threading.Thread(
            target=live_ema_worker_loop, name="iskander-binance-live-ema-worker", daemon=True
        )
        live_ema_thread.start()
        log.warning("Binance Spot Live EMA worker started; durable emergency stop remains authoritative.")
    if testnet_enabled:
        testnet_stop.clear()
        testnet_thread = threading.Thread(
            target=testnet_worker_loop, name="iskander-binance-testnet-worker", daemon=True
        )
        testnet_thread.start()
        log.warning("Binance Spot Testnet worker started; emergency stop remains durable.")
    if enabled:
        worker_stop.clear()
        worker_thread = threading.Thread(
            target=paper_worker_loop, name="iskander-paper-worker", daemon=True
        )
        worker_thread.start()
        log.warning("Continuous worker started in PAPER mode only.")
    try:
        yield
    finally:
        if live_ema_enabled:
            live_ema_stop.set()
            if live_ema_thread is not None:
                live_ema_thread.join(timeout=25)
                live_ema_thread = None
        if testnet_enabled:
            testnet_stop.set()
            if testnet_thread is not None:
                testnet_thread.join(timeout=25)
                testnet_thread = None
        if enabled:
            worker_stop.set()
            if worker_thread is not None:
                worker_thread.join(timeout=25)
                worker_thread = None
            log.warning("Continuous paper worker stopped.")


app = FastAPI(title="Iskander AI Trade API", version="0.6.4", lifespan=lifespan)
if dashboard_dir.exists():
    app.mount("/assets", StaticFiles(directory=dashboard_dir), name="assets")


@app.get("/health")
def health() -> dict[str, Any]:
    live_worker_requested = os.getenv("RUN_BINANCE_LIVE_EMA_WORKER", "false").strip().lower() in {
        "1", "true", "yes"
    }
    live_worker_enabled = (
        live_worker_requested
        and settings.mode == "live"
        and os.getenv("ENABLE_LIVE_TRADING", "false").strip().lower() in {"1", "true", "yes"}
        and os.getenv("BINANCE_TESTNET", "true").strip().lower() not in {"1", "true", "yes"}
        and os.getenv("LIVE_AUTO_STRATEGY_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
        and os.getenv("LIVE_MANUAL_ORDERS_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
        and bool(os.getenv("BINANCE_API_KEY", "").strip())
        and bool(os.getenv("BINANCE_API_SECRET", "").strip())
    )
    worker_enabled = (
        os.getenv("RUN_PAPER_WORKER", "true" if settings.mode == "paper" else "false").strip().lower()
        in {"1", "true", "yes"}
        and settings.mode == "paper"
        and not live_worker_enabled
    )
    testnet_worker_enabled = (
        os.getenv("RUN_BINANCE_TESTNET_WORKER", "false").strip().lower() in {"1", "true", "yes"}
        and not live_worker_enabled
    )
    return {
        "service": settings.app_name,
        "api_version": app.version,
        "status": "ok",
        "mode": settings.mode,
        "execution_mode": "binance_spot_live_worker_configured" if live_worker_enabled else (
            "live_setup_pending" if settings.mode == "live" else "paper_or_manual"
        ),
        "live_credentials_configured": bool(
            os.getenv("BINANCE_API_KEY", "").strip() and os.getenv("BINANCE_API_SECRET", "").strip()
        ),
        "live_worker_requested": live_worker_requested,
        "execution": "continuous_live_ema_worker" if live_worker_enabled else (
            "continuous_paper_worker" if worker_enabled else "manual_cycle_only"
        ),
        "paper_worker": "enabled" if worker_enabled else "disabled",
        "paper_worker_running": bool(worker_thread and worker_thread.is_alive()),
        "testnet_worker": "enabled" if testnet_worker_enabled else "disabled",
        "testnet_worker_running": bool(testnet_thread and testnet_thread.is_alive()),
        "live_ema_worker": "enabled" if live_worker_enabled else "disabled",
        "live_ema_worker_running": bool(live_ema_thread and live_ema_thread.is_alive()),
        "hosting": os.getenv("HOSTING_PROVIDER", "self_hosted"),
    }


@app.get("/")
def dashboard() -> FileResponse:
    page = dashboard_dir / "index.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="Dashboard assets are not installed.")
    return FileResponse(
        page,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


def status_payload() -> dict[str, Any]:
    state = load_state(settings.state_path)
    ledger = PaperLedger(
        settings.state_path.with_suffix(".ledger.sqlite3"),
        initial_cash=Decimal(str(settings.virtual_capital_usdt)),
    )
    accounting = ledger.reconcile()
    state_positions = state.get("positions", {})
    ledger_positions = accounting["open_positions"]
    if set(state_positions) != set(ledger_positions):
        accounting["status"] = "FAIL"
        accounting["issues"].append(
            "JSON engine positions do not match the independent SQLite ledger."
        )
    return {
        "mode": settings.mode,
        "watchlist": list(settings.watchlist),
        "timeframe": settings.timeframe,
        "virtual_capital_usdt": settings.virtual_capital_usdt,
        "daily_pnl_usdt": state.get("daily_pnl_usdt", 0.0),
        "total_realized_pnl_usdt": float(ledger.portfolio().realized_pnl),
        "cash_usdt": str(ledger.portfolio().cash),
        "positions": state_positions,
        "trade_history": state.get("trade_history", [])[-50:],
        "accounting": accounting,
        "state_persistence": "atomic JSON state + durable SQLite FIFO ledger; back up both files",
    }



@app.get("/api/v1/testnet/preflight", dependencies=[Depends(require_dashboard_token)])
def testnet_preflight() -> dict[str, Any]:
    try:
        return testnet_service.preflight()
    except (ExecutionDisabled, ccxt.BaseError, RuntimeError, ValueError) as exc:
        log.exception("Binance Spot Testnet preflight failed.")
        raise HTTPException(
            status_code=502,
            detail="Binance Spot Testnet connection failed. Check server configuration and logs.",
        ) from exc


@app.get("/api/v1/testnet/trades", dependencies=[Depends(require_dashboard_token)])
def testnet_trades() -> dict[str, Any]:
    return testnet_service.snapshot()


@app.post("/api/v1/testnet/trades", dependencies=[Depends(require_dashboard_token)])
def create_testnet_trade(payload: TradeConfigRequest) -> dict[str, Any]:
    try:
        return testnet_service.create_trade(**payload.model_dump())
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/v1/testnet/trades/{trade_id}/enable", dependencies=[Depends(require_dashboard_token)])
def enable_testnet_trade(trade_id: str) -> dict[str, Any]:
    try:
        return testnet_service.set_enabled(trade_id, True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Trade not found.") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/v1/testnet/trades/{trade_id}/pause", dependencies=[Depends(require_dashboard_token)])
def pause_testnet_trade(trade_id: str) -> dict[str, Any]:
    try:
        return testnet_service.set_enabled(trade_id, False)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Trade not found.") from exc


@app.post("/api/v1/testnet/emergency-stop", dependencies=[Depends(require_dashboard_token)])
def testnet_emergency_stop() -> dict[str, Any]:
    return testnet_service.emergency_stop()


@app.post("/api/v1/testnet/emergency-stop/release", dependencies=[Depends(require_dashboard_token)])
def release_testnet_emergency_stop() -> dict[str, Any]:
    return testnet_service.release_emergency_stop()


@app.post("/api/v1/testnet/cycle", dependencies=[Depends(require_dashboard_token)])
def run_testnet_cycle() -> dict[str, Any]:
    try:
        return testnet_service.cycle()
    except Exception as exc:
        log.exception("Testnet cycle failed.")
        raise HTTPException(status_code=502, detail="Testnet cycle failed. Check server logs.") from exc

@app.get("/api/v1/live/ema/status", dependencies=[Depends(require_dashboard_token)])
def live_ema_status() -> dict[str, Any]:
    return live_ema_service.status()


@app.post("/api/v1/live/ema/cycle", dependencies=[Depends(require_dashboard_token)])
def run_live_ema_cycle() -> dict[str, Any]:
    try:
        return live_ema_service.cycle()
    except (ExecutionDisabled, ccxt.BaseError, RuntimeError, ValueError) as exc:
        log.exception("Live EMA cycle failed.")
        raise HTTPException(
            status_code=409,
            detail="Live EMA cycle was blocked or failed. Check server logs and reconcile orders before retrying.",
        ) from exc


@app.get("/api/v1/accounting", dependencies=[Depends(require_dashboard_token)])
def accounting_report() -> dict[str, Any]:
    return status_payload()["accounting"]


@app.get("/api/v1/status", dependencies=[Depends(require_dashboard_token)])
def status() -> dict[str, Any]:
    return status_payload()


@app.post("/api/v1/paper/cycle", dependencies=[Depends(require_dashboard_token)])
def run_paper_cycle() -> dict[str, Any]:
    """Run one user-requested paper cycle; never submits exchange orders."""
    if settings.mode != "paper":
        raise HTTPException(status_code=409, detail="Paper cycles are disabled while MODE=live.")
    if not cycle_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A paper cycle is already running.")
    client: BinanceMarketData | None = None
    try:
        client = BinanceMarketData()
        engine = PaperTradingEngine(settings, client, load_state(settings.state_path))
        engine.run_cycle()
        return {"status": "completed", "mode": "paper", "portfolio": status_payload()}
    except ccxt.BaseError as exc:
        log.exception("Paper cycle market-data error.")
        raise HTTPException(status_code=502, detail="Market data provider could not complete the paper cycle.") from exc
    except Exception as exc:
        log.exception("Unexpected paper cycle failure.")
        raise HTTPException(status_code=500, detail="Unexpected paper-cycle error. Check server logs.") from exc
    finally:
        _close_client(client)
        cycle_lock.release()


@app.get("/api/v1/markets", dependencies=[Depends(require_dashboard_token)])
def markets() -> dict[str, Any]:
    client: BinanceMarketData | None = None
    try:
        client = BinanceMarketData()
        rows = []
        for symbol in settings.watchlist:
            try:
                rows.append({"symbol": symbol, "price": client.fetch_last_price(symbol)})
            except (ccxt.BaseError, RuntimeError, TypeError, ValueError) as exc:
                log.warning("Market ticker failed for %s: %s", symbol, exc)
                rows.append({"symbol": symbol, "error": "Price temporarily unavailable"})
        return {"markets": rows}
    finally:
        _close_client(client)


@app.get("/api/v1/ml/evaluate", dependencies=[Depends(require_dashboard_token)])
def evaluate_ml() -> dict[str, Any]:
    """Run bounded chronological offline evaluation, isolated per market."""
    from .ml import train_research_model

    client: BinanceMarketData | None = None
    reports: list[dict[str, Any]] = []
    try:
        client = BinanceMarketData()
        for symbol in settings.watchlist:
            try:
                candles = client.fetch_candles(symbol, settings.timeframe, settings.candle_limit)
                closed_closes = [float(row[4]) for row in candles[:-1]]
                report = asdict(train_research_model(closed_closes))
                reports.append({
                    "symbol": symbol,
                    **report,
                    "assessment": (
                        "above_baseline"
                        if report["accuracy"] > report["baseline_accuracy"]
                        else "not_above_baseline"
                    ),
                })
            except Exception as exc:
                log.exception("Offline ML evaluation failed for %s.", symbol)
                reports.append({
                    "symbol": symbol,
                    "error": f"Evaluation unavailable ({type(exc).__name__}). Check server logs.",
                })
        return {
            "method": "RandomForest + TimeSeriesSplit",
            "purpose": "offline research only; not a trade signal",
            "reports": reports,
        }
    except Exception as exc:
        log.exception("Offline ML evaluation could not initialize.")
        raise HTTPException(
            status_code=502,
            detail="ML evaluation could not initialize. Check server logs.",
        ) from exc
    finally:
        _close_client(client)


app.include_router(live_router)
