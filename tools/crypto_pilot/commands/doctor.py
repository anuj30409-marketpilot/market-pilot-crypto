"""Doctor subcommand for Market Pilot Crypto."""
from __future__ import annotations

import importlib.util
import platform
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from tools.crypto_pilot.git_utils import hooks_path

CORE_MODULES = (
    "websockets",
    "httpx",
    "orjson",
    "fastapi",
    "uvicorn",
    "pydantic",
    "pyarrow",
    "duckdb",
    "numpy",
    "pandas",
    "dotenv",
)

REQUIRED_TOOLS = (
    "deploy/run_offline_crypto_tests.py",
    "deploy/verify_crypto_release.py",
    "scripts/test_quant_invariants.py",
)


def _size(path: Path) -> str:
    if not path.exists():
        return "missing"
    size = float(path.stat().st_size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "unknown"


def _check_sqlite_ro(database: Path) -> tuple[bool, str]:
    try:
        uri = f"{database.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only=ON")
            result = conn.execute("PRAGMA quick_check").fetchall()
        if result == [("ok",)]:
            return True, "ok"
        return False, f"unexpected quick_check: {result}"
    except sqlite3.Error as error:
        return False, f"error - {error}"


def run(root: Path) -> int:
    """Verify local environment, dependencies, paper policy, and read-only DB health."""
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from config.release_policy import is_paper_runtime

    ok = True
    database = root / "data" / "crypto_research.db"
    venv_python = root / ".venv" / ("Scripts" if sys.platform.startswith("win") else "bin") / (
        "python.exe" if sys.platform.startswith("win") else "python"
    )
    git_bin = shutil.which("git")
    pytest_spec = importlib.util.find_spec("pytest")
    ruff_spec = importlib.util.find_spec("ruff")
    missing_modules = [mod for mod in CORE_MODULES if importlib.util.find_spec(mod) is None]
    missing_tools = [rel for rel in REQUIRED_TOOLS if not (root / rel).is_file()]
    paper_ok = is_paper_runtime()
    active_hooks = hooks_path(root)
    hooks_ok = (
        active_hooks == ".githooks"
        and (root / ".githooks" / "pre-commit").is_file()
        and (root / ".githooks" / "pre-push").is_file()
    )

    print("Market Pilot Crypto doctor")
    print("--------------------------")
    print("Root        :", root)
    print("Platform    :", sys.platform)
    print("Python      :", f"{sys.executable} ({platform.python_version()})")
    print("Virtualenv  :", str(venv_python) if venv_python.exists() else "missing")
    print("Git         :", git_bin or "missing")
    print("Git hooks   :", "active (.githooks)" if hooks_ok else "INACTIVE (run: ./mpc install-hooks)")
    print("pytest      :", "available" if pytest_spec else "missing")
    print("ruff        :", "available" if ruff_spec else "optional/not installed")
    print("Core deps   :", "all present" if not missing_modules else f"missing: {', '.join(missing_modules)}")
    print("Paper gate  :", "PAPER_ONLY_VERIFIED" if paper_ok else "BLOCKED_NON_PAPER")
    print("Release kit :", "all present" if not missing_tools else f"missing: {', '.join(missing_tools)}")
    print("Database    :", _size(database))

    if not git_bin or not hooks_ok or pytest_spec is None or missing_modules or missing_tools or not paper_ok:
        ok = False

    if database.exists():
        db_ok, db_msg = _check_sqlite_ro(database)
        print("SQLite (ro) :", db_msg)
        if not db_ok:
            ok = False

    print(
        "Safety      : paper-only (INV-CRYPTO-001); read-only DB check; "
        "isolated from Indian desk (INV-CRYPTO-010)"
    )
    return 0 if ok else 1
