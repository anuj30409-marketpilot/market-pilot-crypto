"""Read-only exact-commit preflight wrapper around deploy/verify_crypto_release.py."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Optional

from tools.crypto_pilot.git_utils import current_commit, working_tree_is_clean


def run(
    root: Path,
    *,
    commit: Optional[str] = None,
    expect_current: Optional[str] = None,
    local_only: bool = False,
    allow_dirty: bool = False,
    rollback_db: Optional[Path] = None,
    rollback_db_sha256: Optional[str] = None,
    host: Optional[str] = None,
    known_hosts: Optional[Path] = None,
    identity: Optional[Path] = None,
) -> int:
    """Run read-only release preflight on an exact Git commit without deploying."""
    if not allow_dirty and not working_tree_is_clean(root, tracked_only=True):
        raise RuntimeError(
            "Tracked files have uncommitted changes. Commit first or pass --allow-dirty for local testing."
        )

    target_commit = commit or current_commit(root, full=True)

    if local_only:
        if any((host, known_hosts, identity)):
            raise RuntimeError("--local-only cannot be combined with remote VM2 options.")
        root_str = str(root)
        if root_str not in sys.path:
            sys.path.insert(0, root_str)
        from deploy.verify_crypto_release import archive_candidate, run_offline_suite

        archive = archive_candidate(root, target_commit)
        env_sha = run_offline_suite(archive, Path(sys.executable))
        receipt = {
            "outcome": "LOCAL_ARCHIVE_PREFLIGHT_PASSED_NOT_DEPLOYED",
            "candidate_commit": target_commit,
            "candidate_git_archive_sha256": hashlib.sha256(archive).hexdigest(),
            "local_test_environment_sha256": env_sha,
        }
        print(json.dumps(receipt, sort_keys=True))
        return 0

    if not expect_current:
        raise RuntimeError(
            "Provide --expect-current <40-char-sha> or use --local-only for exact-commit offline verification."
        )

    command = [
        sys.executable,
        str(root / "deploy" / "verify_crypto_release.py"),
        "--commit",
        target_commit,
        "--expect-current",
        expect_current,
        "--repo",
        str(root),
        "--python",
        sys.executable,
    ]
    if rollback_db is not None:
        command.extend(["--rollback-db", str(rollback_db)])
    if rollback_db_sha256:
        command.extend(["--rollback-db-sha256", rollback_db_sha256])
    if host:
        command.extend(["--host", host])
    if known_hosts is not None:
        command.extend(["--known-hosts", str(known_hosts)])
    if identity is not None:
        command.extend(["--identity", str(identity)])

    subprocess.run(command, cwd=root, check=True)
    return 0
