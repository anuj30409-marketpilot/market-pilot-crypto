#!/usr/bin/env bash
# Superseded unsafe in-place VM2 release entrypoint.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ $# -eq 0 ]]; then
    printf '%s\n' 'VM2 deployment held: use an exact-commit preflight and the staged release runbook.' >&2
    exit 2
fi
exec python3 "$here/verify_crypto_release.py" "$@"
