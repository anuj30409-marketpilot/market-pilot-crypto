"""Status subcommand for Market Pilot Crypto."""
from __future__ import annotations

import platform
import sys
from pathlib import Path

from tools.crypto_pilot.git_utils import current_branch, current_commit, working_tree_is_clean


def _paper_gate_status(root: Path) -> str:
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from config.release_policy import is_paper_runtime

    return "PAPER_ONLY_VERIFIED" if is_paper_runtime() else "BLOCKED_NON_PAPER"


def run(root: Path) -> int:
    """Print repository, paper-gate, and safety invariant status."""
    database = root / "data" / "crypto_research.db"
    ml_metadata = root / "data" / "ml_metadata.json"
    release_gate = root / "deploy" / "verify_crypto_release.py"

    print("Market Pilot Crypto status")
    print("--------------------------")
    print("Root        :", root)
    print("Branch      :", current_branch(root))
    print("Commit      :", f"{current_commit(root)} ({current_commit(root, full=True)})")
    print("Worktree    :", "clean" if working_tree_is_clean(root) else "dirty")
    print("Python      :", f"{sys.executable} ({platform.python_version()})")
    print("Paper gate  :", _paper_gate_status(root))
    print("Database    :", "present" if database.exists() else "missing")
    print("ML metadata :", "present" if ml_metadata.exists() else "missing")
    print("Release gate:", "present" if release_gate.exists() else "missing")
    print(
        "Safety      : paper-only (INV-CRYPTO-001); isolated from Indian desk "
        "(INV-CRYPTO-010); no autonomous VM2 deploy (INV-OPS-001)"
    )
    return 0
