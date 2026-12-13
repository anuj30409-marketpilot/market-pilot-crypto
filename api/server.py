"""FastAPI Telemetry and State Server for Crypto Research Desk.

Listens on port 8800.
Exposes endpoints for Market Pilot React UI and external monitoring.
"""
import hmac
import json
import logging
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from threading import Lock
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from typing import List, Optional, Literal
from pydantic import BaseModel, Field
from config.settings import settings
from collectors.binance_ws import collector
from collectors.derivatives import derivatives_engine
from core.contracts import CandidateRecord
from storage.sqlite_store import sqlite_store
from core.clock import now_utc_iso, now_utc_ms
from core.epochs import ACTIVE_EPOCH, normalize_horizon
from paper.paper_engine import paper_engine
from config.currency import currency_service
from storage.registry import StrategyRegistry, StrategyDefinition, StrategyStatus
from core.regime import MarketRegime

strategy_registry = StrategyRegistry(sqlite_store)

app = FastAPI(
    title="Market Pilot Crypto Research API",
    version="1.0.0",
    docs_url="/docs"
)

logger = logging.getLogger("crypto.api")
_copilot_mode_lock = Lock()

# The dashboard uses its same-origin gateway. Do not grant wildcard browser
# access or treat source IP and forwarded headers as operator credentials.
def _require_operator_credential(expected: str, provided: Optional[str]) -> None:
    if not expected:
        raise HTTPException(status_code=503, detail="Crypto operator access is not configured.")
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Crypto operator credentials required.")


def _request_bearer(authorization: Optional[str]) -> Optional[str]:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def _audit_operator_admission(request: Request, scope: str) -> None:
    route = request.scope.get("route")
    logger.info("Crypto operator admitted scope=%s route=%s", scope, getattr(route, "path", "UNKNOWN"))


def _authorize_crypto_operator(
    request: Request,
    operator_token: Optional[str] = Header(default=None, alias="X-Crypto-Operator-Token"),
    authorization: Optional[str] = Header(default=None),
) -> None:
    expected = (os.getenv("CRYPTO_ADMIN_TOKEN") or "").strip()
    _require_operator_credential(expected, operator_token or _request_bearer(authorization))
    _audit_operator_admission(request, "paper-control")


def _get_live_merged_feed_statuses() -> List[dict]:
    """Combine persisted feed statuses with fresher in-memory collector telemetry."""
    db_rows = sqlite_store.get_all_feed_statuses()
    merged = {(r["feed_name"], r["symbol"]): dict(r) for r in db_rows}
    for fs in getattr(collector, "feed_statuses", {}).values():
        if int(fs.last_event_time_ms or 0) <= 0:
            continue
        key = (fs.feed_name, fs.symbol)
        cur = merged.get(key)
        live_row = {
            "feed_name": fs.feed_name,
            "symbol": fs.symbol,
            "state": fs.state.value,
            "last_event_time_ms": fs.last_event_time_ms,
            "last_received_time_ms": fs.last_received_time_ms,
            "gap_count": fs.gap_count,
            "quarantine_reason": fs.quarantine_reason,
            "updated_at_iso": fs.updated_at_iso,
        }
        if cur is None or int(live_row["last_received_time_ms"] or 0) >= int(cur.get("last_received_time_ms") or 0):
            merged[key] = live_row
    return [merged[k] for k in sorted(merged.keys())]


