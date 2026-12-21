# ENCREAZE Mainnet Migration & Deployment Preflight Checklist

**Status:** LOCAL PAPER + TESTNET ONLY (`403 MAINNET_BLOCKED` enforced; `STELLAR_MAINNET_ARMED` unset)  
**Prepared:** December 20, 2026 (post-remediation `zeropointLuck` & `zeropointIntelligence` security re-audit)

---

## 0. Verified Baseline Before Deployment
- **Security re-audit (`t254u`):** `0 Critical / 0 High / 0 Medium / 0 Low` findings remaining in ENCREAZE.
  - `H-1`, `M-1..M-4`, and `L-1..L-6` + `I-1` remediated and covered by automated regression tests.
  - Strict CSP (`style-src 'self'; script-src 'self'`), `ENCREAZE_COOKIE_SECURE` / `X-Forwarded-Proto: https` support, bounded session store (`MAX_SESSIONS=10000`), read-only `GET /api/db/*`, OpenSSL native handle cleanup, and `0700` directory permissions verified.
- **ZeroPoint Suite:**
  - `zeropointLuck`: score-only (`mode: "score"`, `blocks: false`).
  - `zeropointEncryption`: real AES-256-GCM at rest (`accounts/.zpe.key`, mode `0600`).
  - `zeropointShield`: default principal protection + `422 SELF_BACKING_FORBIDDEN`.
  - `zeropointIntelligence`: real-data-only analytics/readiness (`fabricated_data_allowed: false`).
- **Patent & Legal Status:** Owner confirmed principal protection is patented and legal review is handled on the owner's side.

---

## 1. Provision Managed PostgreSQL & Redis
1. Provision managed PostgreSQL 16+ (with TLS `sslmode=require`, automated point-in-time backups, and read replica if needed) and managed Redis (e.g., via `deploy/render.yaml` or your preferred cloud).
2. Apply the partitioned PostgreSQL schema:
   ```bash
   psql "$ENCREAZE_DATABASE_URL" -f migrations/postgres/001_init.sql
   ```
3. Dry-run and apply the idempotent SQLite -> PostgreSQL migration CLI:
   ```bash
   python3 -m encreaze_app.migrate_db --dry-run
   python3 -m encreaze_app.migrate_db --apply
   ```
4. Verify `GET /api/db/status` reports `backend: "postgres"` and expected row counts.

---

## 2. Deploy Backend Container Behind HTTPS
1. Build and deploy `deploy/Dockerfile` (or import `deploy/render.yaml` into Render).
2. Set production secrets in the host's secret manager (referencing `deploy/.env.production.example` — never commit secrets to git):
   - `ENCREAZE_DATABASE_URL`
   - `ENCREAZE_REDIS_URL`
   - `ENCREAZE_COOKIE_SECURE=1`
   - `ENCREAZE_ALLOWED_HOSTS=api.yourdomain.com`
   - `ENCREAZE_MODE=PAPER` (keep `PAPER` for initial smoke verification)
3. Verify `https://api.yourdomain.com/api/health` returns `200`, `Strict-Transport-Security`, and strict `Content-Security-Policy`.

---

## 3. Deploy Frontend to Netlify & Bind Custom Domain
1. Update the `/api/*` proxy target in `netlify.toml` from `https://api.encreaze.example` to your real backend HTTPS origin.
2. Connect the repository to Netlify (publish directory: `web`, no build command needed).
3. Configure custom domain DNS (CNAME / ALIAS) and enable Netlify's managed Let's Encrypt TLS certificate.
4. Verify:
   - `/explore` returns `404`.
   - `/dashboard` and `/testnet` redirect cleanly to `/login?next=...`.
   - `/api/company/overview` returns `401` logged out and `403 OWNER_ONLY` for non-owners.
   - Login sets `HttpOnly; SameSite=Strict; Secure` session cookies.

---

## 4. Mainnet Custody, Signing & External Audit Gate
- **User accounts:** Keep strictly noncustodial (keys stay in the user's browser; `SECRET_REFUSED` blocks any private key or seed phrase sent to the API).
- **Platform / treasury signers:** Never store mainnet private keys in local JSON files. Use HSM/KMS or a hardware multisig before funding any mainnet treasury.
- **Independent security audit:** While internal remediation is complete (`0 Critical / 0 High / 0 Medium / 0 Low`), an independent third-party penetration test / audit is still recommended before opening public mainnet funds.
- **Payments:** Visa rails are not connected. If card on-ramps are needed later, integrate a licensed processor (e.g., Stripe) via its official sandbox/live API keys in your secret manager.

---

## 5. Explicit Final Owner Arming (Go-Live)
Only after Steps 1–4 pass on live HTTPS hosting and the owner gives explicit written authorization:
1. Run a final release manifest check (`./encreaze manifest-check`).
2. Verify all 5 ecosystem test suites pass.
3. Explicitly arm the target mainnet environment variables in the production secret manager and monitor live telemetry.
