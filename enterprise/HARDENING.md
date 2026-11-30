# Garcar Enterprise — API, Runtime, and Supply-Chain Hardening

**Release type:** source hardening; **not** a deployed, audited, or production-certified system.

This layer protects the private receipt intake and the existing Mission Control API without modifying tenant approval rules, GAR-530, workflow execution privileges, or Stripe behavior.

## Changes and security properties

| Layer | Implementation | Proof | Remaining operational control |
|---|---|---|---|
| HTTP framing | ASGI request guard rejects duplicate authentication, tenant, idempotency, Host and Content-Length headers and conflicting `Content-Length`/`Transfer-Encoding` | `test_enterprise_http_guard.py` | Front proxy must independently normalize framing |
| Body memory | Maximum **32 KiB** for fulfillment POST and **64 KiB** for all other POST/PUT/PATCH, enforced even when clients omit Content-Length | Bounded request stream tests | Configure matching proxy limits; enable inbound request timeout |
| Privacy | Validation failures return `invalid_request`, never the Pydantic `input` field; anti-cache and strict security headers on responses | Data-leak regression | No secrets or PII in proxy/access/error logs |
| Abuse friction | Per-process token bucket, currently **600-token burst per immediate peer per route group, refilling over 60 seconds** | Rate-window tests | NOT distributed enforcement; deploy trusted WAF/ingress quotas and DDoS controls |
| Traceability | Server-generated 24-character hex `X-Request-ID` with no caller-controlled replay | Correlation ID regression | Forward safe correlation IDs to private traces without body/tokens |
| Fulfillment | API still authenticates exact bearer and requires exact idempotency match; never equates receipt with succeeded payment | Existing fulfillment tests | Verify Stripe event signature and canonical payment status upstream |
| Runtime | Multi-stage rootless Python image; release layer excludes test dependencies and test sources; explicit restricted advisor package included | CI container build and import check | Scan rebuilt image, pin digest, sign provenance before release |
| Gateway trust | Runtime disables Uvicorn proxy-header parsing, access logs and server banner | Dockerfile / CI checks | Configure HTTPS and HSTS at trusted ingress; set real client-IP policy there |

**Rate limiting is defense-in-depth.** It is in memory and not a security boundary for distributed workers, botnets or host-restart attacks. Do not claim it meets a customer-facing traffic SLA. If the runtime has no tenant-aware ingress, keep it private.

## Threat model and stop conditions

- **Credential disclosure:** never echo `Authorization`, tokens, buyer data, DSNs, raw payloads, or stack traces to clients. Unverified callers receive generic errors. Keep reverse-proxy access logs redacted.
- **Request smuggling:** reject malformed lengths and duplicate security-sensitive headers before body parsing; still require a proxy-level framing policy.
- **Oversized body / slowloris:** application reads at most its configured cap per request. Proxy must enforce timeouts, connection caps, and compressed-body limits; upstream server might receive a large frame before the app sees it.
- **Multi-tenant authorization:** current application OIDC allowlists and database tenant keys remain mandatory. A valid bearer token for one tenant never authorizes another. External customer identity-provider cutover is not established.
- **Autonomous effects:** internal `mission-control` approvals are not GAR-530 approvals for email, charge, trade, or deployment. No external executor is introduced.
- **Database availability:** readiness is not a revenue or fulfillment guarantee; deny writes while isolated managed Postgres, backups, rate limits, signing keys, or authentication are unverified.

## Local verification

```bash
python -m pytest -q tests/test_enterprise_fulfillment.py tests/test_enterprise_http_guard.py tests/test_mission_*.py
python -m compileall -q enterprise tests/test_enterprise_http_guard.py
# On a host with Docker, this runs builder tests and produces a minimal runtime:
docker build -f Dockerfile.enterprise -t garcar-enterprise:security-check .
docker run --rm garcar-enterprise:security-check sh -c \
  'test "$(id -u)" -ne 0 && python -c "import enterprise.api, agents.sales_fleet.revenue_policy"'
```

With PostgreSQL intentionally enabled for isolated staging:

```bash
docker build -f Dockerfile.enterprise --build-arg ENABLE_MISSION_POSTGRES=true \
  -t garcar-enterprise:pg-security-check .
```

**The above commands do not provision Postgres, send messages, move money, or deploy a service.** A build is not proof that a running managed database has been configured correctly.

## Release and incident checklist

1. Confirm all GitHub pinned-commit tests, CodeQL, dependency audit, secret scan, and default container build are green. Preserve build logs without PII.
2. Keep customer CSVs, bearer tokens, signing keys and approval records outside Git and CI artifacts. Mount only the required private state locations to the non-root UID.
3. Verify HTTPS ingress, no forwarded-header trust, proxy/WAF request limits, retry budgets, client-IP derivation, and infrastructure-level DDoS protections.
4. Verify managed PostgreSQL database role has least privileges; no shared admin connection for runtime; configure backup/PITR and tested offsite restore, with recorded RPO/RTO.
5. Verify OIDC with real identity provider, issuer and JWKS key rotation; revoke former operators and test cross-tenant denial.
6. Independently retain signed Mission Control audit checkpoints and test a restoration against the original signed anchor.
7. Stage and test a complete benign API lifecycle before operator-approved canary deployment; retain rollback SHA and emergency suspension controls.
8. Monitor 401/403/413/429/503 rates and restart/error budget by application route group only. Do not include personal identifiers, JWTs, request bodies or query strings in metric labels.
9. On suspicious writes, repeated 429, bad audit chains or DB credential compromise, suspend all affected tenants, rotate credentials, verify checkpoint against offsite copy, inspect Stripe separately and execute documented rollback.