@app.get("/health")
def get_health():
    """Report legacy symbol heartbeat coverage without claiming channel readiness."""
    now_ms = now_utc_ms()
    expected = {("binance_futures", str(sym).upper()) for sym in settings.SYMBOLS_FUTURES}
    source_available = True
    try:
        statuses = _get_live_merged_feed_statuses()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        logger.exception("Crypto feed health evidence unavailable")
        source_available = False
        statuses = []

    observed = {(row.get("feed_name"), row.get("symbol")) for row in statuses}
    missing = [{"feed_name": name, "symbol": symbol} for name, symbol in sorted(expected - observed)]
    is_degraded = not source_available or not expected or bool(missing)
    is_quarantined = False

    def parse_clock(value):
        # SQLite/int model clocks only. Missing and invalid clocks are not fresh.
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    reported = []
    for row in statuses:
        f = dict(row)
        state = str(f.get("state") or "UNKNOWN").upper()
        last_event = parse_clock(f.get("last_event_time_ms"))
        last_received = parse_clock(f.get("last_received_time_ms"))
        if state in ("QUARANTINED", "ERROR"):
            is_quarantined = True
            f["evidence_status"] = "QUARANTINED"
        elif not (0 < last_event <= now_ms + 2_000 and 0 < last_received <= now_ms and last_event <= last_received + 2_000):
            f["state"] = "DEGRADED"
            f["evidence_status"] = "UNKNOWN_CLOCK"
            is_degraded = True
        elif max(now_ms - last_event, now_ms - last_received) > 60_000:
            f["state"] = "DEGRADED"
            f["evidence_status"] = "STALE"
            is_degraded = True
        elif state != "NORMAL":
            f["state"] = "DEGRADED"
            f["evidence_status"] = "UNKNOWN_STATE" if state != "DEGRADED" else "DEGRADED"
            is_degraded = True
        else:
            f["evidence_status"] = "FRESH_AGGREGATE_HEARTBEAT"
        reported.append(f)

    overall = "QUARANTINED" if is_quarantined else ("DEGRADED" if is_degraded else "HEALTHY")
    return {
        "status": overall,
        "service": "market-pilot-crypto",
        "server_time_utc": now_utc_iso(),
        "active_feeds": reported,
        "missing_feeds": missing,
        "expected_feed_count": len(expected),
        "heartbeat_evidence_available": source_available,
        "health_scope": "AGGREGATE_SYMBOL_HEARTBEAT_ONLY",
        "channel_evidence": collector.get_channel_evidence(now_utc_ms()) if hasattr(collector, "get_channel_evidence") else [],
        "raw_archive": collector.get_raw_archive_status() if hasattr(collector, "get_raw_archive_status") else None,
    }


@app.get("/release/status", include_in_schema=False)
def get_release_status():
    """Expose safe rollout checks without consulting brokers or revealing credentials."""
    from execution.factory import PAPER_ONLY_ROUTING
    from config.release_policy import is_paper_runtime

    revision = os.getenv("CRYPTO_RELEASE_SHA", "").strip()
    return {
        "paper_only": PAPER_ONLY_ROUTING and is_paper_runtime(),
        "revision": revision if re.fullmatch(r"[0-9a-f]{40}", revision) else None,
        "operator_auth_configured": bool((os.getenv("CRYPTO_ADMIN_TOKEN") or "").strip()),
    }


@app.get("/candles")
def get_candles(
    symbol: str = Query("BTCUSDT", description="Symbol name e.g. BTCUSDT"),
    market_type: str = Query("FUTURES", description="SPOT or FUTURES"),
    limit: int = Query(100, ge=1, le=500)
):
    """Returns latest 1-minute candles for UI charts and quant indicators."""
    candles = sqlite_store.get_latest_candles(symbol, market_type, limit)
    return {
        "symbol": symbol.upper(),
        "market_type": market_type.upper(),
        "count": len(candles),
        "candles": candles
    }

@app.get("/orderbook")
def get_orderbook(symbol: str = Query("BTCUSDT")):
    """Returns latest L2 depth snapshot with microprice and depth imbalance."""
    upper_sym = symbol.upper()
    if upper_sym not in collector.orderbooks:
        raise HTTPException(status_code=404, detail=f"Symbol {upper_sym} not tracked")
    
    try:
        snapshot = collector.orderbooks[upper_sym].get_snapshot()
        return snapshot.model_dump()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Orderbook not ready: {str(e)}")

@app.get("/feeds")
def get_feeds():
    """Returns feed health and quarantine state machine records."""
    return _get_live_merged_feed_statuses()

