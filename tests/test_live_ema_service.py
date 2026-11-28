from __future__ import annotations

from pathlib import Path

from iskander_trade.live_ema_service import LiveEmaStrategyService


class OrdersStub:
    def status(self):
        return {
            "mode": "binance_spot_live",
            "manual_armed": False,
            "emergency_stop": True,
            "orders": [],
            "fills": [],
            "positions": [],
            "balances": [],
            "daily_realized_pnl_quote": "0",
        }


def test_signal_claim_is_durable_and_unique_by_symbol_and_candle(tmp_path: Path):
    path = tmp_path / "ema.sqlite3"
    first = LiveEmaStrategyService(orders=OrdersStub(), db_path=path)
    assert first._claim_signal("BTC/USDT", 1_800_000_000_000, "buy", "cross up")
    assert not first._claim_signal("BTC/USDT", 1_800_000_000_000, "buy", "retry")
    # A different action on the same closed candle is still a duplicate.
    assert not first._claim_signal("BTC/USDT", 1_800_000_000_000, "sell", "changed action")
    assert first._claim_signal("ETH/USDT", 1_800_000_000_000, "buy", "cross up")
    assert first._claim_signal("BTC/USDT", 1_800_000_900_000, "buy", "next candle")

    restarted = LiveEmaStrategyService(orders=OrdersStub(), db_path=path)
    assert not restarted._claim_signal("BTC/USDT", 1_800_000_000_000, "buy", "after restart")
    assert restarted.status()["processed_signals"] == 3


def test_live_strategy_status_is_disabled_without_explicit_live_flags(
    tmp_path: Path, monkeypatch
):
    for key in (
        "ENABLE_LIVE_TRADING", "BINANCE_TESTNET", "LIVE_AUTO_STRATEGY_ENABLED",
        "RUN_BINANCE_LIVE_EMA_WORKER",
    ):
        monkeypatch.delenv(key, raising=False)
    service = LiveEmaStrategyService(orders=OrdersStub(), db_path=tmp_path / "ema.sqlite3")
    status = service.status()
    assert status["mode"] == "disabled"
    assert status["strategy_enabled"] is False
    assert status["emergency_stop"] is True
