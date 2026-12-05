# Market Pilot Crypto — Deployment Guide & Operational Runbook

> [!IMPORTANT]
> **Operational Rule `INV-OPS-001` (Strict User-Executed Deployment)**
> From this point forward, the AI agent **SHALL NEVER** execute deployment commands (`git pull`, `systemctl restart`, `npm run build`, etc.) on Oracle Cloud VM 1 or VM 2.
>
> **The Agent's Role**:
> 1. Develop, refactor, and harden the codebase locally.
> 2. Run local unit, statistical, and integration test suites.
> 3. Commit clean, atomic changes and push to GitHub.
> 4. Notify the user with exact release notes.
>
> **The User's Role**:
> The user reviews the release notes and executes the deployment using the automated 1-click scripts below.

---

## 1. VM2 Crypto release preflight (read-only)

The old VM2 scripts no longer overwrite the live checkout or install packages in its
existing virtual environment. Their only supported operation is the no-write
preflight below. VM1's frontend and the separate VM2 Commodity application are
outside this procedure.

Run the local exact-commit gate before staging production artifacts:

```bash
python3 deploy/verify_crypto_release.py \
  --commit <candidate-full-sha> --expect-current <running-full-sha> \
  --python <isolated-test-environment-python>
```

To additionally inspect VM2, add `--host ubuntu@<verified-host>`,
`--known-hosts <pinned-file>`, `--identity <ssh-key-path>`,
`--rollback-db <local-online-backup>`, and
`--rollback-db-sha256 <verified-backup-digest>`. Obtain the rollback snapshot
using SQLite's online backup mechanism, not by copying a live database file.
The preflight checks the standalone artifact with SQLite quick_check and verifies
the Crypto schema. With a rollback DB argument it also starts both exact revisions
on isolated restores, then compares the paper economic ledger before and after
candidate startup and backward startup against the migrated copy. This checks
schema and position hydration but is not a runtime service or trading rehearsal.
It doesn't read credentials, run remote tests, restart the
service or modify Git, configuration or operational data on VM2.

If the running backend cannot attest `/release/status` or the revision, role,
Paper-only mode, flat ledger, or settled recovery don't match, the remote
preflight stops. Unknown is not flat. A legacy backend returning 404 is not a
reason to bypass the hold. The documented ledger check alone cannot prove
exchange exposure. Preserve the separate operator/auth protection and private
VM2 network boundaries before enabling writes.

### Staged release and rollback contract

1. Keep the candidate archive digest, prior archive digest, exact full Git pins,
   environment fingerprint, rollback DB digest, and preflight result. Stage in
   a separate, release-specific directory. Never install dependencies into the
   running copy or use checkout/pull in the live tree.
2. Rehearse the new code against a separate restored backup and the exact target
   dependencies. Keep verified prior bytes, a tested restore path, and identical
   resolved dependency versions available. Test migrations and refuse a rollback
   that would lose ledger writes. No reset, test fixture, or historical ledger
   rewrite is part of the release.
3. After the approved interval starts, acquire the Crypto-only release lock.
   Check the expected process, known permissions, flat positions, no unresolved
   recovery and Paper-only configuration. Quiesce only Crypto Pilot, verify flat
   state again and take the final consistent snapshot before switching code. Do
   not touch the Commodity process, datastore, relay, or gateway configuration.
   Switching code must not use a writable scratch copy of the actual ledger, and
   the next process must attest the staged exact Git SHA.
4. Verify the unit restarted from the intended release, detailed feed/worker
   readiness, reconciliation, and protected operator paths. A response from a
   currency endpoint is not readiness. Keep release and rollback receipts. If
   verification fails, stop Crypto Pilot before reverting the executable. Keep
   the new ledger intact until it is confirmed that the old code can read it
   without discarding data; isolate for an operator-reviewed restore if not.
   Never run both versions as writers.

The preflight produces `PREFLIGHT_ONLY_NOT_DEPLOYED`. It is not an apply tool,
a production receipt, a test of public reachability, or authorization to
bootstrap the operator configuration automatically.

