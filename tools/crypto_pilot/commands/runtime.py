"""Paper-only local runtime commands for Market Pilot Crypto."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping, Optional

PAPER_LOCK_ENV = {
    "CRYPTO_EXECUTION_MODE": "PAPER",
    "ALLOW_LIVE_CRYPTO_EXECUTION": "0",
}


def _paper_environment(overrides: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    environment = os.environ.copy()
    if overrides:
        environment.update(overrides)
    # Enforce INV-CRYPTO-001 regardless of caller environment or overrides.
    environment.update(PAPER_LOCK_ENV)
    return environment


def api(root: Path, *, host: str = "127.0.0.1", port: int = 8800, reload: bool = False) -> int:
    """Start only the Crypto FastAPI server locally in verified paper-only mode."""
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "api.server:app",
        "--host",
        host,
        "--port",
        str(port),
    ]
    if reload:
        command.append("--reload")
    print(f"Starting Crypto API (paper-only) on http://{host}:{port}/docs")
    return subprocess.call(command, cwd=root, env=_paper_environment())


def daemon(root: Path) -> int:
    """Start the local Crypto paper research daemon (main.py) in paper-only mode."""
    print("Starting Market Pilot Crypto local daemon in verified paper-only mode (INV-CRYPTO-001).")
    return subprocess.call([sys.executable, "main.py"], cwd=root, env=_paper_environment())
