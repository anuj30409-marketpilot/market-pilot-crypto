#!/usr/bin/env python3
"""Build a local preflight receipt; optional VM2 check does not deploy or write."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
import tempfile

SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
HOST = re.compile(r"ubuntu@[a-zA-Z0-9][a-zA-Z0-9.-]+")
REQUIRED_TABLES = {"crypto_paper_positions", "crypto_candidate_ledger", "crypto_candles_1m"}
SCRIPT_ROOT = Path(__file__).resolve().parent

if __package__:
    from .rehearse_crypto_restore import exercise_restore
else:
    from rehearse_crypto_restore import exercise_restore


def sha256_file(path):
    with path.open("rb") as f:
        checksum = hashlib.sha256()
        for block in iter(lambda: f.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def verify_rollback_backup(path, expected_hash):
    """Verify a standalone SQLite backup, without opening the running database."""
    if not path.is_file() or not DIGEST.fullmatch(expected_hash):
        raise ValueError("Provide a backup file and an exact SHA-256")
    if any(Path(f"{path}{ext}").exists() for ext in ("-wal", "-shm", "-journal")):
        raise ValueError("Backup is not a standalone snapshot")
    if sha256_file(path) != expected_hash:
        raise ValueError("Provided rollback backup SHA-256 does not match")
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Rollback DB failed SQLite quick_check")
        found = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not REQUIRED_TABLES <= found:
            raise ValueError("Backup does not contain the expected Crypto Pilot ledger")
    return expected_hash


def run_git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def archive_candidate(repo, commit):
    if not SHA.fullmatch(commit):
        raise ValueError("A full lowercase 40-character Git commit is required")
    actual = run_git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    if actual != commit:
        raise ValueError("Git commit does not match the requested full pin")
    return run_git(repo, "archive", "--format=tar", commit)


def extract_pinned_archive(archive, target):
    """Refuse link and special entries; nothing in the archive may escape staging."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stage:
        for member in stage:
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Unsafe Git archive path")
            output = target / relative
            if member.isdir():
                output.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                output.parent.mkdir(parents=True, exist_ok=True)
                with stage.extractfile(member) as src, output.open("xb") as dst:
                    while True:
                        data = src.read(1024 * 1024)
                        if not data:
                            break
                        dst.write(data)
            else:
                raise ValueError("Git archive contains a link or special entry")


def run_offline_suite(archive, python_bin):
    with tempfile.TemporaryDirectory(prefix="crypto-release-") as raw:
        stage = Path(raw)
        extract_pinned_archive(archive, stage)
        runner = stage / "deploy" / "run_offline_crypto_tests.py"
        env = {"PATH": "/usr/bin:/bin", "HOME": str(stage), "PYTHONDONTWRITEBYTECODE": "1",
               "CRYPTO_EXECUTION_MODE": "PAPER", "ALLOW_LIVE_CRYPTO_EXECUTION": "0"}
        subprocess.run([str(python_bin.absolute()), str(runner)], env=env, cwd=stage, check=True, timeout=300)
        fingerprint = subprocess.check_output([
            str(python_bin.absolute()), "-c",
            "import importlib.metadata as m; print(chr(10).join(d.metadata.get('Name','')+'=='+d.version for d in m.distributions()))",
        ], cwd=stage, env=env, timeout=30)
        # Output only a digest, never dependency URLs or tokens.
        return hashlib.sha256(b"\n".join(sorted(fingerprint.splitlines()))).hexdigest()


def check_remote(args):
    if not HOST.fullmatch(args.host) or not args.known_hosts.is_file() or not args.identity.is_file():
        raise ValueError("Provide the verified ubuntu@VM2 hostname, pinned known_hosts, and SSH identity")
    cmd = ["ssh", "-T", "-a", "-x", "-F", "/dev/null", "-o", "BatchMode=yes",
           "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=yes",
           "-o", "GlobalKnownHostsFile=/dev/null", "-o", "IdentitiesOnly=yes",
           "-o", "ClearAllForwardings=yes", "-o", f"UserKnownHostsFile={args.known_hosts.resolve()}",
           "-i", str(args.identity.resolve()), args.host, "python3", "-", args.expect_current]
    job = subprocess.run(cmd, input=(SCRIPT_ROOT / "vm2_crypto_readiness.py").read_bytes(),
                         check=True, stdout=subprocess.PIPE, timeout=30)
    return json.loads(job.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--expect-current", required=True)
    parser.add_argument("--repo", type=Path, default=SCRIPT_ROOT.parent)
    parser.add_argument("--python", type=Path, required=True, help="Isolated test interpreter with dependencies")
    parser.add_argument("--rollback-db", type=Path)
    parser.add_argument("--rollback-db-sha256")
    parser.add_argument("--host", help="If omitted, verify candidate only; no connection is opened")
    parser.add_argument("--known-hosts", type=Path)
    parser.add_argument("--identity", type=Path)
    args = parser.parse_args()
    if not SHA.fullmatch(args.expect_current) or args.expect_current == args.commit:
        parser.error("Provide the exact current commit, different from the candidate")
    if args.host and not all((args.known_hosts, args.identity, args.rollback_db, args.rollback_db_sha256)):
        parser.error("Remote preflight needs pinned host identity and verified rollback snapshot")
    if bool(args.rollback_db) != bool(args.rollback_db_sha256):
        parser.error("Rollback file and digest are required together")

    archive = archive_candidate(args.repo, args.commit)
    prior = archive_candidate(args.repo, args.expect_current)
    if run_git(args.repo, "show", f"{args.commit}:requirements.txt") != run_git(
        args.repo, "show", f"{args.expect_current}:requirements.txt"
    ):
        raise SystemExit("Release held: requirements changed; verify a separate pinned VM2 environment")
    rollback = verify_rollback_backup(args.rollback_db, args.rollback_db_sha256) if args.rollback_db else None
    dependencies = run_offline_suite(archive, args.python)
    restore = exercise_restore(extract_pinned_archive, prior, archive, args.rollback_db, args.python) if rollback else None
    result = {
        "outcome": "PREFLIGHT_ONLY_NOT_DEPLOYED",
        "candidate_commit": args.commit,
        "candidate_git_archive_sha256": hashlib.sha256(archive).hexdigest(),
        "expected_current_commit": args.expect_current,
        "rollback_git_archive_sha256": hashlib.sha256(prior).hexdigest(),
        "standalone_rollback_db_sha256": rollback,
        "restore_rehearsal": restore,
        "local_test_environment_sha256": dependencies,
        "vm2": check_remote(args) if args.host else None,
    }
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