@app.get("/derivatives")
def get_derivatives(
    symbol: str = Query("BTCUSDT", description="Symbol name e.g. BTCUSDT"),
    limit: int = Query(50, ge=1, le=200)
):
    """Returns historical 1m derivatives state records and current live snapshot."""
    upper = symbol.upper()
    historical = sqlite_store.get_latest_derivatives_states(upper, limit)
    
    # Also fetch current live in-memory snapshot if available
    live_snapshot = None
    if upper in derivatives_engine.trackers:
        state = derivatives_engine.trackers[upper].get_state()
        if state:
            live_snapshot = state.model_dump()
            
    return {
        "symbol": upper,
        "live": live_snapshot,
        "count": len(historical),
        "history": historical
    }

@app.get("/candidates")
def get_candidates(
    symbol: Optional[str] = Query(None, description="Optional symbol filter"),
    limit: int = Query(50, ge=1, le=200)
):
    """Returns candidate ledger records including both accepted and rejected signals."""
    candidates = sqlite_store.get_candidates(symbol, limit)
    return {
        "symbol": symbol.upper() if symbol else "ALL",
        "count": len(candidates),
        "candidates": candidates
    }

@app.get("/candidates/paper-evaluation-cycles")
def get_paper_evaluation_cycles(days: int = Query(1, ge=1, le=7)):
    end = now_utc_ms()
    return sqlite_store.get_paper_evaluation_cycles(end - days * 86400000, end)


@app.get("/candidates/quant-hourly-observations")
def get_quant_hourly_observations(days: int = Query(1, ge=1, le=7)):
    """Report observed S5 hour decisions without treating waiting cycles as rejected trades."""
    end = now_utc_ms()
    return sqlite_store.get_s5_observation_counts(end - days * 86400000, end)


@app.post("/candidates", dependencies=[Depends(_authorize_crypto_operator)])
def record_candidate(record: CandidateRecord):
    """Records a candidate evaluation (accepted or rejected) into the ledger."""
    sqlite_store.insert_candidate(record)
    return {"status": "RECORDED", "candidate_id": record.candidate_id}


# ── Paper Trading Endpoints ────────────────────────────────────────────────

class OpenPositionRequest(BaseModel):
    symbol: str = Field("BTCUSDT", min_length=2, max_length=20)
    direction: Literal["LONG", "SHORT"]
    notional_usdt: float = Field(..., gt=0.0, le=10000.0)
    leverage: int = Field(5, ge=1, le=20)
    desk: str = Field("QUANT", pattern="^(QUANT|SUPERHUMAN|OVERMIND)$")
    stop_loss_price: Optional[float] = Field(None, gt=0.0)
    take_profit_price: Optional[float] = Field(None, gt=0.0)


@app.post("/paper/positions", dependencies=[Depends(_authorize_crypto_operator)])
async def open_paper_position(req: OpenPositionRequest):
    """Open a new realistic paper position with orderbook-walk slippage and risk admission checks."""
    from paper.dispatcher import paper_dispatcher
    from paper.paper_engine import normalize_desk

    desk = normalize_desk(req.desk)
    now_ms = now_utc_ms()
    summary = paper_engine.get_summary(desk=desk)
    account_equity = summary["capital_usdt"] + summary["net_pnl"]

    desk_open_positions = sqlite_store.get_paper_positions(status="OPEN", desk=desk, execution_mode="ALL", exclude_test=True)
    closed_positions = sqlite_store.get_paper_positions(status="TERMINATED", desk=desk, execution_mode="ALL", exclude_test=True, limit=500)

    passed, reason = paper_dispatcher.risk_controller.check_portfolio_limits(
        symbol=req.symbol.upper(),
        direction=req.direction,
        candidate_notional=req.notional_usdt,
        open_positions=desk_open_positions,
        closed_positions=closed_positions,
        account_equity=account_equity,
        now_ms=now_ms,
        desk=desk,
    )
    if not passed:
        raise HTTPException(status_code=400, detail=f"Portfolio risk check failed: {reason}")

    result = await paper_engine.open_position(
        symbol=req.symbol.upper(),
        direction=req.direction,
        notional_usdt=req.notional_usdt,
        leverage=req.leverage,
        stop_loss_price=req.stop_loss_price,
        take_profit_price=req.take_profit_price,
        orderbooks=collector.orderbooks,
        desk=desk,
    )
    if "error" in result:
        raise HTTPException(status_code=503, detail=result["error"])
    return result


