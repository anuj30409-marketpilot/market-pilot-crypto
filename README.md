# Market Pilot Crypto Research Desk (`market-pilot-crypto`)

Institutional-grade, paper-only cryptocurrency market microstructure and derivatives research engine.

## Core Principles & Invariants
- **INV-CRYPTO-001:** Crypto V1 is research and paper-trading only. Zero live exchange order execution.
- **INV-CRYPTO-004:** All market data uses canonical UTC epoch millisecond timestamps.
- **INV-CRYPTO-005:** Event time (exchange) is strictly distinguished from receive and process time.
- **INV-CRYPTO-006:** Strict data quarantine (`NORMAL` -> `DEGRADED` -> `QUARANTINED`). No ML training on corrupted books.
- **INV-CRYPTO-010:** Complete isolation from the Indian market trading desk.
- **INV-CRYPTO-017:** High-volume raw trade data written to compressed Parquet lake; operational candles and metrics stored in SQLite.

## Universe V1
- **BTCUSDT** (Binance Futures & Spot)
- **ETHUSDT** (Binance Futures & Spot)

## Architecture Overview
```
Binance Multiplex WS (@aggTrade, @depth20@100ms, @kline_1m, @markPrice@1s)
         │
         ├──> [In-Memory Bounded Orderbook] ──> Microprice, Spread Bps, Imbalance
         ├──> [Aggregated Trade Buffer]    ──> Hourly Partitioned Parquet Lake
         └──> [Candle & State Builder]     ──> SQLite (crypto_candles_1m, feed_status)
         │
         └──> [FastAPI Server (Port 8800)]  ──> Proxied to Market Pilot /v3/crypto
```

## Quick Start on Oracle VM 2
```bash
# Clone repository
cd /home/ubuntu
git clone https://github.com/anuj30409-marketpilot/market-pilot-crypto.git
cd market-pilot-crypto

# Run bootstrap setup
chmod +x deploy/setup_vm2.sh
./deploy/setup_vm2.sh
```

## Health Check
```bash
curl http://127.0.0.1:8800/health
curl "http://127.0.0.1:8800/candles?symbol=BTCUSDT&limit=10"
curl "http://127.0.0.1:8800/orderbook?symbol=BTCUSDT"
```

## Local CLI & Pre-VM2 Verification

Run local verification checks and exact-commit preflight before staging or deploying to Oracle VM 2 (all commands enforce `INV-CRYPTO-001` paper-only mode and never deploy or write to VM 2):

| Command (macOS/Linux) | Windows (`PowerShell`) | Purpose |
| :--- | :--- | :--- |
| `./mpc status` | `.\mpc.ps1 status` | Show branch, commit, worktree, paper gate, DB, and safety invariants. |
| `./mpc doctor` | `.\mpc.ps1 doctor` | Verify Python/venv, core dependencies, release scripts, and read-only SQLite health. |
| `./mpc check` | `.\mpc.ps1 check` | Compile Python modules, run focused safety/CLI tests, and verify quantitative invariants. |
| `./mpc check --invariants` | `.\mpc.ps1 check --invariants` | Compile modules and verify the 7 quantitative & risk invariants (`scripts/test_quant_invariants.py`). |
| `./mpc check --full` | `.\mpc.ps1 check --full` | Run the full network-shielded offline test suite (`deploy/run_offline_crypto_tests.py`) + invariants. |
| `./mpc preflight --local-only` | `.\mpc.ps1 preflight --local-only` | Archive `HEAD` into a clean temp dir and run the VM 2 offline release gate locally. |
| `./mpc preflight --expect-current <40-sha>` | `.\mpc.ps1 preflight --expect-current <40-sha>` | Run `deploy/verify_crypto_release.py` (read-only preflight, `PREFLIGHT_ONLY_NOT_DEPLOYED`). |
| `./mpc api` / `./mpc run` | `.\mpc.ps1 api` / `.\mpc.ps1 run` | Start local FastAPI server or paper daemon with enforced paper-only environment variables. |
| `./mpc install-hooks` | `.\mpc.ps1 install-hooks` | Enable automatic `pre-commit` and `pre-push` blocking hooks (`core.hooksPath=.githooks`). |

You can also run directly with:
```bash
python -m tools.crypto_pilot <command>
```

### Automatic Blocking Gates
- **Local `pre-commit` (`.githooks/pre-commit`):** Automatically blocks staged `.env`/SQLite DB files and runs `./mpc check` on every `git commit`.
- **Local `pre-push` (`.githooks/pre-push`):** Automatically blocks dirty tracked trees and runs `./mpc check --full` + `./mpc preflight --local-only` on every `git push`.
- **GitHub Actions CI (`.github/workflows/ci.yml`):** Automatically runs `ruff`, `./mpc doctor`, `./mpc check --full`, and `./mpc preflight --local-only` on pushes and PRs.

Enable local hooks once per clone via:
```bash
./mpc install-hooks
```
