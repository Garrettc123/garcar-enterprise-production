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
