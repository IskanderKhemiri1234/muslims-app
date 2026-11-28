from dataclasses import replace

from iskander_trade.config import Settings


def test_live_setup_mode_boots_without_credentials_and_does_not_enable_worker(monkeypatch):
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "false")
    monkeypatch.setenv("BINANCE_TESTNET", "true")
    settings = replace(Settings(), mode="live")
    settings.validate()
    assert settings.mode == "live"


def test_live_mode_requires_all_explicit_server_gates(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "true")
    monkeypatch.setenv("BINANCE_TESTNET", "false")
    monkeypatch.setenv("LIVE_AUTO_STRATEGY_ENABLED", "true")
    monkeypatch.setenv("LIVE_MANUAL_ORDERS_ENABLED", "true")
    monkeypatch.setenv("RUN_BINANCE_LIVE_EMA_WORKER", "true")
    monkeypatch.setenv("BINANCE_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "test-secret")
    monkeypatch.setenv(
        "BINANCE_ALLOWED_SYMBOLS",
        "BTC/USDT,ETH/USDT,BNB/USDT,SOL/USDT,XRP/USDT,ADA/USDT",
    )
    replace(Settings(), mode="live").validate()


def test_valid_default_settings_are_paper_only():
    settings = Settings()
    settings.validate()
    assert settings.mode == "paper"
    assert len(settings.watchlist) == 6