### B. Deploy Frontend Dashboard (Oracle VM 1)
When changes are made to the React frontend UI (`market-pilot` repository):
```powershell
powershell -ExecutionPolicy Bypass -File deploy\deploy_vm1.ps1
```
**What this script does automatically**:
1. Connects to Oracle VM 1 (`marketpilotanuj.duckdns.org`).
2. Pulls latest frontend branch.
3. Runs `npm run build` inside `frontend/`.
4. Copies build output to web root (`/var/www/market-pilot/`).
5. Tests and reloads NGINX (`sudo nginx -t && sudo systemctl reload nginx`).
6. Verifies HTTP 200 on `https://marketpilotanuj.duckdns.org/v3/crypto`.

---

## 2. Manual SSH Deployment (Direct Terminal Execution)

If you prefer logging into the Oracle VMs directly:

### On Oracle VM 2 (Crypto Daemon):
```bash
ssh -i ~/.ssh/market-pilot-oracle ubuntu@129.154.244.236
```
Do not run an in-place deployment. Use the staged release contract above. The
VM2 shell helper without arguments exits without affecting the running service.

To inspect live daemon logs at any time:
```bash
sudo journalctl -u crypto-pilot.service -f
```

---

### On Oracle VM 1 (Gateway / NGINX / Frontend):
```bash
ssh -i ~/.ssh/market-pilot-oracle ubuntu@marketpilotanuj.duckdns.org
```
Then run:
```bash
cd /home/ubuntu/market-pilot
bash /home/ubuntu/market-pilot-crypto/deploy/deploy_vm1_frontend.sh
# Or manually:
cd /home/ubuntu/market-pilot && git pull
cd frontend && npm run build
sudo cp -r dist/* /var/www/market-pilot/
sudo systemctl reload nginx
```

---

## 3. Useful Health & Verification Endpoints

You can check service status from any terminal:

```bash
# Check Currency Rates (Market USDT vs Delta Settlement INR)
curl -s https://marketpilotanuj.duckdns.org/v3/crypto  # Web Dashboard

# Check from VM 1 or VM 2 terminal:
curl -s http://127.0.0.1:8800/currency
curl -s http://127.0.0.1:8800/regime
curl -s http://127.0.0.1:8800/candidates?limit=5
curl -s http://127.0.0.1:8800/paper/summary
curl -s http://127.0.0.1:8800/strategies/audit
```

### Operator and evidence acceptance checklist

- Treat `/release/status` as process evidence, not authorization. Verify the exact release Git pin, reviewed executable bytes, the paper-only startup policy, and service identity separately. If the old process cannot truthfully attest its mode or revision, stop and obtain a validated bootstrap procedure. Do not restart it to obtain a green status before preserving the verified rollback state.
- Keep the operator credential server-side. The gateway must authenticate the human operator, enforce paper-control permission and same-origin/CSRF checks on writes, strip any browser-supplied operator assertion, and inject the configured credential only on the authorized upstream leg. Do not put it in browser storage, links, responses, or logs. Verify approved paper controls work and that anonymous, read-only, wrong-credential, and cross-origin requests fail closed with an isolated test request before release. Keep dashboard, gateway and release approvals distinct.
- Market evaluation, a recorded signal, a risk rejection, an order intent and a matched paper fill are distinct evidence. The evaluation cycle endpoint counts observed starts and outcomes; it does not estimate downtime. Quant hourly observations exclude wait-only and legacy records. Until complete, permission- and receipt-backed data is available, do not extrapolate missed-trade P&L.
- Independently seal the SHA-256 of the `ml.forward_holdout` plan before the holdout opens. Feed that evaluator only a standalone backup and retain the exact model, declared training cutoff, embargo, fixed threshold, desk and observation window. Treat the result as an observed paper-only comparison, not a model promotion or proof that missed trades would have filled.
- A passing synthetic reverse-start rehearsal does not replace the rehearsal on the approved VM2 rollback snapshot. Check archived entry and exit intents/receipts, funding receipts, equity peaks and positions. A required receipt missing after forward or reverse startup is a hold, not something to reconstruct from summary P&L.
