"""Git inspection helpers for the Market Pilot Crypto CLI."""
from __future__ import annotations

import subprocess
from pathlib import Path


def run_git(root: Path, *arguments: str) -> str:
    """Run a read-only git command in ``root`` and return stripped stdout."""
    result = subprocess.run(
        ["git", *arguments],
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def current_branch(root: Path) -> str:
    """Return the active branch name, or ``HEAD`` when detached."""
    branch = run_git(root, "branch", "--show-current")
    return branch or "HEAD"


def current_commit(root: Path, *, full: bool = False) -> str:
    """Return the current HEAD commit SHA (short by default, 40-char when ``full``)."""
    args = ("rev-parse", "HEAD") if full else ("rev-parse", "--short", "HEAD")
    return run_git(root, *args)


def working_tree_is_clean(root: Path, *, tracked_only: bool = False) -> bool:
    """Return True when the git working tree has no pending changes."""
    args = ["status", "--porcelain"]
    if tracked_only:
        args.append("--untracked-files=no")
    return not run_git(root, *args)


def hooks_path(root: Path) -> str:
    """Return configured ``core.hooksPath``, or empty string if unset."""
    result = subprocess.run(
        ["git", "config", "--get", "core.hooksPath"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def install_hooks(root: Path) -> str:
    """Enable repository blocking hooks by setting ``core.hooksPath=.githooks``."""
    run_git(root, "config", "core.hooksPath", ".githooks")
    return ".githooks"
