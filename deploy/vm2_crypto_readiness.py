"""Read-only server-side readiness probe. Emits only explicitly approved metadata."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import urllib.request

APP = Path("/home/ubuntu/market-pilot-crypto")
UNIT = "crypto-pilot.service"
RECONCILED_STATES = ("CLOSED", "LIQUIDATED")


def run(*args):
    return subprocess.check_output(args, text=True, timeout=5, env={"PATH": "/usr/bin:/bin", "GIT_OPTIONAL_LOCKS": "0"}).strip()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise RuntimeError("Release-status redirects are not allowed")


def current_runtime_attestation():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open("http://127.0.0.1:8800/release/status", timeout=2) as response:
            if response.status != 200 or response.geturl() != "http://127.0.0.1:8800/release/status":
                raise RuntimeError("Unexpected release-status response")
            state = json.loads(response.read(16384))
    except Exception:
        raise SystemExit("Release held: no trustworthy runtime paper-only attestation") from None
    return state


def audit_ledger(path):
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2) as conn:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute("""
            SELECT
                COALESCE(SUM(CASE WHEN status IN (?,?) THEN 0 ELSE 1 END),0),
                COALESCE(SUM(CASE WHEN execution_mode='LIVE_EXCHANGE' THEN 1 ELSE 0 END),0)
            FROM crypto_paper_positions
        """, RECONCILED_STATES).fetchone()
        unresolved = conn.execute("""
            SELECT COUNT(*) FROM crypto_order_recovery_ledger
            WHERE COALESCE(state,'UNKNOWN') NOT IN ('RESOLVED_NOT_PLACED','RESOLVED_CANCELLED')
        """).fetchone()[0]
    if any(row) or unresolved:
        raise SystemExit("Release held: active positions, live receipts, or unresolved recovery")
    return {"open_or_unclassified_positions": row[0], "live_execution_rows": row[1], "unresolved_recovery": unresolved}


def validate_runtime_attestation(runtime, expected):
    if not isinstance(runtime, dict) or runtime.get("paper_only") is not True or runtime.get("revision") != expected:
        raise SystemExit("Release held: Paper-only mode and running revision not both proven")
    if runtime.get("operator_auth_configured") is not True:
        raise SystemExit("Release held: the running Crypto operator boundary is not configured")


def main(expected):
    if not re.fullmatch(r"[0-9a-f]{40}", expected):
        raise SystemExit("Expected an exact 40-character Git pin")
    if not APP.is_dir() or APP.resolve() != APP:
        raise SystemExit("Release held: unexpected application path")
    if run("systemctl", "is-active", UNIT) != "active":
        raise SystemExit("Release held: Crypto service is not active")
    working_dir = run("systemctl", "show", UNIT, "--property=WorkingDirectory", "--value")
    pid = int(run("systemctl", "show", UNIT, "--property=MainPID", "--value"))
    if pid <= 1 or Path(working_dir) != APP or Path(os.readlink(f"/proc/{pid}/cwd")) != APP:
        raise SystemExit("Release held: running Crypto service role not verified")
    if run("git", "-C", str(APP), "rev-parse", "HEAD") != expected:
        raise SystemExit("Release held: current Crypto revision drifted")
    if run("git", "-C", str(APP), "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit("Release held: tracked Crypto checkout is dirty")
    runtime = current_runtime_attestation()
    validate_runtime_attestation(runtime, expected)
    result = {"service": UNIT, "revision": expected, "paper_only": True,
              "operator_auth_configured": True, **audit_ledger(APP / "data" / "crypto_research.db")}
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1])
