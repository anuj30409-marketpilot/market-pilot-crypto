# Superseded unsafe in-place VM2 release entrypoint.
# All arguments go to the no-write preflight; this script no longer deploys.
if ($args.Count -eq 0) {
    Write-Error "VM2 deployment held: use an exact-commit preflight and the staged release runbook."
    exit 2
}
& python "$PSScriptRoot/verify_crypto_release.py" @args
exit $LASTEXITCODE
