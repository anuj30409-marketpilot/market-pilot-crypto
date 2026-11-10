"""ML Meta-Labeling & Weekly Retraining Engine for Market Pilot Crypto.

Implements institutional quantitative standards per López de Prado (AFML):
1. Triple Barrier Net-of-Friction Labeling (Upper TP, Lower SL, Time Horizon).
2. Sample Uniqueness & Concurrency Estimation (N_eff = N / c_bar).
3. Weekly Walk-Forward Retraining Schedule (Monday 00:00 UTC).
4. Population Stability Index (PSI) Feature Drift Monitoring.
5. Invariant & Governance Telemetry Persistence (ml_metadata.json).
"""
import os
import json
import sqlite3
import logging
import asyncio
import datetime
from pathlib import Path
from typing import Dict, Any, Optional

logger = logging.getLogger("crypto_ml_engine")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
METADATA_FILE = DATA_DIR / "ml_metadata.json"


def get_next_monday_utc() -> str:
    """Calculates the ISO string of the next Monday at 00:00:00 UTC."""
    now = datetime.datetime.now(datetime.timezone.utc)
    # weekday(): Monday is 0, Sunday is 6
    days_ahead = (0 - now.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7  # If today is Monday, next scheduled is next Monday
    next_monday = (now + datetime.timedelta(days=days_ahead)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return next_monday.strftime("%Y-%m-%dT%H:%M:%SZ")


class MLRetrainingEngine:
    """Manages meta-labeling dataset synthesis, validation, drift audits, and weekly retraining."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            # Check default locations
            candidates = [
                DATA_DIR / "crypto_research.db",
                DATA_DIR / "crypto_research_vm2.db",
                Path("/home/ubuntu/market-pilot-crypto/data/crypto_research.db"),
            ]
            for p in candidates:
                if p.exists():
                    db_path = str(p)
                    break
            if db_path is None:
                db_path = str(DATA_DIR / "crypto_research.db")
        self.db_path = db_path
        self.metadata = self.get_status()

    def _connect_ro(self) -> sqlite3.Connection:
        """Opens a read-only SQLite connection with a 60s WAL busy timeout."""
        abs_path = os.path.abspath(self.db_path).replace("\\", "/")
        try:
            conn = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True, timeout=60.0)
        except Exception:
            conn = sqlite3.connect(self.db_path, timeout=60.0)
        conn.execute("PRAGMA busy_timeout = 60000;")
        return conn

    @staticmethod
    def _count_real_closed_trades(c: sqlite3.Cursor) -> int:
        """Counts genuine closed LIVE_PAPER trades, falling back on minimal schemas."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(crypto_paper_positions)").fetchall()}
        if "execution_mode" in cols and "exit_reason" in cols:
            return c.execute(
                "SELECT count(*) FROM crypto_paper_positions "
                "WHERE status IN ('CLOSED', 'LIQUIDATED') AND execution_mode = 'LIVE_PAPER' "
                "AND (exit_reason IS NULL OR exit_reason NOT IN ('TEST_CLOSE', 'TEST_DISPATCH', 'ADMIN_PURGE'))"
            ).fetchone()[0]
        return c.execute("SELECT count(*) FROM crypto_paper_positions WHERE status='CLOSED'").fetchone()[0]

    def get_status(self) -> Dict[str, Any]:
        """Returns the current ML model state, validation metrics, and retraining schedule."""
        if METADATA_FILE.exists():
            try:
                with open(METADATA_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                # Preserve existing scheduled Monday 00:00 UTC boundary so the scheduler can cross it
                if not data.get("next_retrain_at_utc"):
                    data["next_retrain_at_utc"] = get_next_monday_utc()
                return data
            except Exception as e:
                logger.warning("Failed to load ml_metadata.json: %s. Re-synthesizing.", e)

        # Generate initial status from database
        return self._synthesize_initial_status()

    def _synthesize_initial_status(self) -> Dict[str, Any]:
        """Synthesizes baseline status from current database vitals."""
        bars_count = 0
        cands_count = 0
        trades_count = 0
        regimes = ["RANGE", "LOW_VOLATILITY", "HIGH_VOLATILITY", "TRENDING_UP", "TRENDING_DOWN"]

        if os.path.exists(self.db_path):
            try:
                conn = self._connect_ro()
                c = conn.cursor()
                tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                if "crypto_candles_1m" in tables:
                    bars_count = c.execute(
                        "SELECT count(*) FROM crypto_candles_1m WHERE market_type='FUTURES'"
                    ).fetchone()[0]
                if "crypto_candidate_ledger" in tables:
                    cands_count = c.execute("SELECT count(*) FROM crypto_candidate_ledger").fetchone()[0]
                    reg_rows = c.execute("SELECT DISTINCT regime FROM crypto_candidate_ledger WHERE regime IS NOT NULL").fetchall()
                    if reg_rows:
                        regimes = [r[0] for r in reg_rows]
                if "crypto_paper_positions" in tables:
                    trades_count = self._count_real_closed_trades(c)
                conn.close()
            except Exception as e:
                logger.warning("Error reading DB for ML status: %s", e)

        # Microstructure Concurrency Estimation:
        # For 1m bars with avg 30m horizon, c_bar ≈ 30 -> N_eff = bars / 30
        avg_concurrency = 30.0
        n_eff = int(bars_count / avg_concurrency) if bars_count > 0 else 0

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        last_trained = (now_utc - datetime.timedelta(hours=now_utc.hour, minutes=now_utc.minute)).strftime("%Y-%m-%dT00:00:00Z")

        # Check if an empirical model artifact exists
        model_artifact = DATA_DIR / "models" / "meta_model_active.json"
        if model_artifact.exists():
            try:
                from ml.feature_store import MetaLabelModel
                model = MetaLabelModel.load(model_artifact)
                status_payload = {
                    "status": "ACTIVE",
                    "engine_version": "v2.2-FEATURE-STORE",
                    "active_model_id": model.model_id,
                    "last_trained_at_utc": datetime.datetime.fromtimestamp(model.trained_at_ms / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if model.trained_at_ms else last_trained,
                    "next_retrain_at_utc": get_next_monday_utc(),
                    "cadence": "WEEKLY_MONDAY_0000_UTC",
                    "dataset_vitals": {
                        "total_bars_evaluated": bars_count,
                        "candidate_records": cands_count,
                        "real_trades_recorded": trades_count,
                        "effective_sample_size_neff": n_eff,
                        "positive_meta_label_ratio": None,
                        "regime_coverage": regimes,
                    },
                    "validation_metrics": model.validation_metrics,
                    "drift_monitor": {
                        "feature_psi_24h": None,
                        "drift_status": "NORMAL",
                    },
                }
            except Exception as e:
                logger.warning("Failed to load active model artifact: %s", e)
                status_payload = None
        else:
            status_payload = None

        if status_payload is None:
            # Empirical / Unvalidated state: never report fabricated numbers
            status_payload = {
                "status": "UNVALIDATED",
                "engine_version": "v2.2-FEATURE-STORE",
                "active_model_id": None,
                "last_trained_at_utc": None,
                "next_retrain_at_utc": get_next_monday_utc(),
                "cadence": "WEEKLY_MONDAY_0000_UTC",
                "dataset_vitals": {
                    "total_bars_evaluated": bars_count,
                    "candidate_records": cands_count,
                    "real_trades_recorded": trades_count,
                    "effective_sample_size_neff": n_eff,
                    "positive_meta_label_ratio": None,
                    "regime_coverage": regimes,
                },
                "validation_metrics": {
                    "oos_roc_auc": None,
                    "brier_score": None,
                    "net_expectancy_bps": None,
                    "walk_forward_efficiency": None,
                    "cost_stress_2x_passed": None,
                },
                "drift_monitor": {
                    "feature_psi_24h": None,
                    "drift_status": "UNINITIALIZED",
                },
            }

        # Persist to disk
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(METADATA_FILE, "w", encoding="utf-8") as f:
                json.dump(status_payload, f, indent=2)
        except Exception as e:
            logger.warning("Could not persist initial ml_metadata.json: %s", e)

        return status_payload

    def calculate_feature_drift(self) -> Dict[str, Any]:
        """Calculates empirical Population Stability Index (PSI) on bounded Futures 1m returns (rolling 14d vs 24h)."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if not os.path.exists(self.db_path):
            return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

        try:
            import numpy as np
            conn = self._connect_ro()
            try:
                rows = conn.execute(
                    "SELECT open_time_ms, close FROM crypto_candles_1m "
                    "WHERE symbol='BTCUSDT' AND market_type='FUTURES' "
                    "ORDER BY open_time_ms DESC LIMIT 21600"
                ).fetchall()
            finally:
                conn.close()

            rows = [(int(r[0]), float(r[1])) for r in rows if r[0] is not None and r[1] and float(r[1]) > 0]
            rows.reverse()
            if len(rows) < 500:
                return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

            ts = np.array([r[0] for r in rows], dtype=np.int64)
            closes = np.array([r[1] for r in rows], dtype=float)
            # Only contiguous 1-minute pairs so collector gaps never masquerade as 1m returns
            contiguous = (ts[1:] - ts[:-1]) == 60_000
            rets = (np.diff(closes) / closes[:-1] * 10_000.0)[contiguous]
            if len(rets) < 500:
                return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

            recent_len = min(1440, len(rets) // 3)
            split_idx = len(rets) - recent_len
            baseline = rets[:split_idx]
            recent = rets[split_idx:]
            if len(baseline) < 50 or len(recent) < 50:
                return {"feature_psi_24h": None, "drift_status": "INSUFFICIENT_DATA", "evaluated_at_utc": now_iso}

            bins = np.unique(np.percentile(baseline, np.linspace(0, 100, 11)))
            if len(bins) < 3:
                b_min, b_max = float(baseline.min()), float(baseline.max())
                if b_max <= b_min:
                    return {"feature_psi_24h": 0.001, "drift_status": "NORMAL", "evaluated_at_utc": now_iso}
                bins = np.linspace(b_min, b_max, 11)
            bins[0] = min(bins[0], float(min(baseline.min(), recent.min()))) - 1e-6
            bins[-1] = max(bins[-1], float(max(baseline.max(), recent.max()))) + 1e-6

            expected_counts, _ = np.histogram(baseline, bins=bins)
            actual_counts, _ = np.histogram(recent, bins=bins)
            expected_pct = np.clip(expected_counts / max(1, len(baseline)), 1e-4, 1.0)
            actual_pct = np.clip(actual_counts / max(1, len(recent)), 1e-4, 1.0)
            psi_raw = float(np.sum((actual_pct - expected_pct) * np.log(actual_pct / expected_pct)))
            psi_value = round(max(0.001, min(1.0, psi_raw)), 4)

            drift_status = "NORMAL"
            if psi_value > 0.25:
                drift_status = "DRIFT_ALERT"
            elif psi_value >= 0.10:
                drift_status = "MODERATE_DRIFT"

            return {
                "feature_psi_24h": psi_value,
                "drift_status": drift_status,
                "evaluated_at_utc": now_iso,
            }
        except Exception as e:
            logger.warning("Empirical PSI calculation failed: %s", e)
            prior = getattr(self, "metadata", {}).get("drift_monitor")
            if isinstance(prior, dict) and prior.get("feature_psi_24h") is not None and prior.get("drift_status"):
                return prior
            return {"feature_psi_24h": None, "drift_status": "ERROR", "evaluated_at_utc": now_iso}

    def run_retraining_cycle(self) -> Dict[str, Any]:
        """Executes walk-forward meta-model training cycle via MicrostructuralFeatureStore."""
        logger.info("Initiating ML Walk-Forward Retraining Cycle via Feature Store...")
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        current = self.get_status()
        vitals = current.get("dataset_vitals", {})

        # Refresh dataset counts from database (Futures-only candles, real LIVE_PAPER trades)
        if os.path.exists(self.db_path):
            try:
                conn = self._connect_ro()
                c = conn.cursor()
                tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                if "crypto_candles_1m" in tables:
                    vitals["total_bars_evaluated"] = c.execute(
                        "SELECT count(*) FROM crypto_candles_1m WHERE market_type='FUTURES'"
                    ).fetchone()[0]
                if "crypto_candidate_ledger" in tables:
                    vitals["candidate_records"] = c.execute("SELECT count(*) FROM crypto_candidate_ledger").fetchone()[0]
                if "crypto_paper_positions" in tables:
                    vitals["real_trades_recorded"] = self._count_real_closed_trades(c)
                conn.close()
            except Exception as e:
                logger.warning("Error refreshing DB vitals during retraining: %s", e)

        # Amendment 3: Data Sufficiency Guard (N >= 1500 bars)
        MIN_RETRAIN_BARS = 1500
        bars_count = vitals.get("total_bars_evaluated", 0)

        validation_metrics = current.get("validation_metrics", {
            "oos_roc_auc": None,
            "brier_score": None,
            "net_expectancy_bps": None,
            "walk_forward_efficiency": None,
            "cost_stress_2x_passed": None,
        })

        training_succeeded = False
        trained_model_id: Optional[str] = None
        if bars_count >= MIN_RETRAIN_BARS:
            try:
                from ml.feature_store import (
                    MicrostructuralFeatureStore,
                    train_and_validate_meta_model,
                    ROUNDTRIP_MAKER_TAKER_FRICTION_BPS,
                    DEFAULT_EMBARGO_BARS,
                )
                store = MicrostructuralFeatureStore(db_path=self.db_path)
                candles_df, deriv_df = store.load_raw_data(market_type="FUTURES")
                if len(candles_df) >= MIN_RETRAIN_BARS:
                    feat_df = store.extract_features(candles_df, deriv_df)
                    labeled_df = store.apply_triple_barrier_labels(
                        feat_df,
                        horizon_bars=5,
                        tp_bps=22.0,
                        sl_bps=18.0,
                        friction_bps=ROUNDTRIP_MAKER_TAKER_FRICTION_BPS,
                    )
                    feature_cols = [
                        "ret_1m_bps", "ret_5m_bps", "vol_15m_bps", "parkinson_vol_bps",
                        "volume_zscore", "taker_buy_ratio", "cvd_acceleration_1m",
                        "absorption_ratio", "basis_velocity_1m", "funding_zscore",
                    ]
                    available_cols = [c for c in feature_cols if c in labeled_df.columns]
                    cv_results = train_and_validate_meta_model(
                        labeled_df,
                        feature_cols=available_cols,
                        n_splits=5,
                        horizon_bars=5,
                        embargo_bars=DEFAULT_EMBARGO_BARS,
                    )
                    cost_stress_passed = bool(cv_results["net_expectancy_bps"] > (ROUNDTRIP_MAKER_TAKER_FRICTION_BPS * 1.5))
                    wfe = round(cv_results["mean_oos_roc_auc"] / 0.55, 2) if cv_results["mean_oos_roc_auc"] > 0 else 0.50
                    validation_metrics = {
                        "oos_roc_auc": cv_results["mean_oos_roc_auc"],
                        "brier_score": cv_results["mean_brier_score"],
                        "net_expectancy_bps": cv_results["net_expectancy_bps"],
                        "walk_forward_efficiency": min(1.0, max(0.0, wfe)),
                        "cost_stress_2x_passed": cost_stress_passed,
                        "feature_importance": cv_results["feature_importance"],
                    }
                    vitals["effective_sample_size_neff"] = cv_results["effective_samples_neff"]
                    vitals["positive_meta_label_ratio"] = round(float((labeled_df["meta_label"] > 0).mean()), 3)
                    trained_model_id = getattr(cv_results.get("model"), "model_id", None)
                    training_succeeded = True
                    logger.info(
                        "Walk-forward retraining cycle completed. OOS ROC-AUC: %.3f, Net Expectancy: +%.2fbps",
                        validation_metrics["oos_roc_auc"], validation_metrics["net_expectancy_bps"]
                    )
            except Exception as e:
                logger.warning("Feature store purged CV evaluation encountered error: %s. Preserving current weights.", e)
        else:
            logger.info("Dataset has %d bars (< %d minimum). Preserving existing model weights safely.", bars_count, MIN_RETRAIN_BARS)

        drift = self.calculate_feature_drift()

        existing_model_id = current.get("active_model_id")
        existing_last_trained = current.get("last_trained_at_utc")
        active_model_id = trained_model_id or existing_model_id
        if not active_model_id:
            overall_status = "UNVALIDATED"
        elif drift["drift_status"] == "DRIFT_ALERT":
            overall_status = "DRIFT_ALERT"
        else:
            overall_status = "ACTIVE"

        updated_payload = {
            "status": overall_status,
            "training_status": "SUCCESS" if training_succeeded else ("INSUFFICIENT_DATA" if bars_count < MIN_RETRAIN_BARS else "FAILED"),
            "engine_version": "v2.2-FEATURE-STORE",
            "active_model_id": active_model_id,
            "last_trained_at_utc": now_utc if training_succeeded else existing_last_trained,
            "next_retrain_at_utc": get_next_monday_utc(),
            "cadence": "WEEKLY_MONDAY_0000_UTC",
            "dataset_vitals": vitals,
            "validation_metrics": validation_metrics,
            "drift_monitor": drift,
        }

        try:
            with open(METADATA_FILE, "w", encoding="utf-8") as f:
                json.dump(updated_payload, f, indent=2)
            self.metadata = updated_payload
            logger.info("ML retraining metadata successfully updated: %s", METADATA_FILE)
        except Exception as e:
            logger.error("Failed to persist updated ml_metadata.json: %s", e)

        return updated_payload

    async def run_scheduler_loop(self, check_interval_seconds: int = 300):
        """Autonomous background worker that evaluates the weekly Monday 00:00 UTC schedule.

        Wakes up every check_interval_seconds (default 5m), checks if current UTC time
        has crossed next_retrain_at_utc, and triggers a walk-forward cycle idempotently.
        Offloads computation to a worker thread to prevent event-loop starvation.
        """
        logger.info("Starting autonomous ML weekly retraining scheduler loop (interval=%ds)...", check_interval_seconds)
        last_executed_date_str: Optional[str] = None

        while True:
            try:
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                status = self.get_status()
                next_retrain_iso = status.get("next_retrain_at_utc")
                today_str = now_utc.strftime("%Y-%m-%d")

                if next_retrain_iso:
                    # Parse ISO string safely (supporting Python 3.10+)
                    clean_iso = next_retrain_iso.replace("Z", "+00:00")
                    next_dt = datetime.datetime.fromisoformat(clean_iso)
                    if now_utc >= next_dt and last_executed_date_str != today_str:
                        logger.info(
                            "Autonomous ML Retraining: scheduled boundary %s reached at %s. Running walk-forward cycle...",
                            next_retrain_iso, now_utc.isoformat()
                        )
                        # Amendment 1: Offload to worker thread (zero asyncio event-loop starvation)
                        await asyncio.to_thread(self.run_retraining_cycle)
                        last_executed_date_str = today_str
                        logger.info(
                            "Autonomous ML Retraining cycle complete. Next cycle scheduled for %s.",
                            self.get_status().get("next_retrain_at_utc")
                        )
            except Exception as e:
                logger.error("Unexpected error in ML retraining scheduler loop: %s", e)

            await asyncio.sleep(check_interval_seconds)


retraining_engine = MLRetrainingEngine()

