"""Paper performance cohorts by entry time. Importing this module never opens a database."""

EPOCH_2_START_MS = 1793095000000  # 6c62475, maker routing
EPOCH_3_START_MS = 1793233000000  # v2.5, risk quantization
EPOCH_4_START_MS = 1793944030000  # bd6f78c, completed bars
EPOCH_5_START_MS = 1796492000000  # 24858a4, S5 ATR exits, SH4 shadow, SH1/S5 taker
EPOCH_STARTS = {
    "EPOCH_2": EPOCH_2_START_MS,
    "EPOCH_3": EPOCH_3_START_MS,
    "EPOCH_4": EPOCH_4_START_MS,
    "EPOCH_5": EPOCH_5_START_MS,
}
ACTIVE_EPOCH = "EPOCH_5"
# Inclusive lower bound, exclusive upper bound. A trade remains in its entry cohort.
EPOCH_BOUNDS = {
    "EPOCH_1": (None, EPOCH_2_START_MS),
    "EPOCH_2": (EPOCH_2_START_MS, EPOCH_3_START_MS),
    "EPOCH_3": (EPOCH_3_START_MS, EPOCH_4_START_MS),
    "EPOCH_4": (EPOCH_4_START_MS, EPOCH_5_START_MS),
    "EPOCH_5": (EPOCH_5_START_MS, None),
}


def normalize_horizon(epoch: str) -> str:
    name = (epoch or "").strip().upper()
    if name == "ALL":
        return "ALL_TIME"
    if name not in EPOCH_BOUNDS and name not in ("ALL_TIME", "ROLLING_100"):
        raise ValueError("Unknown paper performance horizon")
    return name


def is_market_paper_trade(row: dict) -> bool:
    """Synthetic dispatches may close with ordinary exit reasons."""
    return (
        row.get("execution_mode") == "LIVE_PAPER"
        and str(row.get("exit_reason") or "").strip().upper() not in
        ("TEST_CLOSE", "TEST_DISPATCH", "ADMIN_PURGE")
        and not str(row.get("candidate_id") or "").strip().upper().startswith(
            ("TEST", "CAND-TEST", "SYNTHETIC", "CAND-SYNTHETIC")
        )
    )


def paper_desk(desk: str) -> str:
    name = (desk or "").strip().upper()
    if name in ("OVERMIND", "OVERMIND_AI", "SUPERHUMAN"):
        return "SUPERHUMAN"
    return name