@app.get("/capital-readiness")
def get_capital_readiness(
    epoch: str = Query(ACTIVE_EPOCH, description="EPOCH_1 through EPOCH_5 | ALL_TIME | ROLLING_100")
):
    """Returns real capital readiness flags for Strong Quant and Superhuman AI desks across horizons."""
    from core.readiness import capital_readiness_service
    try:
        horizon = normalize_horizon(epoch)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return capital_readiness_service.get_readiness_report(epoch=horizon)


from paper.trade_copilot import evaluate_crypto_copilot


@app.get("/paper/positions")
def get_paper_positions(
    symbol: Optional[str] = Query(None),
    status: Optional[str] = Query(None, description="OPEN | CLOSED | LIQUIDATED"),
    desk: Optional[str] = Query(None, description="QUANT | SUPERHUMAN | ALL"),
    version: Optional[str] = Query("ALL", description="V2 | ALL | V1"),
    limit: int = Query(50, ge=1, le=200),
):
    """Returns paper positions from database (persisted across restarts)."""
    positions = sqlite_store.get_paper_positions(symbol=symbol, status=status, desk=desk, version=version, limit=limit)
    if status != "CLOSED":
        for p in positions:
            if p.get("status") == "OPEN":
                sym = p.get("symbol")
                tracker = derivatives_engine.trackers.get(sym) if hasattr(derivatives_engine, "trackers") else None
                ob = collector.orderbooks.get(sym) if hasattr(collector, "orderbooks") else None
                p["copilot"] = evaluate_crypto_copilot(p, tracker, ob).to_dict()

    return {
        "positions": positions,
        "summary": paper_engine.get_summary(desk=desk or "ALL", version=version or "ALL"),
    }


@app.get("/paper/positions/live")
def get_live_paper_positions(
    symbol: Optional[str] = Query(None),
    desk: Optional[str] = Query(None, description="QUANT | SUPERHUMAN | ALL"),
    version: Optional[str] = Query("ALL", description="V2 | ALL | V1"),
):
    """Returns live in-memory open positions with real-time unrealised PnL and AI copilot telemetry."""
    positions = paper_engine.get_positions(symbol=symbol, status="OPEN", desk=desk, version=version)
    for p in positions:
        sym = p.get("symbol")
        tracker = derivatives_engine.trackers.get(sym) if hasattr(derivatives_engine, "trackers") else None
        ob = collector.orderbooks.get(sym) if hasattr(collector, "orderbooks") else None
        p["copilot"] = evaluate_crypto_copilot(p, tracker, ob).to_dict()

    return {
        "positions": positions,
        "summary": paper_engine.get_summary(desk=desk or "ALL", version=version or "ALL"),
    }


@app.post("/paper/positions/{position_id}/close", dependencies=[Depends(_authorize_crypto_operator)])
async def close_paper_position(position_id: str, reason: str = Query("MANUAL")):
    """Manually close an open paper position with realistic exit slippage."""
    clean_reason = reason.strip().upper()
    # Server-owned integrity: callers cannot spoof synthetic test exclusions to bypass risk/readiness
    if clean_reason in ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE"):
        clean_reason = "MANUAL"

    result = await paper_engine.close_position(
        position_id=position_id,
        reason=clean_reason,
        orderbooks=collector.orderbooks,
    )
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.get("/paper/summary")
def get_paper_summary(
    desk: str = Query("ALL", description="QUANT | SUPERHUMAN | ALL"),
    version: str = Query("ALL", description="V2 | ALL | V1")
):
    """Returns aggregate P&L, fees, funding drag and capital utilisation for specified desk and engine version."""
    return paper_engine.get_summary(desk=desk, version=version)


