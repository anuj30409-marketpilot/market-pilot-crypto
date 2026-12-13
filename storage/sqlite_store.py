"""SQLite Operational Storage for Crypto Research Desk.

Stores 1-minute aggregated candles, feed health events, and paper trading state.
Configured with WAL mode and busy timeouts for high reliability on low-resource VMs.
"""
import json
from math import isfinite
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple
from config.settings import settings, DATA_DIR
from core.contracts import Candle1m, DerivativesState, CandidateRecord
from core.state_machine import FeedStatus
from core.clock import now_utc_ms

from core.epochs import (
    EPOCH_2_START_MS, EPOCH_3_START_MS, EPOCH_4_START_MS, EPOCH_5_START_MS,
    EPOCH_STARTS, EPOCH_BOUNDS, normalize_horizon,
)


class SQLiteStore:
    def __init__(self, db_path: Optional[Path] = None):
        import os
        import sys

        # Zero-Trust Test Interceptor: Permanently diverts any test execution away from production DB
        is_test_runtime = (
            os.getenv("MARKET_PILOT_ENV") == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
            or any("test_" in arg or "scripts/test" in arg for arg in sys.argv[:2])
        )

        self._wal_configured_paths: set = set()
        self._paper_tables_paths: set = set()

        if is_test_runtime and (db_path is None or db_path == settings.DB_FILE):
            self.is_test_mode = True
            sandbox_dir = settings.DATA_DIR / "test_sandboxes"
            sandbox_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = sandbox_dir / f"test_sandbox_{os.getpid()}.db"
            import atexit
            def _cleanup_sandbox():
                try:
                    if self.db_path.exists():
                        self.db_path.unlink()
                except Exception:
                    pass
            atexit.register(_cleanup_sandbox)
        else:
            self.is_test_mode = False
            self.db_path = db_path or settings.DB_FILE

        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        import os
        import sys

        # Runtime Guard: Physical write lockout preventing test processes from touching production DB
        is_test_runtime = (
            os.getenv("MARKET_PILOT_ENV") == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
            or any("test_" in arg or "scripts/test" in arg for arg in sys.argv[:2])
        )
        switched_to_sandbox = False
        if is_test_runtime and self.db_path == settings.DB_FILE:
            self.is_test_mode = True
            sandbox_dir = settings.DATA_DIR / "test_sandboxes"
            sandbox_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = sandbox_dir / f"test_sandbox_{os.getpid()}.db"
            switched_to_sandbox = True

        if switched_to_sandbox:
            self._init_db()
            self.init_paper_tables()

        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        db_key = str(self.db_path)
        if db_key not in self._wal_configured_paths:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA wal_autocheckpoint = 2000;")
            self._wal_configured_paths.add(db_key)
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        return conn

    def _add_column_if_missing(self, conn: sqlite3.Connection, table: str, column: str, col_type: str):
        table_check = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if not table_check:
            return
        cur = conn.execute(f"PRAGMA table_info({table})")
        cols = [r[1] for r in cur.fetchall()]
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")

    def _init_db(self):
        with self._get_connection() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS crypto_candles_1m (
                symbol TEXT NOT NULL,
                market_type TEXT NOT NULL,
                open_time_ms INTEGER NOT NULL,
                close_time_ms INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                quote_volume REAL NOT NULL,
                trades_count INTEGER NOT NULL,
                taker_buy_base_volume REAL NOT NULL,
                taker_buy_quote_volume REAL NOT NULL,
                event_time_ms INTEGER NOT NULL,
                received_at_ms INTEGER NOT NULL,
                PRIMARY KEY (symbol, market_type, open_time_ms)
            );

            -- Separate table: unchanged legacy candle layout and no historical finality guesses.
            CREATE TABLE IF NOT EXISTS crypto_candle_provenance (
                symbol TEXT NOT NULL,
                market_type TEXT NOT NULL,
                open_time_ms INTEGER NOT NULL,
                source TEXT NOT NULL,
                is_closed INTEGER NOT NULL CHECK (is_closed IN (0, 1)),
                event_time_ms INTEGER NOT NULL,
                received_at_ms INTEGER NOT NULL,
                PRIMARY KEY (symbol, market_type, open_time_ms)
            ) WITHOUT ROWID;

            CREATE INDEX IF NOT EXISTS idx_crypto_candles_time 
            ON crypto_candles_1m (symbol, market_type, open_time_ms DESC);

            CREATE TABLE IF NOT EXISTS crypto_feed_status (
                feed_name TEXT NOT NULL,
                symbol TEXT NOT NULL,
                state TEXT NOT NULL,
                last_event_time_ms INTEGER NOT NULL,
                last_received_time_ms INTEGER NOT NULL,
                gap_count INTEGER NOT NULL,
                quarantine_reason TEXT,
                updated_at_iso TEXT NOT NULL,
                PRIMARY KEY (feed_name, symbol)
            );

            CREATE TABLE IF NOT EXISTS crypto_derivatives_state (
                symbol TEXT NOT NULL,
                mark_price REAL NOT NULL,
                index_price REAL NOT NULL,
                basis_bps REAL NOT NULL,
                open_interest REAL NOT NULL,
                funding_rate REAL NOT NULL,
                funding_zscore_7d REAL DEFAULT 0.0,
                cvd_1m REAL DEFAULT 0.0,
                taker_buy_ratio_1m REAL DEFAULT 0.5,
                quarantine_state TEXT NOT NULL,
                state_time_ms INTEGER NOT NULL,
                created_at_iso TEXT NOT NULL,
                PRIMARY KEY (symbol, state_time_ms)
            );

            CREATE INDEX IF NOT EXISTS idx_crypto_deriv_state_time 
            ON crypto_derivatives_state (symbol, state_time_ms DESC);

            CREATE TABLE IF NOT EXISTS crypto_order_recovery_ledger (
                client_order_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                price REAL NOT NULL,
                strategy_id TEXT NOT NULL,
                attempted_at_ms INTEGER NOT NULL,
                state TEXT NOT NULL,
                attempts INTEGER DEFAULT 0,
                last_query_ms INTEGER DEFAULT 0,
                exchange_order_id TEXT,
                fill_price REAL,
                resolution_notes TEXT,
                updated_at_ms INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_crypto_order_recovery_state
            ON crypto_order_recovery_ledger (state, attempted_at_ms DESC);

            CREATE TABLE IF NOT EXISTS crypto_candidate_ledger (
                candidate_id TEXT PRIMARY KEY,
                timestamp_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                origin TEXT NOT NULL,
                engine_version TEXT NOT NULL,
                model_version TEXT NOT NULL,
                signal_version TEXT NOT NULL,
                decision TEXT NOT NULL,
                decision_reason TEXT NOT NULL,
                hypothetical_entry REAL,
                hypothetical_exit REAL,
                hypothetical_pnl REAL,
                actual_paper_entry REAL,
                actual_paper_exit REAL,
                actual_pnl REAL,
                created_at_iso TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_crypto_candidates_time 
            ON crypto_candidate_ledger (symbol, timestamp_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_crypto_candidates_ts
            ON crypto_candidate_ledger (timestamp_ms DESC);

            CREATE TABLE IF NOT EXISTS crypto_paper_evaluation_cycles (
                cycle_minute_ms INTEGER NOT NULL,
                desk TEXT NOT NULL,
                symbol TEXT NOT NULL,
                state TEXT NOT NULL,
                PRIMARY KEY(cycle_minute_ms, desk, symbol)
            );

            CREATE TABLE IF NOT EXISTS crypto_currency_rates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ms INTEGER NOT NULL,
                source TEXT NOT NULL,
                base_currency TEXT NOT NULL,
                quote_currency TEXT NOT NULL,
                rate REAL NOT NULL,
                rate_type TEXT NOT NULL,
                confidence REAL NOT NULL,
                is_stale INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_curr_rate_ts 
            ON crypto_currency_rates(timestamp_ms DESC);

            CREATE TABLE IF NOT EXISTS crypto_strategy_registry (
                strategy_id TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                version TEXT NOT NULL,
                hypothesis TEXT NOT NULL,
                feature_version TEXT NOT NULL,
                parameter_version TEXT NOT NULL,
                entry_rules_json TEXT NOT NULL,
                exit_rules_json TEXT NOT NULL,
                risk_profile_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                approved_at_ms INTEGER,
                approved_by TEXT,
                research_commit_hash TEXT NOT NULL,
                PRIMARY KEY (strategy_id, version)
            );

            CREATE TABLE IF NOT EXISTS crypto_risk_circuit_breakers (
                desk TEXT PRIMARY KEY,
                is_active INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                until_ms INTEGER NOT NULL DEFAULT 0,
                tripped_at_ms INTEGER NOT NULL DEFAULT 0,
                updated_at_ms INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS crypto_symbol_reservations (
                symbol TEXT PRIMARY KEY,
                desk TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                acquired_at_ms INTEGER NOT NULL,
                expires_at_ms INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS crypto_ml_model_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id TEXT NOT NULL,
                role TEXT NOT NULL,
                feature_schema_version TEXT NOT NULL,
                training_mode TEXT NOT NULL,
                training_cutoff_ms INTEGER NOT NULL,
                n_raw INTEGER NOT NULL DEFAULT 0,
                n_eff REAL NOT NULL DEFAULT 0.0,
                feature_cols_json TEXT NOT NULL,
                validation_metrics_json TEXT NOT NULL,
                cost_stress_metrics_json TEXT NOT NULL,
                promotion_decision TEXT NOT NULL,
                promotion_reason TEXT NOT NULL,
                artifact_path TEXT,
                created_at_ms INTEGER NOT NULL,
                created_at_iso TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_ml_model_hist_time
            ON crypto_ml_model_history (created_at_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_ml_model_hist_id
            ON crypto_ml_model_history (model_id);

            CREATE TABLE IF NOT EXISTS crypto_ml_predictions (
                candidate_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT,
                event_timestamp_ms INTEGER NOT NULL,
                model_id TEXT,
                feature_schema_version TEXT,
                prediction_probability REAL,
                threshold REAL,
                ml_recommendation TEXT NOT NULL,
                feature_quality_status TEXT NOT NULL,
                missing_features_json TEXT DEFAULT '[]',
                signal_decision TEXT NOT NULL,
                dispatch_outcome TEXT NOT NULL DEFAULT 'PENDING',
                dispatch_reason TEXT,
                position_id TEXT,
                trade_outcome_pnl REAL,
                trade_exit_reason TEXT,
                created_at_ms INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_ml_pred_model
            ON crypto_ml_predictions (model_id, event_timestamp_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_ml_pred_strat
            ON crypto_ml_predictions (strategy_id, event_timestamp_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_ml_pred_time
            ON crypto_ml_predictions (event_timestamp_ms DESC);
            """)

            # Run migrations for derivatives state
            self._add_column_if_missing(conn, "crypto_derivatives_state", "funding_interval_hours", "INTEGER DEFAULT 8")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "annualized_funding", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "funding_percentile", "REAL DEFAULT 50.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "distance_to_next_funding_mins", "INTEGER DEFAULT 0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "predicted_funding", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "cvd_notional_usd_1m", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "cvd_notional_usd_zscore", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "liquidation_notional_60s", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "liquidation_intensity", "REAL DEFAULT 1.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "liquidation_oi_impact", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "regime", "TEXT DEFAULT 'RANGE'")

            # Run migrations for candidate ledger
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "strategy_id", "TEXT DEFAULT 'STRAT_UNKNOWN'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "strategy_version", "TEXT DEFAULT 'v1.0'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "feature_version", "TEXT DEFAULT 'v1.0'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "parameter_version", "TEXT DEFAULT 'v1.0'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "signal_score", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "expected_edge_bps", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "estimated_cost_bps", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "expected_net_edge_bps", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "regime", "TEXT DEFAULT 'RANGE'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "rejection_codes", "TEXT DEFAULT '[]'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "conversion_rate_applied", "REAL DEFAULT 89.50")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "research_venue", "TEXT DEFAULT 'BINANCE'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "execution_venue", "TEXT DEFAULT 'DELTA_INDIA'")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "signal_decision", "TEXT")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "dispatch_status", "TEXT")
            self._add_column_if_missing(conn, "crypto_candidate_ledger", "dispatch_reason", "TEXT")

            # Run migrations for paper positions
            self._add_column_if_missing(conn, "crypto_paper_positions", "qty_base", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "exit_overshoot_bps", "REAL")
            self._add_column_if_missing(conn, "crypto_paper_positions", "strategy_id", "TEXT DEFAULT 'STRAT_UNKNOWN'")
            self._add_column_if_missing(conn, "crypto_paper_positions", "candidate_id", "TEXT DEFAULT ''")
            self._add_column_if_missing(conn, "crypto_paper_positions", "signal_score", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "expected_edge_bps", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "regime", "TEXT DEFAULT 'RANGE'")
            self._add_column_if_missing(conn, "crypto_paper_positions", "max_hold_ms", "INTEGER")
            self._add_column_if_missing(conn, "crypto_paper_positions", "risk_loss_usd", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "stop_loss_distance_usd", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "desk", "TEXT DEFAULT 'QUANT'")
            self._add_column_if_missing(conn, "crypto_paper_positions", "execution_mode", "TEXT DEFAULT 'LIVE_PAPER'")

            self._add_column_if_missing(conn, "crypto_candidate_ledger", "direction", "TEXT")

            # Run migrations for derivatives state (Spot-Perp CVD divergence)
            self._add_column_if_missing(conn, "crypto_derivatives_state", "spot_cvd_1m", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "spot_cvd_zscore", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "spot_perp_divergence_z", "REAL DEFAULT 0.0")
            self._add_column_if_missing(conn, "crypto_derivatives_state", "spot_perp_divergence_5m_z", "REAL DEFAULT 0.0")

            # Overmind AI Desk Migration (idempotent update preserving historical provenance)
            table_check = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='crypto_paper_positions'").fetchone()
            if table_check:
                conn.execute("UPDATE crypto_paper_positions SET desk = 'OVERMIND' WHERE desk = 'SUPERHUMAN'")
            cand_check = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='crypto_candidate_ledger'").fetchone()
            if cand_check:
                conn.execute("UPDATE crypto_candidate_ledger SET origin = 'OVERMIND' WHERE origin = 'SUPERHUMAN'")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_crypto_candidates_strat_ts "
                    "ON crypto_candidate_ledger (strategy_id, timestamp_ms DESC)"
                )

            conn.commit()

    def count_finalized_minutes(self, symbol: str, market_type: str, start_ms: int, end_ms: int) -> int:
        """Count durably finalized canonical minutes on a bounded UTC interval."""
        with self._get_connection() as conn:
            row = conn.execute("""
                SELECT COUNT(*) FROM crypto_candle_provenance
                WHERE symbol = ? AND market_type = ? AND is_closed = 1
                AND open_time_ms >= ? AND open_time_ms < ?
            """, (symbol, market_type, start_ms, end_ms)).fetchone()
            return int(row[0])

    def upsert_candle(self, c: Candle1m, *, source: str) -> bool:
        """Store one canonical observation. Only accepted observations may update live features."""
        values = (c.open, c.high, c.low, c.close, c.volume, c.quote_volume,
                  c.taker_buy_base_volume, c.taker_buy_quote_volume)
        if not (
            source in ("BINANCE_WS", "BINANCE_REST")
            and c.market_type in ("SPOT", "FUTURES")
            and c.symbol
            and c.open_time_ms > 0 and c.open_time_ms % 60_000 == 0
            and c.close_time_ms == c.open_time_ms + 59_999
            and c.open_time_ms <= c.event_time_ms <= c.received_at_ms + 1_000
            and (not c.is_closed or c.event_time_ms >= c.close_time_ms)
            and (source != "BINANCE_REST" or (c.is_closed and c.received_at_ms > c.close_time_ms))
            and all(isfinite(v) for v in values)
            and 0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
            and c.trades_count >= 0
            and 0 <= c.taker_buy_base_volume <= c.volume
            and 0 <= c.taker_buy_quote_volume <= c.quote_volume
        ):
            return False

        with self._get_connection() as conn:
            change = conn.execute("""
            INSERT INTO crypto_candle_provenance (
                symbol, market_type, open_time_ms, source, is_closed, event_time_ms, received_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, market_type, open_time_ms) DO UPDATE SET
                source = excluded.source,
                is_closed = excluded.is_closed,
                event_time_ms = excluded.event_time_ms,
                received_at_ms = excluded.received_at_ms
            WHERE crypto_candle_provenance.is_closed = 0
              AND (excluded.is_closed = 1 OR (
                excluded.source = crypto_candle_provenance.source
                AND excluded.event_time_ms > crypto_candle_provenance.event_time_ms
              ))
            """, (c.symbol, c.market_type, c.open_time_ms, source, int(c.is_closed),
                  c.event_time_ms, c.received_at_ms))
            if change.rowcount != 1:
                return False

            conn.execute("""
            INSERT INTO crypto_candles_1m (
                symbol, market_type, open_time_ms, close_time_ms,
                open, high, low, close, volume, quote_volume,
                trades_count, taker_buy_base_volume, taker_buy_quote_volume,
                event_time_ms, received_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, market_type, open_time_ms) DO UPDATE SET
                close_time_ms = excluded.close_time_ms,
                open = excluded.open,
                high = excluded.high,
                low = excluded.low,
                close = excluded.close,
                volume = excluded.volume,
                quote_volume = excluded.quote_volume,
                trades_count = excluded.trades_count,
                taker_buy_base_volume = excluded.taker_buy_base_volume,
                taker_buy_quote_volume = excluded.taker_buy_quote_volume,
                event_time_ms = excluded.event_time_ms,
                received_at_ms = excluded.received_at_ms
            """, (
                c.symbol, c.market_type, c.open_time_ms, c.close_time_ms,
                c.open, c.high, c.low, c.close, c.volume, c.quote_volume,
                c.trades_count, c.taker_buy_base_volume, c.taker_buy_quote_volume,
                c.event_time_ms, c.received_at_ms
            ))
            return True

    def update_feed_status(self, status: FeedStatus):
        with self._get_connection() as conn:
            conn.execute("""
            INSERT INTO crypto_feed_status (
                feed_name, symbol, state, last_event_time_ms,
                last_received_time_ms, gap_count, quarantine_reason, updated_at_iso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(feed_name, symbol) DO UPDATE SET
                state = excluded.state,
                last_event_time_ms = excluded.last_event_time_ms,
                last_received_time_ms = excluded.last_received_time_ms,
                gap_count = excluded.gap_count,
                quarantine_reason = excluded.quarantine_reason,
                updated_at_iso = excluded.updated_at_iso
            """, (
                status.feed_name, status.symbol, status.state.value,
                status.last_event_time_ms, status.last_received_time_ms,
                status.gap_count, status.quarantine_reason, status.updated_at_iso
            ))
            conn.commit()

    def update_feed_statuses_batch(self, statuses: List[FeedStatus]):
        """Batch-persist dirty feed statuses in a single SQLite commit."""
        if not statuses:
            return
        rows = [
            (
                s.feed_name, s.symbol, s.state.value,
                s.last_event_time_ms, s.last_received_time_ms,
                s.gap_count, s.quarantine_reason, s.updated_at_iso,
            )
            for s in statuses
        ]
        with self._get_connection() as conn:
            conn.executemany("""
            INSERT INTO crypto_feed_status (
                feed_name, symbol, state, last_event_time_ms,
                last_received_time_ms, gap_count, quarantine_reason, updated_at_iso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(feed_name, symbol) DO UPDATE SET
                state = excluded.state,
                last_event_time_ms = excluded.last_event_time_ms,
                last_received_time_ms = excluded.last_received_time_ms,
                gap_count = excluded.gap_count,
                quarantine_reason = excluded.quarantine_reason,
                updated_at_iso = excluded.updated_at_iso
            """, rows)
            conn.commit()

    def get_latest_candles(self, symbol: str, market_type: str = "SPOT", limit: int = 100) -> List[dict]:
        with self._get_connection() as conn:
            cur = conn.execute("""
            SELECT * FROM crypto_candles_1m
            WHERE symbol = ? AND market_type = ?
            ORDER BY open_time_ms DESC
            LIMIT ?
            """, (symbol.upper(), market_type.upper(), limit))
            rows = cur.fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_all_feed_statuses(self) -> List[dict]:
        with self._get_connection() as conn:
            cur = conn.execute("SELECT * FROM crypto_feed_status ORDER BY feed_name, symbol")
            return [dict(r) for r in cur.fetchall()]

    def upsert_derivatives_state(self, s: DerivativesState):
        with self._get_connection() as conn:
            conn.execute("""
            INSERT INTO crypto_derivatives_state (
                symbol, mark_price, index_price, basis_bps,
                open_interest, funding_rate, funding_interval_hours,
                annualized_funding, funding_zscore_7d, funding_percentile,
                distance_to_next_funding_mins, predicted_funding,
                cvd_1m, cvd_notional_usd_1m, cvd_notional_usd_zscore,
                spot_cvd_1m, spot_cvd_zscore, spot_perp_divergence_z, spot_perp_divergence_5m_z,
                taker_buy_ratio_1m, liquidation_notional_60s,
                liquidation_intensity, liquidation_oi_impact,
                regime, quarantine_state, state_time_ms, created_at_iso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, state_time_ms) DO UPDATE SET
                mark_price = excluded.mark_price,
                index_price = excluded.index_price,
                basis_bps = excluded.basis_bps,
                open_interest = excluded.open_interest,
                funding_rate = excluded.funding_rate,
                funding_interval_hours = excluded.funding_interval_hours,
                annualized_funding = excluded.annualized_funding,
                funding_zscore_7d = excluded.funding_zscore_7d,
                funding_percentile = excluded.funding_percentile,
                distance_to_next_funding_mins = excluded.distance_to_next_funding_mins,
                predicted_funding = excluded.predicted_funding,
                cvd_1m = excluded.cvd_1m,
                cvd_notional_usd_1m = excluded.cvd_notional_usd_1m,
                cvd_notional_usd_zscore = excluded.cvd_notional_usd_zscore,
                spot_cvd_1m = excluded.spot_cvd_1m,
                spot_cvd_zscore = excluded.spot_cvd_zscore,
                spot_perp_divergence_z = excluded.spot_perp_divergence_z,
                spot_perp_divergence_5m_z = excluded.spot_perp_divergence_5m_z,
                taker_buy_ratio_1m = excluded.taker_buy_ratio_1m,
                liquidation_notional_60s = excluded.liquidation_notional_60s,
                liquidation_intensity = excluded.liquidation_intensity,
                liquidation_oi_impact = excluded.liquidation_oi_impact,
                regime = excluded.regime,
                quarantine_state = excluded.quarantine_state,
                created_at_iso = excluded.created_at_iso
            """, (
                s.symbol, s.mark_price, s.index_price, s.basis_bps,
                s.open_interest, s.funding_rate, s.funding_interval_hours,
                s.annualized_funding, s.funding_zscore_7d, s.funding_percentile,
                s.distance_to_next_funding_mins, s.predicted_funding,
                s.cvd_1m, s.cvd_notional_usd_1m, s.cvd_notional_usd_zscore,
                getattr(s, "spot_cvd_1m", 0.0), getattr(s, "spot_cvd_zscore", 0.0), getattr(s, "spot_perp_divergence_z", 0.0),
                getattr(s, "spot_perp_divergence_5m_z", 0.0),
                s.taker_buy_ratio_1m, s.liquidation_notional_60s,
                s.liquidation_intensity, s.liquidation_oi_impact,
                s.regime, s.quarantine_state,
                s.state_time_ms, s.created_at_iso
            ))
            conn.commit()

    def get_latest_derivatives_states(self, symbol: str, limit: int = 50) -> List[dict]:
        with self._get_connection() as conn:
            cur = conn.execute("""
            SELECT * FROM crypto_derivatives_state
            WHERE symbol = ?
            ORDER BY state_time_ms DESC
            LIMIT ?
            """, (symbol.upper(), limit))
            rows = cur.fetchall()
            return [dict(r) for r in reversed(rows)]

    def insert_candidate(self, c: CandidateRecord):
        sig_decision = c.decision
        disp_status = "PENDING" if c.decision == "ACCEPT" else "NOT_DISPATCHED"
        with self._get_connection() as conn:
            conn.execute("""
            INSERT INTO crypto_candidate_ledger (
                candidate_id, timestamp_ms, symbol, origin,
                strategy_id, strategy_version, feature_version, parameter_version,
                engine_version, model_version, signal_version,
                decision, decision_reason, signal_score,
                expected_edge_bps, estimated_cost_bps, expected_net_edge_bps,
                regime, rejection_codes, conversion_rate_applied,
                research_venue, execution_venue,
                hypothetical_entry, hypothetical_exit, hypothetical_pnl,
                actual_paper_entry, actual_paper_exit, actual_pnl,
                created_at_iso, signal_decision, dispatch_status, direction
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(candidate_id) DO UPDATE SET
                decision = excluded.decision,
                decision_reason = excluded.decision_reason,
                signal_score = excluded.signal_score,
                expected_edge_bps = excluded.expected_edge_bps,
                estimated_cost_bps = excluded.estimated_cost_bps,
                expected_net_edge_bps = excluded.expected_net_edge_bps,
                regime = excluded.regime,
                rejection_codes = excluded.rejection_codes,
                conversion_rate_applied = excluded.conversion_rate_applied,
                hypothetical_entry = excluded.hypothetical_entry,
                hypothetical_exit = excluded.hypothetical_exit,
                hypothetical_pnl = excluded.hypothetical_pnl,
                actual_paper_entry = excluded.actual_paper_entry,
                actual_paper_exit = excluded.actual_paper_exit,
                actual_pnl = excluded.actual_pnl,
                signal_decision = COALESCE(crypto_candidate_ledger.signal_decision, excluded.signal_decision),
                dispatch_status = COALESCE(crypto_candidate_ledger.dispatch_status, excluded.dispatch_status)
            """, (
                c.candidate_id, c.timestamp_ms, c.symbol, c.origin,
                c.strategy_id, c.strategy_version, c.feature_version, c.parameter_version,
                c.engine_version, c.model_version, c.signal_version,
                c.decision, c.decision_reason, c.signal_score,
                c.expected_edge_bps, c.estimated_cost_bps, c.expected_net_edge_bps,
                c.regime, json.dumps(c.rejection_codes), c.conversion_rate_applied,
                c.research_venue, c.execution_venue,
                c.hypothetical_entry, c.hypothetical_exit, c.hypothetical_pnl,
                c.actual_paper_entry, c.actual_paper_exit, c.actual_pnl,
                c.created_at_iso, sig_decision, disp_status, c.direction
            ))
            conn.commit()

    def insert_candidates_batch(self, candidates: List[CandidateRecord]):
        """Persist multiple candidate records in a single SQLite transaction."""
        if not candidates:
            return
        rows = [
            (
                c.candidate_id, c.timestamp_ms, c.symbol, c.origin,
                c.strategy_id, c.strategy_version, c.feature_version, c.parameter_version,
                c.engine_version, c.model_version, c.signal_version,
                c.decision, c.decision_reason, c.signal_score,
                c.expected_edge_bps, c.estimated_cost_bps, c.expected_net_edge_bps,
                c.regime, json.dumps(c.rejection_codes), c.conversion_rate_applied,
                c.research_venue, c.execution_venue,
                c.hypothetical_entry, c.hypothetical_exit, c.hypothetical_pnl,
                c.actual_paper_entry, c.actual_paper_exit, c.actual_pnl,
                c.created_at_iso, c.decision,
                "PENDING" if c.decision == "ACCEPT" else "NOT_DISPATCHED", c.direction,
            )
            for c in candidates
        ]
        with self._get_connection() as conn:
            conn.executemany("""
            INSERT INTO crypto_candidate_ledger (
                candidate_id, timestamp_ms, symbol, origin,
                strategy_id, strategy_version, feature_version, parameter_version,
                engine_version, model_version, signal_version,
                decision, decision_reason, signal_score,
                expected_edge_bps, estimated_cost_bps, expected_net_edge_bps,
                regime, rejection_codes, conversion_rate_applied,
                research_venue, execution_venue,
                hypothetical_entry, hypothetical_exit, hypothetical_pnl,
                actual_paper_entry, actual_paper_exit, actual_pnl,
                created_at_iso, signal_decision, dispatch_status, direction
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(candidate_id) DO UPDATE SET
                decision = excluded.decision,
                decision_reason = excluded.decision_reason,
                signal_score = excluded.signal_score,
                expected_edge_bps = excluded.expected_edge_bps,
                estimated_cost_bps = excluded.estimated_cost_bps,
                expected_net_edge_bps = excluded.expected_net_edge_bps,
                regime = excluded.regime,
                rejection_codes = excluded.rejection_codes,
                conversion_rate_applied = excluded.conversion_rate_applied,
                hypothetical_entry = excluded.hypothetical_entry,
                hypothetical_exit = excluded.hypothetical_exit,
                hypothetical_pnl = excluded.hypothetical_pnl,
                actual_paper_entry = excluded.actual_paper_entry,
                actual_paper_exit = excluded.actual_paper_exit,
                actual_pnl = excluded.actual_pnl,
                signal_decision = COALESCE(crypto_candidate_ledger.signal_decision, excluded.signal_decision),
                dispatch_status = COALESCE(crypto_candidate_ledger.dispatch_status, excluded.dispatch_status)
            """, rows)
            conn.commit()

    def get_candidates(self, symbol: Optional[str] = None, limit: int = 50) -> List[dict]:
        with self._get_connection() as conn:
            if symbol:
                cur = conn.execute("""
                SELECT * FROM crypto_candidate_ledger
                WHERE symbol = ?
                ORDER BY timestamp_ms DESC
                LIMIT ?
                """, (symbol.upper(), limit))
            else:
                cur = conn.execute("""
                SELECT * FROM crypto_candidate_ledger
                ORDER BY timestamp_ms DESC
                LIMIT ?
                """, (limit,))
            return [dict(r) for r in cur.fetchall()]

    def record_paper_evaluation_cycle(self, cycle_minute_ms, desk, symbol, state):
        states = ("STARTED", "EVALUATED", "MISSING_BOOK", "BOOK_UNAVAILABLE", "MISSING_DERIVATIVES")
        if type(cycle_minute_ms) is not int or cycle_minute_ms <= 0 or cycle_minute_ms % 60000:
            raise ValueError("Evaluation cycle must have a real UTC minute")
        if desk not in ("QUANT", "OVERMIND") or state not in states:
            raise ValueError("Invalid paper cycle state")
        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO crypto_paper_evaluation_cycles VALUES (?,?,?,?)
                ON CONFLICT(cycle_minute_ms,desk,symbol) DO UPDATE SET state=excluded.state
                WHERE crypto_paper_evaluation_cycles.state='STARTED' OR excluded.state='EVALUATED'
            """, (cycle_minute_ms, desk, symbol, state))
            if state == "STARTED":
                conn.execute("DELETE FROM crypto_paper_evaluation_cycles WHERE cycle_minute_ms<?",
                             (cycle_minute_ms - 8*86400000,))
            conn.commit()

    def get_paper_evaluation_cycles(self, start_ms, end_ms):
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT desk,symbol,state,COUNT(*) AS observed
                FROM crypto_paper_evaluation_cycles
                WHERE cycle_minute_ms>=? AND cycle_minute_ms<?
                GROUP BY desk,symbol,state ORDER BY desk,symbol,state
            """, (start_ms, end_ms)).fetchall()
        return {"scope": "OBSERVED_STARTED_EVALUATION_CYCLES_ONLY",
                "unobserved_cycles": None, "start_ms": start_ms, "end_ms": end_ms,
                "observed_states": [dict(r) for r in rows]}

    def get_s5_observation_counts(self, start_ms: int, end_ms: int) -> dict:
        """Observed canonical hour decisions, not an inferred opportunity denominator."""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT c.candidate_id, c.symbol, c.signal_decision, c.decision,
                       c.dispatch_status, c.dispatch_reason, c.rejection_codes,
                       EXISTS (
                           SELECT 1 FROM crypto_paper_positions p
                           JOIN crypto_paper_entry_receipts r ON r.position_id=p.position_id
                           WHERE p.candidate_id=c.candidate_id AND p.execution_mode='LIVE_PAPER'
                           AND p.desk='QUANT' AND p.symbol=c.symbol AND p.qty_base>0
                       ) AS has_fill
                FROM crypto_candidate_ledger c
                WHERE c.strategy_id='STRAT_QUANT_HTF_SQUEEZE_V1' AND c.origin='QUANT'
                  AND c.timestamp_ms >= ? AND c.timestamp_ms < ?
            """, (start_ms, end_ms)).fetchall()
        counts = {k: 0 for k in (
            "signal_rejected", "risk_rejected", "limit_expired", "execution_failed",
            "fill_receipt_verified", "accepted_unverified", "unknown",
        )}
        reasons: Dict[str, int] = {}
        diagnostics = 0
        canonical = 0
        for row in rows:
            prefix = "CAND-S5-HOUR-" + row["symbol"] + "-"
            ident = row["candidate_id"]
            hour = ident[len(prefix):] if ident.startswith(prefix) else ""
            if not hour.isascii() or not hour.isdecimal() or len(hour) != 13 or int(hour) % 3600000 != 0:
                diagnostics += 1
                continue
            canonical += 1
            signal = row["signal_decision"] or row["decision"]
            dispatch = row["dispatch_status"] or "NOT_DISPATCHED"
            if row["has_fill"] and signal == "ACCEPT":
                group = "fill_receipt_verified"
            elif signal == "REJECT" and dispatch == "NOT_DISPATCHED":
                group = "signal_rejected"
                try:
                    codes = json.loads(row["rejection_codes"] or "[]")
                    first = codes[0] if isinstance(codes, list) and codes else None
                except (TypeError, ValueError):
                    first = None
                if isinstance(first, str) and first.startswith("REJECT_") and len(first) <= 80:
                    reasons[first] = reasons.get(first, 0) + 1
            elif signal == "ACCEPT":
                group = {"REJECTED": "risk_rejected", "EXPIRED": "limit_expired",
                         "FAILED": "execution_failed"}.get(dispatch, "accepted_unverified")
            else:
                group = "unknown"
            counts[group] += 1
        return {
            "evidence_scope": "OBSERVED_CANONICAL_S5_DECISIONS_ONLY",
            "start_ms": start_ms, "end_ms": end_ms,
            "canonical_observations": canonical, "non_canonical_rows_excluded": diagnostics,
            "eligible_opportunities": None, "counts": counts, "market_signal_rejection_codes": reasons,
        }

    def get_candidate_by_id(self, candidate_id: str) -> Optional[dict]:
        with self._get_connection() as conn:
            cur = conn.execute("SELECT * FROM crypto_candidate_ledger WHERE candidate_id = ?", (candidate_id,))
            row = cur.fetchone()
            return dict(row) if row else None


    def init_paper_tables(self):
        """Create paper trading tables (idempotent, called at engine startup)."""
        with self._get_connection() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS crypto_paper_positions (
                position_id       TEXT PRIMARY KEY,
                symbol            TEXT NOT NULL,
                direction         TEXT NOT NULL,
                notional_usdt     REAL NOT NULL,
                leverage          INTEGER NOT NULL,
                entry_price       REAL NOT NULL,
                entry_slippage_bps REAL NOT NULL,
                entry_fee_usdt    REAL NOT NULL,
                margin_usdt       REAL NOT NULL,
                mark_price        REAL NOT NULL DEFAULT 0,
                unrealised_pnl    REAL NOT NULL DEFAULT 0,
                funding_paid_usdt REAL NOT NULL DEFAULT 0,
                total_fees_usdt   REAL NOT NULL DEFAULT 0,
                exit_price        REAL,
                exit_slippage_bps REAL,
                exit_fee_usdt     REAL,
                realised_pnl      REAL,
                exit_reason       TEXT,
                status            TEXT NOT NULL DEFAULT 'OPEN',
                stop_loss_price   REAL,
                take_profit_price REAL,
                opened_at_ms      INTEGER NOT NULL,
                closed_at_ms      INTEGER,
                last_funding_at_ms INTEGER NOT NULL,
                strategy_id       TEXT DEFAULT 'STRAT_UNKNOWN',
                candidate_id      TEXT DEFAULT '',
                signal_score      REAL DEFAULT 0.0,
                expected_edge_bps REAL DEFAULT 0.0,
                regime            TEXT DEFAULT 'RANGE',
                max_hold_ms       INTEGER,
                risk_loss_usd     REAL DEFAULT 0.0,
                stop_loss_distance_usd REAL DEFAULT 0.0,
                desk              TEXT NOT NULL DEFAULT 'QUANT',
                defense_stress_streak_s INTEGER DEFAULT 0,
                defense_tier1_applied INTEGER DEFAULT 0,
                execution_mode    TEXT NOT NULL DEFAULT 'LIVE_PAPER',
                qty_base          REAL DEFAULT 0.0,
                exit_overshoot_bps REAL
            );

            CREATE INDEX IF NOT EXISTS idx_paper_pos_symbol_status
            ON crypto_paper_positions (symbol, status, opened_at_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_paper_pos_desk
            ON crypto_paper_positions (desk, status, opened_at_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_paper_pos_status_opened
            ON crypto_paper_positions (status, opened_at_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_paper_pos_cand
            ON crypto_paper_positions (candidate_id);

            CREATE TABLE IF NOT EXISTS crypto_paper_equity_marks (
                desk TEXT NOT NULL,
                observed_bucket_ms INTEGER NOT NULL,
                equity_usdt REAL NOT NULL,
                PRIMARY KEY(desk, observed_bucket_ms)
            );
            CREATE TABLE IF NOT EXISTS crypto_paper_equity_high_water (
                desk TEXT PRIMARY KEY,
                high_water_usdt REAL NOT NULL,
                observed_at_ms INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS crypto_paper_epoch_high_water (
                desk TEXT NOT NULL,
                epoch_start_ms INTEGER NOT NULL,
                high_water_usdt REAL NOT NULL,
                observed_at_ms INTEGER NOT NULL,
                PRIMARY KEY(desk, epoch_start_ms)
            );

            CREATE TABLE IF NOT EXISTS crypto_paper_entry_receipts (
                intent_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                position_id TEXT NOT NULL UNIQUE,
                receipt_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS crypto_paper_funding_receipts (
                position_id TEXT NOT NULL,
                funding_time_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                qty_base REAL NOT NULL CHECK(qty_base>0),
                mark_price REAL NOT NULL CHECK(mark_price>0),
                funding_rate REAL NOT NULL,
                charge_usdt REAL NOT NULL,
                PRIMARY KEY(position_id,funding_time_ms)
            );

            CREATE TABLE IF NOT EXISTS crypto_paper_exit_intents (
                position_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL
            );
            -- Keep the prior release's two-column intent INSERT valid on rollback.
            CREATE TABLE IF NOT EXISTS crypto_paper_stop_triggers (
                position_id TEXT PRIMARY KEY,
                stop_trigger REAL
            );
            CREATE TABLE IF NOT EXISTS crypto_paper_exit_receipts (
                position_id TEXT NOT NULL,
                event_ms INTEGER NOT NULL,
                update_id INTEGER NOT NULL,
                received_ms INTEGER NOT NULL,
                qty REAL NOT NULL CHECK(qty > 0),
                notional REAL NOT NULL CHECK(notional > 0),
                fee REAL NOT NULL CHECK(fee >= 0),
                levels_json TEXT NOT NULL,
                PRIMARY KEY(position_id, event_ms, update_id)
            );
            -- Receipt keys and the original eight-column fill records stay unchanged.
            -- No benchmark is invented for pre-migration fills.
            CREATE TABLE IF NOT EXISTS crypto_paper_exit_quotes (
                position_id TEXT NOT NULL,
                event_ms INTEGER NOT NULL,
                update_id INTEGER NOT NULL,
                mid_price REAL NOT NULL CHECK(mid_price>0),
                stop_trigger REAL,
                PRIMARY KEY(position_id, event_ms, update_id),
                FOREIGN KEY(position_id, event_ms, update_id)
                    REFERENCES crypto_paper_exit_receipts(position_id, event_ms, update_id)
            );

            CREATE TABLE IF NOT EXISTS crypto_shadow_orders (
                shadow_order_id   TEXT PRIMARY KEY,
                client_order_id   TEXT NOT NULL,
                desk              TEXT NOT NULL DEFAULT 'QUANT',
                symbol            TEXT NOT NULL,
                side              TEXT NOT NULL,
                order_type        TEXT NOT NULL,
                notional_usdt     REAL NOT NULL,
                contracts         INTEGER NOT NULL,
                quantized_qty_base REAL NOT NULL,
                mark_price        REAL NOT NULL,
                testnet_fill_price REAL,
                ack_latency_ms    REAL NOT NULL,
                exchange_order_id TEXT,
                reported_fee_inr  REAL DEFAULT 0.0,
                statutory_tds_inr REAL DEFAULT 0.0,
                status            TEXT NOT NULL,
                error_reason      TEXT,
                created_at_ms     INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_crypto_shadow_time
            ON crypto_shadow_orders (symbol, created_at_ms DESC);

            CREATE INDEX IF NOT EXISTS idx_crypto_shadow_desk
            ON crypto_shadow_orders (desk, created_at_ms DESC);
            """)

            # Run migrations for paper positions
            self._add_column_if_missing(conn, "crypto_paper_positions", "exit_slippage_usdt", "REAL")
            self._add_column_if_missing(conn, "crypto_paper_positions", "exit_gap_usdt", "REAL")
            self._add_column_if_missing(conn, "crypto_paper_positions", "defense_stress_streak_s", "INTEGER DEFAULT 0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "defense_tier1_applied", "INTEGER DEFAULT 0")
            self._add_column_if_missing(conn, "crypto_paper_positions", "execution_mode", "TEXT DEFAULT 'LIVE_PAPER'")
            self._add_column_if_missing(conn, "crypto_paper_positions", "qty_base", "REAL DEFAULT 0.0")

            # Run migrations for order recovery ledger
            self._add_column_if_missing(conn, "crypto_order_recovery_ledger", "execution_mode", "TEXT DEFAULT 'LIVE'")

            conn.commit()

    def upsert_paper_position(self, p: dict, *, connection=None):
        payload = dict(p)
        payload.setdefault("strategy_id", "STRAT_UNKNOWN")
        payload.setdefault("candidate_id", "")
        payload.setdefault("signal_score", 0.0)
        payload.setdefault("expected_edge_bps", 0.0)
        payload.setdefault("regime", "RANGE")
        payload.setdefault("max_hold_ms", None)
        payload.setdefault("risk_loss_usd", 0.0)
        payload.setdefault("stop_loss_distance_usd", 0.0)
        payload.setdefault("desk", "QUANT")
        payload.setdefault("defense_stress_streak_s", 0)
        payload.setdefault("defense_tier1_applied", 0)
        payload.setdefault("execution_mode", "LIVE_PAPER")
        payload.setdefault("exit_overshoot_bps", None)
        if "qty_base" not in payload or payload["qty_base"] is None:
            ep = float(payload.get("entry_price") or 0.0)
            n_usd = float(payload.get("notional_usdt") or 0.0)
            payload["qty_base"] = (n_usd / ep) if ep > 0 else 0.0

        with (nullcontext(connection) if connection is not None else self._get_connection()) as conn:
            conn.execute("""
            INSERT INTO crypto_paper_positions (
                position_id, symbol, direction, notional_usdt, leverage,
                entry_price, entry_slippage_bps, entry_fee_usdt, margin_usdt,
                mark_price, unrealised_pnl, funding_paid_usdt, total_fees_usdt,
                exit_price, exit_slippage_bps, exit_fee_usdt, realised_pnl,
                exit_reason, status, stop_loss_price, take_profit_price,
                opened_at_ms, closed_at_ms, last_funding_at_ms,
                strategy_id, candidate_id, signal_score, expected_edge_bps,
                regime, max_hold_ms, risk_loss_usd, stop_loss_distance_usd,
                desk, defense_stress_streak_s, defense_tier1_applied,
                execution_mode, qty_base, exit_overshoot_bps
            ) VALUES (
                :position_id, :symbol, :direction, :notional_usdt, :leverage,
                :entry_price, :entry_slippage_bps, :entry_fee_usdt, :margin_usdt,
                :mark_price, :unrealised_pnl, :funding_paid_usdt, :total_fees_usdt,
                :exit_price, :exit_slippage_bps, :exit_fee_usdt, :realised_pnl,
                :exit_reason, :status, :stop_loss_price, :take_profit_price,
                :opened_at_ms, :closed_at_ms, :last_funding_at_ms,
                :strategy_id, :candidate_id, :signal_score, :expected_edge_bps,
                :regime, :max_hold_ms, :risk_loss_usd, :stop_loss_distance_usd,
                :desk, :defense_stress_streak_s, :defense_tier1_applied,
                :execution_mode, :qty_base, :exit_overshoot_bps
            )
            ON CONFLICT(position_id) DO UPDATE SET
                mark_price         = excluded.mark_price,
                unrealised_pnl     = excluded.unrealised_pnl,
                funding_paid_usdt  = excluded.funding_paid_usdt,
                total_fees_usdt    = excluded.total_fees_usdt,
                exit_price         = excluded.exit_price,
                exit_slippage_bps  = excluded.exit_slippage_bps,
                exit_fee_usdt      = excluded.exit_fee_usdt,
                realised_pnl       = excluded.realised_pnl,
                exit_reason        = excluded.exit_reason,
                status             = excluded.status,
                stop_loss_price    = excluded.stop_loss_price,
                take_profit_price  = excluded.take_profit_price,
                closed_at_ms       = excluded.closed_at_ms,
                last_funding_at_ms = excluded.last_funding_at_ms,
                desk               = excluded.desk,
                defense_stress_streak_s = excluded.defense_stress_streak_s,
                defense_tier1_applied   = excluded.defense_tier1_applied,
                execution_mode     = excluded.execution_mode,
                qty_base           = excluded.qty_base,
                exit_overshoot_bps = excluded.exit_overshoot_bps
            """, payload)
            if connection is None:
                conn.commit()

    def update_candidate_paper_execution(
        self,
        candidate_id: str,
        entry_price: Optional[float] = None,
        exit_price: Optional[float] = None,
        pnl: Optional[float] = None,
        position_id: Optional[str] = None,
        exit_reason: Optional[str] = None,
        *, connection=None,
    ):
        with (nullcontext(connection) if connection is not None else self._get_connection()) as conn:
            cur = conn.cursor()
            if entry_price is not None:
                cur.execute(
                    "UPDATE crypto_candidate_ledger SET actual_paper_entry = ?, dispatch_status = 'EXECUTED' WHERE candidate_id = ?",
                    (entry_price, candidate_id)
                )
                cur.execute(
                    "UPDATE crypto_ml_predictions SET dispatch_outcome = 'EXECUTED', position_id = COALESCE(?, position_id) WHERE candidate_id = ?",
                    (position_id, candidate_id)
                )
            if exit_price is not None:
                cur.execute(
                    "UPDATE crypto_candidate_ledger SET actual_paper_exit = ?, actual_pnl = ? WHERE candidate_id = ?",
                    (exit_price, pnl, candidate_id)
                )
                cur.execute(
                    "UPDATE crypto_ml_predictions SET trade_outcome_pnl = ?, trade_exit_reason = COALESCE(?, trade_exit_reason) WHERE candidate_id = ?",
                    (pnl, exit_reason, candidate_id)
                )
            if connection is None:
                conn.commit()

    @staticmethod
    def _read_paper_entry_receipt(conn, intent_id, fingerprint):
        row = conn.execute(
            "SELECT fingerprint,receipt_json FROM crypto_paper_entry_receipts WHERE intent_id=?",
            (intent_id,),
        ).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            return {"error": "Paper entry intent does not match original order terms"}
        return {**json.loads(row[1]), "replayed": True}

    def paper_entry_receipt(self, intent_id, fingerprint):
        with self._get_connection() as conn:
            return self._read_paper_entry_receipt(conn, intent_id, fingerprint)

    def record_paper_open(self, intent_id, fingerprint, receipt, *, risk_check=None):
        """Atomically publish position, execution label and idempotency receipt."""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = self._read_paper_entry_receipt(conn, intent_id, fingerprint)
            if prior is not None:
                return prior
            candidate = receipt.get("candidate_id")
            if candidate:
                legacy = conn.execute(
                    "SELECT 1 FROM crypto_paper_positions WHERE candidate_id=? LIMIT 1",
                    (candidate,),
                ).fetchone()
                if legacy is not None:
                    return {"error": "Paper candidate already has a legacy execution"}
            if risk_check is not None:
                rejection = risk_check(conn, receipt)
                if rejection:
                    return {"error": rejection}
            self.upsert_paper_position(receipt, connection=conn)
            if candidate:
                self.update_candidate_paper_execution(candidate, entry_price=receipt["entry_price"],
                                                      position_id=receipt["position_id"], connection=conn)
            conn.execute(
                "INSERT INTO crypto_paper_entry_receipts VALUES (?,?,?,?)",
                (intent_id, fingerprint, receipt["position_id"], json.dumps(receipt, allow_nan=False)),
            )
            return dict(receipt)

    def update_candidate_dispatch_status(
        self,
        candidate_id: str,
        dispatch_status: str,
        dispatch_reason: Optional[str] = None,
    ):
        """Records non-rejection dispatch status (e.g. SHADOW_RECORDED, RESTING, FAILED) without altering signal_decision."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE crypto_candidate_ledger SET dispatch_status = ?, dispatch_reason = COALESCE(?, dispatch_reason) WHERE candidate_id = ?",
                (dispatch_status, dispatch_reason, candidate_id)
            )
            cur.execute(
                "UPDATE crypto_ml_predictions SET dispatch_outcome = ?, dispatch_reason = COALESCE(?, dispatch_reason) WHERE candidate_id = ?",
                (dispatch_status, dispatch_reason, candidate_id)
            )
            conn.commit()

    def update_candidate_rejection(
        self,
        candidate_id: str,
        rejection_reason: str,
    ):
        """Updates candidate ledger with dispatch-level rejection reason for INV-CRYPTO-013 negative proof."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE crypto_candidate_ledger 
                SET signal_decision = COALESCE(signal_decision, decision),
                    decision = 'REJECT', 
                    decision_reason = decision_reason || ' | DISPATCH_REJECT: ' || ?,
                    dispatch_status = 'REJECTED',
                    dispatch_reason = ?
                WHERE candidate_id = ?
                """,
                (rejection_reason, rejection_reason, candidate_id)
            )
            cur.execute(
                "UPDATE crypto_ml_predictions SET dispatch_outcome = 'REJECTED', dispatch_reason = ? WHERE candidate_id = ?",
                (rejection_reason, candidate_id)
            )
            conn.commit()

    def insert_ml_model_history(self, record: dict):
        """Appends a champion/challenger model history record."""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO crypto_ml_model_history (
                    model_id, role, feature_schema_version, training_mode,
                    training_cutoff_ms, n_raw, n_eff, feature_cols_json,
                    validation_metrics_json, cost_stress_metrics_json,
                    promotion_decision, promotion_reason, artifact_path,
                    created_at_ms, created_at_iso
                ) VALUES (
                    :model_id, :role, :feature_schema_version, :training_mode,
                    :training_cutoff_ms, :n_raw, :n_eff, :feature_cols_json,
                    :validation_metrics_json, :cost_stress_metrics_json,
                    :promotion_decision, :promotion_reason, :artifact_path,
                    :created_at_ms, :created_at_iso
                )
                """,
                record,
            )
            conn.commit()

    def get_ml_model_history(self, limit: int = 50) -> List[dict]:
        with self._get_connection() as conn:
            cur = conn.execute(
                "SELECT * FROM crypto_ml_model_history ORDER BY created_at_ms DESC, id DESC LIMIT ?",
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    def upsert_ml_prediction(self, record: dict):
        """Stores a structured non-blocking ML shadow prediction record."""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO crypto_ml_predictions (
                    candidate_id, strategy_id, symbol, direction, event_timestamp_ms,
                    model_id, feature_schema_version, prediction_probability, threshold,
                    ml_recommendation, feature_quality_status, missing_features_json,
                    signal_decision, dispatch_outcome, dispatch_reason,
                    position_id, trade_outcome_pnl, trade_exit_reason, created_at_ms
                ) VALUES (
                    :candidate_id, :strategy_id, :symbol, :direction, :event_timestamp_ms,
                    :model_id, :feature_schema_version, :prediction_probability, :threshold,
                    :ml_recommendation, :feature_quality_status, :missing_features_json,
                    :signal_decision, :dispatch_outcome, :dispatch_reason,
                    :position_id, :trade_outcome_pnl, :trade_exit_reason, :created_at_ms
                )
                ON CONFLICT(candidate_id) DO UPDATE SET
                    dispatch_outcome = COALESCE(crypto_ml_predictions.dispatch_outcome, excluded.dispatch_outcome),
                    position_id = COALESCE(crypto_ml_predictions.position_id, excluded.position_id),
                    trade_outcome_pnl = COALESCE(crypto_ml_predictions.trade_outcome_pnl, excluded.trade_outcome_pnl),
                    trade_exit_reason = COALESCE(crypto_ml_predictions.trade_exit_reason, excluded.trade_exit_reason)
                """,
                record,
            )
            conn.commit()

    def get_ml_predictions(
        self,
        model_id: Optional[str] = None,
        strategy_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[dict]:
        with self._get_connection() as conn:
            clauses, params = [], []
            if model_id:
                clauses.append("model_id = ?")
                params.append(model_id)
            if strategy_id:
                clauses.append("strategy_id = ?")
                params.append(strategy_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            cur = conn.execute(
                f"SELECT * FROM crypto_ml_predictions {where} ORDER BY event_timestamp_ms DESC LIMIT ?",
                params,
            )
            return [dict(r) for r in cur.fetchall()]

    def get_paper_positions(
        self,
        symbol: Optional[str] = None,
        status: Optional[str] = None,
        desk: Optional[str] = None,
        version: Optional[str] = None,
        execution_mode: Optional[str] = "LIVE_PAPER",
        exclude_test: bool = True,
        limit: int = 100,
        epoch: Optional[str] = None,
    ) -> List[dict]:
        """Pass limit=-1 for complete ledger accounting, independent of UI pagination."""
        with self._get_connection() as conn:
            clauses = []
            params: list = []
            if execution_mode and execution_mode.upper() != "ALL":
                clauses.append("execution_mode = ?")
                params.append(execution_mode.upper())
            if exclude_test:
                clauses.append("(exit_reason IS NULL OR exit_reason NOT IN ('TEST_CLOSE', 'TEST_DISPATCH'))")
            if symbol:
                clauses.append("symbol = ?")
                params.append(symbol.upper())
            if status:
                s_up = status.upper()
                if s_up in ("TERMINATED", "ALL_CLOSED"):
                    clauses.append("status IN ('CLOSED', 'LIQUIDATED')")
                else:
                    clauses.append("status = ?")
                    params.append(s_up)
            if desk and desk.upper() != "ALL":
                d_up = desk.upper()
                if d_up in ("OVERMIND", "OVERMIND_AI", "SUPERHUMAN"):
                    clauses.append("desk IN ('OVERMIND', 'SUPERHUMAN', 'OVERMIND_AI')")
                else:
                    clauses.append("desk = ?")
                    params.append(d_up)
            if version and version.upper() == "V2":
                clauses.append("opened_at_ms >= 1791268500000")
            elif version and version.upper() == "V1":
                clauses.append("opened_at_ms < 1791268500000")
            if epoch is not None:
                horizon = normalize_horizon(epoch)
                if horizon == "ROLLING_100":
                    raise ValueError("Rolling windows require closed-trade filtering in readiness")
                start, end = EPOCH_BOUNDS.get(horizon, (None, None))
                if start is not None:
                    clauses.append("opened_at_ms >= ?")
                    params.append(start)
                if end is not None:
                    clauses.append("opened_at_ms < ?")
                    params.append(end)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            cur = conn.execute(
                f"""SELECT p.*,
                    CASE WHEN p.status IN ('OPEN','EXIT_PENDING') THEN COALESCE((SELECT SUM(r.qty)
                        FROM crypto_paper_exit_receipts r WHERE r.position_id=p.position_id),0)
                        ELSE 0.0 END AS exited_qty_base,
                    CASE WHEN p.status IN ('OPEN','EXIT_PENDING') THEN COALESCE((SELECT SUM(r.notional)
                        FROM crypto_paper_exit_receipts r WHERE r.position_id=p.position_id),0)
                        ELSE 0.0 END AS exit_receipt_notional,
                    CASE WHEN p.status IN ('OPEN','EXIT_PENDING') THEN COALESCE((SELECT SUM(r.fee)
                        FROM crypto_paper_exit_receipts r WHERE r.position_id=p.position_id),0)
                        ELSE 0.0 END AS exit_receipt_fees,
                    CASE WHEN p.status IN ('OPEN','EXIT_PENDING') THEN max(0.0,
                        COALESCE(NULLIF(p.qty_base,0), p.notional_usdt / NULLIF(p.entry_price,0), 0)
                        - COALESCE((SELECT SUM(r.qty) FROM crypto_paper_exit_receipts r WHERE r.position_id=p.position_id),0))
                    ELSE 0.0 END AS remaining_qty_base
                    FROM crypto_paper_positions p {where} """
                f"ORDER BY opened_at_ms DESC LIMIT ?",
                params,
            )
            return [dict(r) for r in cur.fetchall()]

    @staticmethod
    def _record_epoch_peak(conn, desk, observed_ms, equity_usdt):
        start = max((s for s in EPOCH_STARTS.values() if s <= observed_ms), default=0)
        conn.execute("""
            INSERT INTO crypto_paper_epoch_high_water VALUES (?,?,?,?)
            ON CONFLICT(desk,epoch_start_ms) DO UPDATE SET
                high_water_usdt=excluded.high_water_usdt, observed_at_ms=excluded.observed_at_ms
            WHERE excluded.high_water_usdt > crypto_paper_epoch_high_water.high_water_usdt
        """, (desk, start, equity_usdt, observed_ms))

    def record_verified_paper_equity(self, desk, observed_ms, equity_usdt):
        desk = "OVERMIND" if desk in ("OVERMIND_AI", "SUPERHUMAN") else desk
        if (desk not in ("QUANT", "OVERMIND") or type(observed_ms) is not int
                or observed_ms <= 0 or not isfinite(equity_usdt)):
            raise ValueError("Verified paper equity requires a finite value and exact desk and clock")
        bucket = observed_ms // 60000 * 60000
        cutoff = bucket - 8 * 86400000
        with self._get_connection() as conn:
            conn.execute("INSERT OR IGNORE INTO crypto_paper_equity_marks VALUES (?,?,?)",
                         (desk, bucket, equity_usdt))
            # Preserve exact intraminute peaks, even below a prior epoch's lifetime record.
            self._record_epoch_peak(conn, desk, observed_ms, equity_usdt)
            # Protect legacy evidence before either lifetime replacement or mark pruning.
            prior = conn.execute("""
                SELECT observed_at_ms,high_water_usdt FROM crypto_paper_equity_high_water
                WHERE desk=? AND high_water_usdt < ?
            """, (desk, equity_usdt)).fetchone()
            if prior:
                self._record_epoch_peak(conn, desk, *prior)
            expiring = conn.execute("""
                SELECT observed_bucket_ms,equity_usdt FROM crypto_paper_equity_marks
                WHERE desk=? AND observed_bucket_ms<?
            """, (desk, cutoff))
            legacy_peaks = {}
            for stamp, value in expiring:
                # A legacy minute spanning a release has no exact epoch attribution.
                if any(stamp < s < stamp + 60000 for s in EPOCH_STARTS.values()):
                    continue
                start = max((s for s in EPOCH_STARTS.values() if s <= stamp), default=0)
                if start not in legacy_peaks or value > legacy_peaks[start][1]:
                    legacy_peaks[start] = (stamp, value)
            for stamp, value in legacy_peaks.values():
                self._record_epoch_peak(conn, desk, stamp, value)
            conn.execute("""
                INSERT INTO crypto_paper_equity_high_water VALUES (?,?,?)
                ON CONFLICT(desk) DO UPDATE SET
                    high_water_usdt=excluded.high_water_usdt, observed_at_ms=excluded.observed_at_ms
                WHERE excluded.high_water_usdt > crypto_paper_equity_high_water.high_water_usdt
            """, (desk, equity_usdt, observed_ms))
            # Bound our new telemetry only. All trades and receipts remain untouched.
            conn.execute("DELETE FROM crypto_paper_equity_marks WHERE desk=? AND observed_bucket_ms<?",
                         (desk, cutoff))
            conn.commit()

    def get_paper_equity_evidence(self, desk, now_ms, since_ms: Optional[int] = None, current_equity=None):
        desk = "OVERMIND" if desk in ("OVERMIND_AI", "SUPERHUMAN") else desk
        if current_equity is not None and not isfinite(current_equity):
            raise ValueError("Current paper equity must be finite")
        day_anchor = now_ms - 86400000
        with self._get_connection() as conn:
            if since_ms is None:
                peak_row = conn.execute("""
                    SELECT high_water_usdt FROM crypto_paper_equity_high_water
                    WHERE desk=? AND observed_at_ms<=?
                """, (desk, now_ms)).fetchone()
                peak_val = peak_row[0] if peak_row else None
            else:
                hw_row = conn.execute("""
                    SELECT high_water_usdt FROM crypto_paper_equity_high_water
                    WHERE desk=? AND observed_at_ms>=? AND observed_at_ms<=?
                """, (desk, since_ms, now_ms)).fetchone()
                mark_row = conn.execute("""
                    SELECT MAX(equity_usdt) FROM crypto_paper_equity_marks
                    WHERE desk=? AND observed_bucket_ms>=? AND observed_bucket_ms<=?
                """, (desk, since_ms, now_ms)).fetchone()
                epoch_row = conn.execute("""
                    SELECT MAX(high_water_usdt) FROM crypto_paper_epoch_high_water
                    WHERE desk=? AND observed_at_ms BETWEEN ? AND ?
                """, (desk, since_ms, now_ms)).fetchone()
                vals = [r[0] for r in (hw_row, mark_row, epoch_row) if r and r[0] is not None]
                peak_val = max(vals) if vals else None
            anchor = conn.execute("""
                SELECT equity_usdt FROM crypto_paper_equity_marks
                WHERE desk=? AND observed_bucket_ms BETWEEN ? AND ?
                ORDER BY observed_bucket_ms DESC LIMIT 1
            """, (desk, day_anchor - 120000, day_anchor)).fetchone()
            latest = conn.execute("""
                SELECT equity_usdt FROM crypto_paper_equity_marks
                WHERE desk=? AND observed_bucket_ms BETWEEN ? AND ?
                ORDER BY observed_bucket_ms DESC LIMIT 1
            """, (desk, now_ms - 120000, now_ms)).fetchone()
        current = current_equity if current_equity is not None else latest[0] if latest else None
        return {"peak": peak_val,
                "verified_24h_delta": current - anchor[0] if current is not None and anchor else None}

    def paper_funding_symbols(self, cutoff_ms):
        with self._get_connection() as conn:
            return conn.execute("""
                SELECT p.symbol, MIN(p.opened_at_ms) FROM crypto_paper_positions p
                JOIN crypto_paper_entry_receipts e ON e.position_id=p.position_id
                WHERE p.execution_mode='LIVE_PAPER' AND p.status IN ('OPEN','CLOSED')
                    AND (p.closed_at_ms IS NULL OR p.closed_at_ms>=?)
                GROUP BY p.symbol
            """, (cutoff_ms,)).fetchall()

    def upsert_recovery_order(self, data: dict):
        """Persists or updates an in-flight unknown order in the recovery ledger."""
        with self._get_connection() as conn:
            conn.execute("""
            INSERT INTO crypto_order_recovery_ledger (
                client_order_id, symbol, side, quantity, price, strategy_id,
                attempted_at_ms, state, attempts, last_query_ms,
                exchange_order_id, fill_price, resolution_notes, updated_at_ms
            ) VALUES (
                :client_order_id, :symbol, :side, :quantity, :price, :strategy_id,
                :attempted_at_ms, :state, :attempts, :last_query_ms,
                :exchange_order_id, :fill_price, :resolution_notes, :updated_at_ms
            )
            ON CONFLICT(client_order_id) DO UPDATE SET
                state = excluded.state,
                attempts = excluded.attempts,
                last_query_ms = excluded.last_query_ms,
                exchange_order_id = excluded.exchange_order_id,
                fill_price = excluded.fill_price,
                resolution_notes = excluded.resolution_notes,
                updated_at_ms = excluded.updated_at_ms;
            """, data)
            conn.commit()

    def get_unresolved_recovery_orders(self) -> List[dict]:
        """Returns all orders currently in UNKNOWN_PENDING or QUERYING_EXCHANGE states."""
        with self._get_connection() as conn:
            cur = conn.execute("""
            SELECT * FROM crypto_order_recovery_ledger
            WHERE state IN ('UNKNOWN_PENDING', 'QUERYING_EXCHANGE')
            ORDER BY attempted_at_ms ASC;
            """)
            return [dict(r) for r in cur.fetchall()]

    def insert_shadow_order(self, data: dict):
        """Inserts a shadow order execution record for latency and fill auditing."""
        payload = dict(data)
        payload.setdefault("desk", "QUANT")
        payload.setdefault("reported_fee_inr", 0.0)
        payload.setdefault("statutory_tds_inr", 0.0)
        payload.setdefault("testnet_fill_price", None)
        payload.setdefault("exchange_order_id", None)
        payload.setdefault("error_reason", None)

        with self._get_connection() as conn:
            conn.execute("""
            INSERT OR REPLACE INTO crypto_shadow_orders (
                shadow_order_id, client_order_id, desk, symbol, side, order_type,
                notional_usdt, contracts, quantized_qty_base, mark_price, testnet_fill_price,
                ack_latency_ms, exchange_order_id, reported_fee_inr, statutory_tds_inr,
                status, error_reason, created_at_ms
            ) VALUES (
                :shadow_order_id, :client_order_id, :desk, :symbol, :side, :order_type,
                :notional_usdt, :contracts, :quantized_qty_base, :mark_price, :testnet_fill_price,
                :ack_latency_ms, :exchange_order_id, :reported_fee_inr, :statutory_tds_inr,
                :status, :error_reason, :created_at_ms
            );
            """, payload)
            conn.commit()

    def get_shadow_orders(self, limit: int = 100, desk: Optional[str] = None) -> List[dict]:
        """Returns recent shadow orders for latency and reconciliation analysis."""
        with self._get_connection() as conn:
            if desk:
                cur = conn.execute(
                    "SELECT * FROM crypto_shadow_orders WHERE desk = ? ORDER BY created_at_ms DESC LIMIT ?",
                    (desk.upper(), limit)
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM crypto_shadow_orders ORDER BY created_at_ms DESC LIMIT ?",
                    (limit,)
                )
            return [dict(r) for r in cur.fetchall()]

    def trip_drawdown_breaker(self, desk, reason, now_ms, duration_ms):
        """Never shorten an operator lock or slide a running timeout on each mark."""
        with self._get_connection() as conn:
            conn.execute("""
                INSERT INTO crypto_risk_circuit_breakers
                    (desk,is_active,reason,until_ms,tripped_at_ms,updated_at_ms)
                VALUES (?,1,?,?,?,?)
                ON CONFLICT(desk) DO UPDATE SET
                    is_active=1, reason=excluded.reason, until_ms=excluded.until_ms,
                    tripped_at_ms=excluded.tripped_at_ms, updated_at_ms=excluded.updated_at_ms
                WHERE is_active=0 OR (until_ms>0 AND (
                    until_ms<=excluded.tripped_at_ms OR
                    (reason LIKE '24h Drawdown%' AND excluded.reason LIKE 'Peak-to-trough%'
                     AND until_ms<excluded.until_ms)))
            """, (desk, reason, now_ms + duration_ms, now_ms, now_ms))
            conn.commit()

    def expire_circuit_breakers(self, now_ms):
        """A stale reader must not clear another process's newer lock."""
        with self._get_connection() as conn:
            conn.execute("""
                UPDATE crypto_risk_circuit_breakers
                   SET is_active=0, reason='', until_ms=0, updated_at_ms=?
                 WHERE is_active=1 AND until_ms>0 AND until_ms<=?
            """, (now_ms, now_ms))
            conn.commit()

    def set_circuit_breaker(self, desk: str, is_active: bool, reason: str = "", until_ms: int = 0) -> None:
        """Persists circuit breaker state transactionally in SQLite."""
        now_ms = now_utc_ms()
        desk_norm = desk.upper()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO crypto_risk_circuit_breakers (desk, is_active, reason, until_ms, tripped_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(desk) DO UPDATE SET
                    is_active = excluded.is_active,
                    reason = excluded.reason,
                    until_ms = excluded.until_ms,
                    tripped_at_ms = CASE WHEN excluded.is_active = 1 THEN excluded.tripped_at_ms ELSE crypto_risk_circuit_breakers.tripped_at_ms END,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (desk_norm, 1 if is_active else 0, reason, until_ms, now_ms, now_ms)
            )
            conn.commit()

    def get_circuit_breakers(self) -> Dict[str, Dict[str, Any]]:
        """Loads all persisted circuit breaker records from SQLite."""
        with self._get_connection() as conn:
            cur = conn.execute("SELECT desk, is_active, reason, until_ms, tripped_at_ms, updated_at_ms FROM crypto_risk_circuit_breakers")
            rows = cur.fetchall()
            return {
                row["desk"]: {
                    "is_active": bool(row["is_active"]),
                    "reason": row["reason"],
                    "until_ms": int(row["until_ms"]),
                    "tripped_at_ms": int(row["tripped_at_ms"]),
                    "updated_at_ms": int(row["updated_at_ms"]),
                }
                for row in rows
            }

    def acquire_symbol_reservation(
        self,
        symbol: str,
        desk: str,
        candidate_id: str,
        ttl_ms: int = 30000,
    ) -> Tuple[bool, str]:
        """Acquires a distributed ACID reservation lease for a symbol in SQLite.
        Protects against concurrent dispatch across multiple processes and VMs.
        Returns (True, "ACQUIRED") if successfully leased, or (False, reason) if blocked.
        """
        now_ms = now_utc_ms()
        sym = symbol.upper()
        with self._get_connection() as conn:
            try:
                # 1. Clear expired leases
                conn.execute("DELETE FROM crypto_symbol_reservations WHERE expires_at_ms <= ?", (now_ms,))
                # 2. Check existing active lease
                cur = conn.execute(
                    "SELECT desk, candidate_id, expires_at_ms FROM crypto_symbol_reservations WHERE symbol = ?",
                    (sym,)
                )
                row = cur.fetchone()
                if row:
                    holder_desk = row["desk"]
                    holder_cid = row["candidate_id"]
                    rem_sec = (row["expires_at_ms"] - now_ms) / 1000.0
                    return False, f"SYMBOL_RESERVED_BY_{holder_desk} (candidate={holder_cid}, expires_in={rem_sec:.1f}s)"
                # 3. Insert new reservation lease
                conn.execute(
                    """
                    INSERT INTO crypto_symbol_reservations (symbol, desk, candidate_id, acquired_at_ms, expires_at_ms)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (sym, desk.upper(), candidate_id, now_ms, now_ms + ttl_ms)
                )
                conn.commit()
                return True, "ACQUIRED"
            except Exception as e:
                return False, f"RESERVATION_DB_ERROR: {e}"

    def release_symbol_reservation(self, symbol: str, candidate_id: Optional[str] = None) -> None:
        """Releases the distributed reservation lease for a symbol."""
        sym = symbol.upper()
        with self._get_connection() as conn:
            try:
                if candidate_id:
                    conn.execute(
                        "DELETE FROM crypto_symbol_reservations WHERE symbol = ? AND candidate_id = ?",
                        (sym, candidate_id)
                    )
                else:
                    conn.execute("DELETE FROM crypto_symbol_reservations WHERE symbol = ?", (sym,))
                conn.commit()
            except Exception:
                pass


sqlite_store = SQLiteStore()

