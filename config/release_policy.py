"""Paper process startup policy. Does not look up or disclose credentials."""
import os


def is_paper_runtime(environ=None) -> bool:
    env = os.environ if environ is None else environ
    mode = env.get("CRYPTO_EXECUTION_MODE", "PAPER").strip().upper()
    live = env.get("ALLOW_LIVE_CRYPTO_EXECUTION", "0").strip().lower()
    return mode in ("PAPER", "LIVE_PAPER") and live in ("", "0", "false", "no", "off")


def require_paper_runtime(environ=None):
    if not is_paper_runtime(environ):
        raise RuntimeError("Crypto Pilot startup held: process configuration is not verified paper-only")
