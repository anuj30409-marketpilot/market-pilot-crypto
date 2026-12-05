"""Offline-safe contract tests for the Market Pilot Crypto CLI."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tools.crypto_pilot import git_utils
from tools.crypto_pilot.cli import build_parser, main
from tools.crypto_pilot.commands import checks, doctor, preflight, runtime, status

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_all_subcommands_parse() -> None:
    parser = build_parser()
    sha = "a" * 40
    commands = (
        ["status"],
        ["doctor"],
        ["check"],
        ["check", "--full"],
        ["check", "--invariants"],
        ["preflight", "--local-only"],
        ["preflight", "--expect-current", sha],
        ["api", "--reload"],
        ["run"],
        ["daemon"],
        ["install-hooks"],
    )
    for command in commands:
        arguments = parser.parse_args(command)
        assert callable(arguments.handler), f"Handler not callable for {command}"


def test_runtime_enforces_paper_only_env() -> None:
    with patch.dict(
        os.environ,
        {"CRYPTO_EXECUTION_MODE": "LIVE_EXCHANGE", "ALLOW_LIVE_CRYPTO_EXECUTION": "1"},
    ):
        with patch("tools.crypto_pilot.commands.runtime.subprocess.call", return_value=0) as mock_call:
            assert runtime.api(REPO_ROOT) == 0
        env_api = mock_call.call_args.kwargs["env"]
        assert env_api["CRYPTO_EXECUTION_MODE"] == "PAPER"
        assert env_api["ALLOW_LIVE_CRYPTO_EXECUTION"] == "0"
        assert mock_call.call_args.kwargs["cwd"] == REPO_ROOT

        with patch("tools.crypto_pilot.commands.runtime.subprocess.call", return_value=0) as mock_call:
            assert runtime.daemon(REPO_ROOT) == 0
        env_daemon = mock_call.call_args.kwargs["env"]
        assert env_daemon["CRYPTO_EXECUTION_MODE"] == "PAPER"
        assert env_daemon["ALLOW_LIVE_CRYPTO_EXECUTION"] == "0"
        assert mock_call.call_args.args[0][1] == "main.py"


def test_check_commands_enforce_paper_env_and_flag_conflicts() -> None:
    with pytest.raises(RuntimeError, match="cannot be combined"):
        checks.run(REPO_ROOT, full=True, invariants_only=True)

    with patch("tools.crypto_pilot.commands.checks.subprocess.run") as mock_run:
        assert checks.run(REPO_ROOT) == 0
    assert mock_run.call_count == 3
    for call in mock_run.call_args_list:
        env = call.kwargs["env"]
        assert env["CRYPTO_EXECUTION_MODE"] == "PAPER"
        assert env["ALLOW_LIVE_CRYPTO_EXECUTION"] == "0"

    with patch("tools.crypto_pilot.commands.checks.subprocess.run") as mock_run:
        assert checks.run(REPO_ROOT, full=True) == 0
    invoked = [call.args[0] for call in mock_run.call_args_list]
    assert any("deploy/run_offline_crypto_tests.py" in cmd for cmd in invoked)
    assert any("scripts/test_quant_invariants.py" in cmd for cmd in invoked)

    with patch("tools.crypto_pilot.commands.checks.subprocess.run") as mock_run:
        assert checks.run(REPO_ROOT, invariants_only=True) == 0
    assert mock_run.call_count == 2


def test_preflight_blocks_dirty_worktree_unless_allowed() -> None:
    with patch("tools.crypto_pilot.commands.preflight.working_tree_is_clean", return_value=False):
        with pytest.raises(RuntimeError, match="uncommitted changes"):
            preflight.run(REPO_ROOT, local_only=True)

    with patch("tools.crypto_pilot.commands.preflight.working_tree_is_clean", return_value=True), patch(
        "tools.crypto_pilot.commands.preflight.current_commit", return_value="a" * 40
    ):
        with pytest.raises(RuntimeError, match="cannot be combined"):
            preflight.run(REPO_ROOT, local_only=True, host="ubuntu@example.invalid")

        with pytest.raises(RuntimeError, match="--expect-current"):
            preflight.run(REPO_ROOT)


def test_status_prints_paper_safety_without_spawning_git(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("tools.crypto_pilot.commands.status.current_branch", return_value="main"), patch(
        "tools.crypto_pilot.commands.status.current_commit",
        side_effect=lambda _root, full=False: "a" * 40 if full else "aaaaaaa",
    ), patch("tools.crypto_pilot.commands.status.working_tree_is_clean", return_value=True):
        assert status.run(REPO_ROOT) == 0

    out = capsys.readouterr().out
    assert "PAPER_ONLY_VERIFIED" in out
    assert "INV-CRYPTO-001" in out
    assert "INV-OPS-001" in out


def test_main_normalizes_errors() -> None:
    with patch("tools.crypto_pilot.commands.checks.subprocess.run", side_effect=RuntimeError("boom")):
        assert main(["check"]) == 1


def test_wrappers_are_portable() -> None:
    bash_wrapper = (REPO_ROOT / "mpc").read_text(encoding="utf-8")
    ps_wrapper = (REPO_ROOT / "mpc.ps1").read_text(encoding="utf-8")
    pre_commit = (REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    pre_push = (REPO_ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8")
    ci_workflow = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert "-m tools.crypto_pilot" in bash_wrapper
    assert "-m tools.crypto_pilot" in ps_wrapper
    assert ".venv\\Scripts\\python.exe" in ps_wrapper
    assert "mpc\" check" in pre_commit
    assert "CRYPTO_EXECUTION_MODE=\"PAPER\"" in pre_commit
    assert "check --full" in pre_push
    assert "preflight --local-only" in pre_push
    assert "CRYPTO_EXECUTION_MODE=\"PAPER\"" in pre_push
    assert "ruff check --select=E9,F821,F822,F823" in ci_workflow
    assert "./mpc check --full" in ci_workflow
    assert "./mpc preflight --local-only" in ci_workflow

    for content in (bash_wrapper, ps_wrapper, pre_commit, pre_push, ci_workflow):
        assert "/Users/" not in content
        assert "C:\\Users" not in content
        assert "AppData" not in content
        assert "/home/ubuntu" not in content


def test_install_hooks_configures_githooks(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("tools.crypto_pilot.git_utils.run_git", return_value="") as mock_git:
        assert main(["install-hooks"]) == 0
    mock_git.assert_called_once_with(REPO_ROOT, "config", "core.hooksPath", ".githooks")
    assert "core.hooksPath=.githooks" in capsys.readouterr().out


def test_doctor_requires_active_git_hooks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".githooks").mkdir()
    (tmp_path / ".githooks" / "pre-commit").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (tmp_path / ".githooks" / "pre-push").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (tmp_path / "deploy").mkdir()
    (tmp_path / "scripts").mkdir()
    for rel in (
        "deploy/run_offline_crypto_tests.py",
        "deploy/verify_crypto_release.py",
        "scripts/test_quant_invariants.py",
    ):
        (tmp_path / rel).write_text("", encoding="utf-8")

    with patch("tools.crypto_pilot.commands.doctor.shutil.which", return_value="/usr/bin/git"):
        with patch("tools.crypto_pilot.commands.doctor.hooks_path", return_value=""):
            assert doctor.run(tmp_path) == 1
        assert "INACTIVE" in capsys.readouterr().out

        with patch("tools.crypto_pilot.commands.doctor.hooks_path", return_value=".githooks"):
            assert doctor.run(tmp_path) == 0
        assert "active (.githooks)" in capsys.readouterr().out
