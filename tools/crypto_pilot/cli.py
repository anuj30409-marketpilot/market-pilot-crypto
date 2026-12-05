"""Argument parser and entrypoint for the Market Pilot Crypto CLI."""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

from tools.crypto_pilot.commands import checks, doctor, preflight, runtime, status
from tools.crypto_pilot.git_utils import install_hooks

ROOT = Path(__file__).resolve().parents[2]


def _install_hooks_handler(_args: argparse.Namespace) -> int:
    install_hooks(ROOT)
    print("Enabled Git blocking hooks: core.hooksPath=.githooks (pre-commit + pre-push active)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser for ``python -m tools.crypto_pilot``."""
    parser = argparse.ArgumentParser(
        prog="crypto-pilot",
        description="Cross-platform Market Pilot Crypto repository & pre-VM2 verification CLI",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    status_parser = commands.add_parser(
        "status",
        help="Show repository, paper-gate, and safety invariant status.",
    )
    status_parser.set_defaults(handler=lambda _: status.run(ROOT))

    doctor_parser = commands.add_parser(
        "doctor",
        help="Check local Python dependencies, release tooling, and read-only SQLite health.",
    )
    doctor_parser.set_defaults(handler=lambda _: doctor.run(ROOT))

    check_parser = commands.add_parser(
        "check",
        help="Compile modules and run focused, invariant, or full pre-VM2 offline tests.",
    )
    check_parser.add_argument(
        "--full",
        action="store_true",
        help="Run the full network-shielded offline test suite plus quantitative invariants.",
    )
    check_parser.add_argument(
        "--invariants",
        action="store_true",
        help="Compile modules and run only the quantitative & risk invariant suite.",
    )
    check_parser.set_defaults(
        handler=lambda args: checks.run(
            ROOT,
            full=args.full,
            invariants_only=args.invariants,
        ),
    )

    preflight_parser = commands.add_parser(
        "preflight",
        help="Run read-only exact-commit preflight (never deploys or writes to VM2).",
    )
    preflight_parser.add_argument(
        "--local-only",
        action="store_true",
        help="Extract the exact Git commit archive to a temp directory and run the offline suite.",
    )
    preflight_parser.add_argument("--commit", help="Candidate 40-char Git SHA (defaults to HEAD).")
    preflight_parser.add_argument("--expect-current", help="Expected 40-char SHA currently running on VM2.")
    preflight_parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow running preflight on HEAD even when tracked files have uncommitted edits.",
    )
    preflight_parser.add_argument("--rollback-db", type=Path, help="Standalone SQLite rollback backup path.")
    preflight_parser.add_argument("--rollback-db-sha256", help="Expected SHA-256 of the rollback backup.")
    preflight_parser.add_argument("--host", help="Verified ubuntu@VM2 host for read-only readiness probe.")
    preflight_parser.add_argument("--known-hosts", type=Path, help="Pinned known_hosts file.")
    preflight_parser.add_argument("--identity", type=Path, help="SSH private key path.")
    preflight_parser.set_defaults(
        handler=lambda args: preflight.run(
            ROOT,
            commit=args.commit,
            expect_current=args.expect_current,
            local_only=args.local_only,
            allow_dirty=args.allow_dirty,
            rollback_db=args.rollback_db,
            rollback_db_sha256=args.rollback_db_sha256,
            host=args.host,
            known_hosts=args.known_hosts,
            identity=args.identity,
        ),
    )

    api_parser = commands.add_parser(
        "api",
        help="Run only the local FastAPI telemetry server in paper-only mode.",
    )
    api_parser.add_argument("--host", default="127.0.0.1")
    api_parser.add_argument("--port", type=int, default=8800)
    api_parser.add_argument("--reload", action="store_true")
    api_parser.set_defaults(
        handler=lambda args: runtime.api(ROOT, host=args.host, port=args.port, reload=args.reload),
    )

    run_parser = commands.add_parser(
        "run",
        aliases=["daemon"],
        help="Run the local Crypto paper research daemon (main.py) in paper-only mode.",
    )
    run_parser.set_defaults(handler=lambda _: runtime.daemon(ROOT))

    hooks_parser = commands.add_parser(
        "install-hooks",
        help="Enable repository pre-commit and pre-push blocking hooks via core.hooksPath.",
    )
    hooks_parser.set_defaults(handler=_install_hooks_handler)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse CLI arguments, execute the selected handler, and normalize exit codes."""
    arguments = build_parser().parse_args(argv)
    try:
        return int(arguments.handler(arguments))
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr, file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
        return int(error.returncode or 1)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
