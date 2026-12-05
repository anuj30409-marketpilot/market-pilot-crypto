"""Pre-VM2 local verification checks for Market Pilot Crypto."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PAPER_SAFE_ENV = {
    "CRYPTO_EXECUTION_MODE": "PAPER",
    "ALLOW_LIVE_CRYPTO_EXECUTION": "0",
    "PYTHONDONTWRITEBYTECODE": "1",
}

COMPILE_TARGETS = (
    "main.py",
    "api",
    "collectors",
    "config",
    "core",
    "deploy",
    "execution",
    "ml",
    "paper",
    "reconciliation",
    "storage",
    "strategies",
    "tools",
)

FOCUSED_TESTS = (
    "scripts/test_crypto_pilot_cli.py",
    "scripts/test_quant_invariants.py",
    "scripts/test_crypto_paper_process_gate.py",
    "scripts/test_crypto_operator_boundary.py",
    "scripts/test_crypto_release_preflight.py",
    "scripts/test_os_foundation.py",
    "scripts/test_phase4_dispatcher.py",
    "scripts/test_track1_execution_safety.py",
)


def _paper_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(PAPER_SAFE_ENV)
    return env


def _run(command: list[str], root: Path) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=root, env=_paper_env(), check=True)


def run(
    root: Path,
    *,
    full: bool = False,
    invariants_only: bool = False,
) -> int:
    """Compile Python modules and run focused, invariant, or full offline tests."""
    if full and invariants_only:
        raise RuntimeError("--full and --invariants cannot be combined.")

    _run([sys.executable, "-m", "compileall", "-q", *COMPILE_TARGETS], root)

    if invariants_only:
        _run([sys.executable, "scripts/test_quant_invariants.py"], root)
    elif full:
        _run([sys.executable, "deploy/run_offline_crypto_tests.py"], root)
        _run([sys.executable, "scripts/test_quant_invariants.py"], root)
    else:
        _run(
            [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", *FOCUSED_TESTS],
            root,
        )
        _run([sys.executable, "scripts/test_quant_invariants.py"], root)

    print("Market Pilot Crypto checks passed.")
    return 0