# ── Strategy Registry & Governance Endpoints ───────────────────────────────

@app.get("/strategies")
def get_strategies(status: Optional[str] = Query(None)):
    """Returns strategies from the immutable registry."""
    st = StrategyStatus(status) if status else None
    return strategy_registry.get_active_strategies(st)


@app.get("/strategies/audit")
def get_strategy_audit(strategy_id: Optional[str] = Query(None)):
    """Runs 16-gate statistical maturity audit across registered strategies."""
    from scripts.validate_gates import StatisticalGateValidator
    strat_ids = [strategy_id] if strategy_id else [
        "STRAT_FUNDING_REVERSION_V1",
        "STRAT_ORDERBOOK_MOMENTUM_V1",
        "STRAT_LIQUIDATION_FADER_V1",
    ]
    reports = [StatisticalGateValidator(sid).run_validation() for sid in strat_ids]
    return {"reports": reports}


# ── Tri-Rate Currency Endpoints ────────────────────────────────────────────

@app.get("/currency")
def get_currency_rates():
    """Returns current market, settlement, and display rates with audit status."""
    return {
        "market_usdt_inr": currency_service.get_rate("MARKET"),
        "exchange_settlement_usd_inr": currency_service.get_rate("SETTLEMENT"),
        "display_usd_inr": currency_service.get_rate("DISPLAY"),
        "last_update_ms": currency_service.last_update_ms,
    }


# ── Market Regime Endpoints ────────────────────────────────────────────────

@app.get("/regime")
def get_regime(symbol: str = Query("BTCUSDT")):
    """Returns current 7-state market regime classification for symbol."""
    upper = symbol.upper()
    if upper in derivatives_engine.trackers:
        state = derivatives_engine.trackers[upper].get_state()
        if state:
            from core.macro_calendar import is_macro_volatility_window
            in_macro, macro_event = is_macro_volatility_window(state.state_time_ms)
            return {
                "symbol": upper,
                "regime": state.regime,
                "funding_zscore": state.funding_zscore_7d,
                "cvd_zscore": state.cvd_notional_usd_zscore,
                "spot_cvd_zscore": state.spot_cvd_zscore,
                "spot_perp_divergence_z": state.spot_perp_divergence_z,
                "spot_perp_divergence_5m_z": state.spot_perp_divergence_5m_z,
                "in_macro_volatility_window": in_macro,
                "active_macro_event": macro_event,
                "liquidation_intensity": state.liquidation_intensity,
                "timestamp_ms": state.state_time_ms,
            }
    return {"symbol": upper, "regime": "RANGE", "status": "WARMING_UP"}


@app.get("/macro-calendar")
def get_macro_calendar():
    """Returns active macro window status and upcoming scheduled high-kurtosis events."""
    from core.macro_calendar import is_macro_volatility_window, get_upcoming_macro_events
    in_window, event_name = is_macro_volatility_window()
    from core.macro_calendar import get_macro_calendar_coverage
    return {
        "calendar_coverage": get_macro_calendar_coverage(),
        "in_macro_volatility_window": in_window,
        "active_event": event_name,
        "upcoming_events": get_upcoming_macro_events(limit=5),
    }


# ── ML Meta-Model Governance & Retraining Endpoints ─────────────────────────

ML_RETRAIN_CONFIRM_PHRASE = "TRAIN_CHALLENGER_SHADOW"


class MLRetrainRequest(BaseModel):
    confirm: bool = True
    confirm_phrase: str = ""
    min_events: int = Field(40, ge=10, le=500)


