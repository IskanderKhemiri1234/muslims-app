# Iskander AI Trade

A standalone multi-symbol Binance Spot trading application. It is separate from the Muslims-app Flutter project.

> **Live safety:** the automatic EMA Live worker is opt-in and fail-closed. It requires server-side Binance Spot credentials, explicit Live flags, the durable emergency stop to be released, and the authenticated Live arm action. No credentials belong in GitHub, the APK, or chat. The code is not evidence of profitability and must not be considered production-validated until exchange connectivity, reconciliation, CI, and server health checks pass.

## Current implementation

- Configurable multi-symbol USDT Spot watchlist; six symbols are configured by default.
- 15m closed-candle EMA crossover baseline (20/50 defaults).
- Paper engine with a 70 USDT virtual balance, 0.35 USDT planned risk budget, 1.40 USDT daily realized-loss guard, three-position cap, and 20 USDT position-notional cap.
- Atomic local JSON state persistence.
- FastAPI dashboard/API with token-protected status and market routes.
- Dashboard includes paper portfolio, market watch, recent trades, and an offline ML evaluation panel.
- Offline Random Forest research with chronological TimeSeriesSplit validation and a majority-class baseline.
- Android WebView client and GitHub Actions workflow that builds an installable debug APK.
- Pytest and Ruff CI.
- Guarded Binance Spot Live EMA20/EMA50 worker: six USDT markets, closed 15m candles, durable signal de-duplication, a cross-process cycle lease, and reuse of the Live order/fill/fee ledger and reconciliation path.

The ML report is a diagnostic metric only. It is not a reliable prediction, does not model trading costs, and is not connected to the order engine.

## Local setup

Python 3.11+:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Set a long random `DASHBOARD_TOKEN` in `.env`, then run the API and paper worker together:

```bash
uvicorn iskander_trade.api:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000`, enter the dashboard token, and connect. The protected API is under `/api/v1`; `/health` is public. To run only the CLI worker instead, use `iskander-trade`.

Run checks:

```bash
pytest -q
ruff check src tests
```

## Android APK

The Android client asks for the deployed HTTPS dashboard URL, then opens the dashboard in a WebView. It does not contain exchange credentials. The workflow `.github/workflows/android-apk.yml` builds a debug APK and uploads it as the `iskander-ai-trade-debug-apk` Actions artifact. This is a debug-signed installable build, not a Play Store release or a separately managed production signing key.

## Binance Spot Live deployment configuration

MODE=live can boot in a credential-pending setup state so the dashboard remains available before API keys are entered. The Live worker remains stopped unless RUN_BINANCE_LIVE_EMA_WORKER=true, LIVE_AUTO_STRATEGY_ENABLED=true, ENABLE_LIVE_TRADING=true, BINANCE_TESTNET=false, LIVE_MANUAL_ORDERS_ENABLED=true, and both server-side API credentials are present. The `.env.example` template contains the Live flags but deliberately leaves the credentials empty. After adding keys to the hosting provider's secret environment settings and restarting, perform a read-only `/api/v1/live/preflight`, verify the account and risk limits, then arm through the authenticated dashboard. The durable emergency stop defaults to stopped and the automatic strategy does not submit orders while disarmed.

Set BINANCE_ALLOWED_SYMBOLS=BTC/USDT,ETH/USDT,BNB/USDT,SOL/USDT,XRP/USDT,ADA/USDT, MAX_ORDER_QUOTE_USDT=25 (execution ceiling; entry notional remains capped at 20 USDT), MAX_POSITION_QUOTE_USDT=20, MAX_DAILY_LOSS_QUOTE=1.40, and MAX_OPEN_LIVE_ORDERS=3. Keep API-key withdrawals disabled and use IP restrictions where available. The worker cannot protect positions while the host is offline; use an always-on host with durable disk. The current SillyDev/Enzonic hosting state has not been verified by this repository change.

## Render free deployment

`render.yaml` is configured for a single **free** Render web service, with no paid disk, worker, or database. The API does not run a background trading loop: the operator explicitly requests one paper cycle from the dashboard. The service sleeps after 15 minutes without inbound traffic and may restart at any time.

**Important free-tier limitations:** the service filesystem is ephemeral, so paper positions and trade history can be lost after sleep, restart, or redeploy. The free Render Postgres option is not a durable solution because it expires after 30 days and has no backups. This deployment is for evaluation and dashboard access only; it is not an always-on bot and must not be relied on to monitor markets continuously. The Blueprint was prepared, but Render rejected service creation in this workspace with HTTP 402 because payment information is required; no Render service has been created. No paid resource was provisioned. Review [Render free-instance limits](https://render.com/docs/free).

## Known limitations

The simulator still needs explicit fee, spread, slippage, partial-fill, exchange-precision, minimum-notional, and gap-risk modeling. The ML dataset and validation are preliminary; no historical backtest, walk-forward study, untouched holdout report, or profitability evidence is available. Local JSON is single-instance storage, not a multi-replica database.

No trading system can guarantee profit. Do not connect real funds based on paper or ML research results.