## Explicit non-claims

No SOC 2 audit or certification, no verified customer-facing production availability, no independent offsite anchor upload, no proven payment/webhook fulfillment, no live provider IdP migration, and no production database cutover are asserted by this change.

## Bounded autonomy mode (internal advisory only)

The source includes an **opt-in, finite, audit-checked autonomous worker**. It
executes only already approved Mission Control steps with one of the existing
four internal advisory capabilities. It creates no tasks or approvals and cannot
send email/SMS, charge money, trade, edit CRM, provision cloud services or deploy.

An operator must separately provision a private persistent database (SQLite on
one node or an isolated PostgreSQL staging database), verified tenant identity,
private evidence source files keyed by their SHA-256, and an explicitly resumed
tenant. None are created or authorized by this mode. A public API or unreviewed
Railway environment is not a valid safe launch target.

From a protected host with the appropriate private directories already
provisioned (default SQLite shown):

```bash
GARCAR_MISSION_AUTONOMY_MODE=bounded_advisory \
python -m enterprise.mission_autonomy \
  --db /private/garcar/mission-control.sqlite3 \
  --tenant garcar --worker-id internal-autonomy-001 \
  --input-dir /private/garcar/approved-inputs \
  --output-dir /private/garcar/outputs \
  --max-cycles 12 --interval-seconds 300 --limit 10 \
  --ack APPROVED_INTERNAL_ADVISORY_ONLY
```

The runner is intentionally **not** an infinite daemon: at most 12 sweeps, 20
steps per sweep, with a minimum 60-second interval. All external actions remain
zero. The output contains counts and generic stop reasons, never buyer PII,
lease credentials, authorization records or DSNs. On database failure, audit
integrity mismatch, a tenant emergency stop, an invalid input, or a failed
sweep it stops for operator review. A shared persistent audit-chain and tenant
kill switch remain authoritative. The worker only reads private, digest-matched
source JSON and writes new owner-only output; no unapproved inputs are sourced.

For PostgreSQL, omit `--db` and provide the already-approved isolated staging
configuration described in `enterprise/MISSION_POSTGRES.md`. Switching a service
to this worker mode does not configure database roles, SSO, TLS, backup/restore,
network limits, secrets, domain routes or a production rollback. Do not enable
an unattended Railway cron until the staging service and its persistent storage
have independently passed those deployment gates and the operator has approved
both recurring execution and its resource costs.

Regression tests: `tests/test_mission_autonomy.py`, plus the existing supervisor,
worker, state-machine, and PostgreSQL16/18 CI jobs. The supervisor CLI import
is covered by a dedicated regression test.

## Isolated Railway two-role image (staging-only follow-up)

The release image uses `python -m enterprise.mission_entrypoint` as its single
CMD. `GARCAR_MISSION_SERVICE_ROLE` defaults to `api` for the existing private
fulfillment service. For a separate `mission-advisory-worker` service, set
`GARCAR_MISSION_SERVICE_ROLE=worker`; this selects the finite advisory runner,
**not** a second HTTP listener. Unknown roles and incomplete worker settings
exit with a generic error. No tokens, DSNs or submitted private evidence are
emitted. The worker's Docker healthcheck indicates container liveness only;
functional worker readiness depends on database verification, the tenant's
suspension state, and a successful approved task receipt.

The worker additionally requires the existing explicit PostgreSQL staging
acknowledgment, `GARCAR_MISSION_AUTONOMY_MODE=bounded_advisory`, the exact
`GARCAR_MISSION_WORKER_ACK=APPROVED_INTERNAL_ADVISORY_ONLY`, one configured
`GARCAR_MISSION_TENANTS` value, a valid worker ID, and strict private volume
input/output paths under `/private`. The worker will never create those source
inputs automatically and does not resume a suspended tenant.

`ENABLE_MISSION_POSTGRES=true` is a **Docker build argument**; Railway injects
service variables as Docker ARGs declared in the Dockerfile. Use
`RAILWAY_DOCKERFILE_PATH=Dockerfile.enterprise` on each service. A successful
image build is not proof that `GARCAR_MISSION_PG_DSN` points to an authentic
TLS-verified managed database, or that a real IdP or worker bearer was
provisioned. The names `MISSION_BACKEND_DB_URL`, `IDENTITY_ISSUER` and
`IDENTITY_JWKS_URL` are **not read** by this application's Mission Control.

For cost-minimized staging, run one finite, explicitly approved worker cycle
rather than treating this code as an unlimited service. Do not deploy a billable
new database or service without a user-approved Railway compute usage limit and
verified identity/TLS configuration. The lack of a public domain on a service
must remain deliberate until ingress security is reviewed.