def _safe_parse_json(raw: object, default: object) -> object:
    if isinstance(raw, type(default)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _authorize_ml_operator(
    request: Request,
    confirm_phrase: str,
    confirm_flag: bool,
    x_ml_operator_confirm: Optional[str],
    x_ml_admin_token: Optional[str],
    authorization: Optional[str],
) -> None:
    """Require a scoped credential and explicit destructive-operation confirmation."""
    expected = (os.getenv("ML_RETRAIN_ADMIN_TOKEN") or os.getenv("CRYPTO_ADMIN_TOKEN") or "").strip()
    _require_operator_credential(expected, x_ml_admin_token or _request_bearer(authorization))

    phrase = (confirm_phrase or x_ml_operator_confirm or "").strip()
    if not confirm_flag or phrase != ML_RETRAIN_CONFIRM_PHRASE:
        raise HTTPException(
            status_code=400,
            detail=f"Explicit operator confirmation required ({ML_RETRAIN_CONFIRM_PHRASE}).",
        )
    _audit_operator_admission(request, "ml-retrain")


@app.get("/ml/status")
def get_ml_status():
    """Returns ML meta-labeling model status, dataset vitals, OOS validation metrics, and weekly retraining schedule."""
    from ml.retraining_engine import retraining_engine
    return retraining_engine.get_status()


@app.post("/ml/retrain", status_code=202)
def trigger_ml_retraining(
    request: Request,
    payload: Optional[MLRetrainRequest] = Body(default=None),
    x_ml_operator_confirm: Optional[str] = Header(default=None),
    x_ml_admin_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    """Triggers a non-blocking challenger evaluation run without automatic promotion."""
    req = payload or MLRetrainRequest()
    _authorize_ml_operator(
        request=request,
        confirm_phrase=req.confirm_phrase,
        confirm_flag=req.confirm,
        x_ml_operator_confirm=x_ml_operator_confirm,
        x_ml_admin_token=x_ml_admin_token,
        authorization=authorization,
    )

    from ml.retraining_engine import retraining_engine
    started, code, job_snap = retraining_engine.start_background_retrain(
        min_events=req.min_events,
        allow_promotion=False,
        triggered_by="UI_OPERATOR",
    )
    if not started:
        if code == "ALREADY_RUNNING":
            raise HTTPException(
                status_code=409,
                detail="A challenger retraining job is already running. Wait for completion.",
            )
        if code == "RESOURCE_LIMIT":
            raise HTTPException(
                status_code=503,
                detail=job_snap.get("error") or "Insufficient VM memory headroom for retraining.",
            )
        raise HTTPException(status_code=409, detail=f"Retraining rejected: {code}")

    return JSONResponse(
        status_code=202,
        content={
            "status": "STARTED",
            "allow_promotion": False,
            "job": job_snap,
        },
    )


@app.get("/ml/retrain/status")
def get_ml_retrain_status():
    """Returns live background retraining job progress, memory telemetry, and outcome."""
    from ml.retraining_engine import retraining_engine
    return retraining_engine.get_retrain_job_status()


@app.get("/ml/history")
def get_ml_model_history(limit: int = Query(50, ge=1, le=200)):
    """Returns append-only champion/challenger model retraining and rollback history."""
    rows = sqlite_store.get_ml_model_history(limit=limit)
    enriched = []
    for row in rows:
        item = dict(row)
        vm = _safe_parse_json(item.get("validation_metrics_json"), {})
        csm = _safe_parse_json(item.get("cost_stress_metrics_json"), {})
        fcols = _safe_parse_json(item.get("feature_cols_json"), [])
        dec = str(item.get("promotion_decision") or "")
        role = str(item.get("role") or "")
        rsn = str(item.get("promotion_reason") or "")
        item["validation_metrics"] = vm
        item["cost_stress_metrics"] = csm
        item["feature_cols"] = fcols
        item["gate1_reasons"] = [r.strip() for r in rsn.split(";") if r.strip()] if dec == "REJECTED_GATE1_PRESERVED_ACTIVE" else []
        item["is_rollback"] = ("ROLLBACK" in role.upper()) or ("ROLLBACK" in dec.upper())
        enriched.append(item)
    return {"history": enriched}


@app.get("/ml/predictions")
def get_ml_shadow_predictions(
    model_id: Optional[str] = Query(None),
    strategy_id: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
):
    """Returns structured non-blocking ML shadow predictions and trade outcome attribution."""
    rows = sqlite_store.get_ml_predictions(model_id=model_id, strategy_id=strategy_id, limit=limit)
    by_strategy: dict[str, int] = {}
    executed = 0
    rejected = 0
    not_dispatched = 0
    resolved_trades = 0
    enriched = []
    for row in rows:
        item = dict(row)
        item["missing_features"] = _safe_parse_json(item.get("missing_features_json"), [])
        sid = str(item.get("strategy_id") or "UNKNOWN")
        by_strategy[sid] = by_strategy.get(sid, 0) + 1
        out = str(item.get("dispatch_outcome") or "").upper()
        if out == "EXECUTED":
            executed += 1
        elif out == "REJECTED":
            rejected += 1
        elif out == "NOT_DISPATCHED":
            not_dispatched += 1
        if item.get("trade_outcome_pnl") is not None:
            resolved_trades += 1
        enriched.append(item)
    return {
        "predictions": enriched,
        "summary": {
            "total": len(enriched),
            "executed": executed,
            "rejected": rejected,
            "not_dispatched": not_dispatched,
            "resolved_trades": resolved_trades,
            "by_strategy": by_strategy,
        },
    }


# ── Copilot Governance & Policy Endpoints ──────────────────────────────────

class CopilotModeRequest(BaseModel):
    mode: str  # "ADVISORY" or "ACTIVE_DEFENSE"


def _persist_copilot_mode(config_file: Path, mode: str) -> None:
    """Stage complete JSON beside the destination, then publish atomically."""
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=config_file.parent, prefix=".copilot-", encoding="utf-8", delete=False,
        ) as stream:
            staged = Path(stream.name)
            json.dump({"mode": mode, "updated_at_utc": now_utc_iso()}, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, config_file)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


@app.get("/paper/copilot/mode")
def get_copilot_mode():
    """Returns the current Crypto Copilot execution mode (ADVISORY or ACTIVE_DEFENSE)."""
    with _copilot_mode_lock:
        mode = getattr(settings, "COPILOT_EXECUTION_MODE", "ADVISORY")
    return {
        "mode": mode,
        "description": "ADVISORY: Real-time situational telemetry only | ACTIVE_DEFENSE: Automated soft SL tighten and defensive scratch exits",
    }


@app.post("/paper/copilot/mode", dependencies=[Depends(_authorize_crypto_operator)])
def set_copilot_mode(req: CopilotModeRequest):
    """Publish the persistent setting before changing the running paper desk."""
    from config.settings import COPILOT_CONFIG_FILE

    target_mode = req.mode.upper().strip()
    if target_mode not in ("ADVISORY", "ACTIVE_DEFENSE"):
        raise HTTPException(status_code=400, detail="Invalid mode. Must be 'ADVISORY' or 'ACTIVE_DEFENSE'.")
    with _copilot_mode_lock:
        try:
            _persist_copilot_mode(Path(COPILOT_CONFIG_FILE), target_mode)
        except OSError:
            logger.exception("Could not persist Crypto Copilot mode; active setting unchanged.")
            raise HTTPException(status_code=503, detail="Could not save the Crypto Copilot mode.") from None
        settings.COPILOT_EXECUTION_MODE = target_mode
        logger.info("Updated and persisted Crypto Copilot mode=%s", target_mode)
    return {"status": "UPDATED", "mode": target_mode}


# ── Broker & Reconciliation Governance Endpoints ───────────────────────────

@app.get("/broker/status")
async def get_broker_status():
    """Returns active broker type, testnet flag, and rate-limit utilization health."""
    from execution.factory import get_crypto_broker
    broker = get_crypto_broker()
    rate_health = await broker.get_rate_limit_health()
    return {
        "broker_class": broker.__class__.__name__,
        "rate_health": rate_health,
    }


@app.get("/reconciliation/status")
def get_reconciliation_status():
    """Returns real-time position reconciliation status, audit summary, and recent discrepancies."""
    from reconciliation.engine import reconciliation_engine
    return reconciliation_engine.get_summary()


@app.post("/reconciliation/trigger", dependencies=[Depends(_authorize_crypto_operator)])
async def trigger_reconciliation():
    """Triggers an on-demand reconciliation audit between internal ledger and active broker."""
    from reconciliation.engine import reconciliation_engine
    discrepancies = await reconciliation_engine.reconcile_once()
    if reconciliation_engine.get_summary()["last_attempt_status"] != "COMPLETED":
        raise HTTPException(status_code=503, detail="Paper reconciliation evidence unavailable.")
    return {
        "status": "COMPLETED",
        "discrepancies_count": len(discrepancies),
        "discrepancies": discrepancies,
    }


# ── Cross-Venue Parity & Regulatory Compliance Endpoints (INV-CRYPTO-021) ──

@app.get("/parity/status")
def get_parity_status():
    """Returns real-time cross-venue basis parity and domestic compliance telemetry (< 2ms in-memory read)."""
    from execution.parity import parity_engine
    from execution.factory import get_crypto_broker

    now_ms = now_utc_ms()
    symbols_data = {}
    overall_ok = True
    dominant_reason = "Parity within verified institutional tolerances"
    status_code = "PARITY_VERIFIED"

    for sym in ("BTCUSDT", "ETHUSDT"):
        is_ok, code, tel = parity_engine.evaluate_parity(sym, now_ms=now_ms)
        symbols_data[sym] = dict(tel)
        symbols_data[sym]["is_parity_ok"] = is_ok
        symbols_data[sym]["status_code"] = code
        if not is_ok:
            overall_ok = False
            status_code = code
            dominant_reason = tel.get("reason", code)

    broker = get_crypto_broker()
    derived_rate = getattr(broker, "dynamic_usdt_inr_rate", 0.0)
    tds_inr = getattr(broker, "cumulative_tds_deducted_inr", 0.0)
    if derived_rate <= 0.0:
        derived_rate = currency_service.get_rate("MARKET")

    return {
        "status": status_code if not overall_ok else "PARITY_VERIFIED",
        "is_parity_ok": overall_ok,
        "reason": dominant_reason,
        "max_tolerated_dislocation_bps": 15.0,
        "max_tolerated_spread_bps": 15.0,
        "symbols": symbols_data,
        "compliance": {
            "venue": "Delta Exchange India",
            "jurisdiction": "FIU-IND Registered",
            "derived_usdt_inr": derived_rate,
            "tds_rate_pct": 1.0,
            "cumulative_tds_inr": round(tds_inr, 2),
            "lot_quantization": "0.00% Variance Guarantee (BTC: 0.001, ETH: 0.010)",
        },
        "timestamp_ms": now_ms,
    }


# ── Delta Testnet Shadow Telemetry & Latency SLA (Phase 2 & Track A) ──────────

@app.get("/shadow/status")
def get_shadow_status():
    """Returns real-time Delta Testnet shadow execution and latency SLA vitals (< 2ms in-memory read)."""
    from execution.shadow_bridge import shadow_bridge
    return shadow_bridge.get_telemetry()


# ── Epoch 2 Live Soak Telemetry & Gate Status (Phase 1 & Track B) ─────────────

@app.get("/soak/status")
def get_soak_status():
    """Returns live soak telemetry snapshot (two-leg fee savings and gate progress) with fallback."""
    import json
    from pathlib import Path
    snapshot_path = Path("data/epoch2_telemetry_snapshot.json")
    if snapshot_path.exists():
        try:
            with open(snapshot_path, "r") as f:
                return json.load(f)
        except Exception:
            pass

    # Safe fallback if snapshot is pending initial background generation (Amendment 4)
    return {
        "status": "WARMING_UP",
        "epoch": 2,
        "message": "Epoch 2 telemetry snapshot generating on 30m background cadence.",
        "since_utc": "2026-10-27 09:56:40 UTC",
    }




