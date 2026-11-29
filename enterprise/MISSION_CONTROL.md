# Garcar Mission Control v1 — Durable advisory workflow control plane

**Scope:** A working, single-node, SQLite-backed orchestration API for approved **internal advisory** actions only. A control plane is *not* an external task executor and is *not* proof of revenue, Stripe reconciliation, SOC 2 certification or customer delivery.

## Core architecture

`Enterprise API (operator/worker bearer roles) -> durable mission + step state machines -> atomic leases -> SHA-256 chained event history.`

All steps require an explicit operator decision. Registered capabilities:

- `ANALYZE_EVIDENCE`
- `PREPARE_UNSENT_DRAFT`
- `REVIEW_SCOPE`
- `CHECK_POLICY`

Unsupported capabilities—including `SEND_EMAIL`, `CHARGE_CUSTOMER`, `DEPLOY_PRODUCTION`, `TRADE`, and arbitrary shell execution—fail closed. **No provider tools are registered, invoked or authorized by this module.** A step's `SUCCEEDED` status reports that a worker submitted a result hash; it does not independently verify the underlying business outcome.

## Persistence and authorization

- Explicit, non-overwriting initialization. `GARCAR_MISSION_DB_PATH` must be an absolute path to a privately stored SQLite DB outside Git. The implementation sets file permission `0600` and denies later usage if it is world/group readable. Keep the database on a persistent single-node volume, never ephemeral production containers.
- `GARCAR_MISSION_TENANTS` is a comma-separated operator allowlist of tenant identifiers (e.g., `garcar`). Each database query is tenant-scoped. **The global operator/worker tokens are not independent per-tenant authorization:** do not expose this API directly to separate customers without a tenant-specific identity provider and authorization layer.
- `GARCAR_MISSION_OPERATOR_TOKEN` and `GARCAR_MISSION_WORKER_TOKEN`: two **distinct** random secret strings of at least 32 characters, provisioned in the environment/secret manager. Operator can create, inspect and approve. Worker can lease and complete, but cannot approve or create. No API endpoint mints credentials.
- `X-Garcar-Tenant` must match URL tenant. `Authorization: Bearer <role-token>` is mandatory. Use HTTPS termination, network ingress restrictions, secret rotation and a properly managed persistent volume before exposing any service.
- Audit: each mutation appends a per-mission SHA-256 hash-linked event in the same atomic transaction as state changes. `GET .../timeline` verifies the chain. This is **not an immutable or externally anchored ledger**; a database administrator could still rewrite history. Back up and externally anchor signed digests before claiming independent tamper resistance.
- Commands use idempotency keys, detect changed-payload conflicts, and place leases under SQLite `BEGIN IMMEDIATE` transactional locking. Expired leases can be retried, maximum three attempts; late workers cannot complete with an expired lease token. A retry may re-run internal work—only registered idempotent advisory tasks are permitted.

## Bootstrap (operator-only, one-time)

```bash
python -m enterprise.mission_cli bootstrap --db /private/garcar/mission-control.sqlite3
```

Startup fails closed when DB, table schema, tenants, operator secret or worker secret is absent. The module is mounted in the existing `enterprise.api` FastAPI app at `/v1/mission-control`.

After the external operator provisions secrets and persistent storage, `GET /v1/mission-control/readyz` returns a bounded readiness status. This is not a user-facing public health endpoint and does not disclose credentials or data.

## End-to-end workflow

1. `POST /v1/mission-control/tenants/garcar/missions` with `idempotency_key`, a bounded `objective`, and a **real** `evidence_sha256`; operator bearer.
2. `POST /v1/mission-control/tenants/garcar/missions/{id}/steps` with unique `action_key`, allowlisted `capability`, and `input_sha256`.
3. Operator `POST /v1/mission-control/tenants/garcar/steps/{id}/decision` with `approve` and reason.
4. Worker `POST /v1/mission-control/tenants/garcar/steps/{id}/lease` with `worker_id` and seconds in 10–300. The returned lease token is sensitive and must never be logged.
5. Worker `POST /v1/mission-control/tenants/garcar/steps/{id}/complete` with its lease token, a SHA-256 digest of its actual result, and `success`.
6. Operator uses `GET .../missions/{id}` and `/timeline` to inspect status and verify the event chain.

These endpoints execute **no user email, billing, deployment, CRM write or trade**. To add an external adapter later, independently validate the provider integration and pass the existing `backend/approval_gate/gate.py` GAR-530 gate at the actual send/charge boundary. An internal Mission Control approval **must never** substitute for recipient-bound GAR-530 authorization.

## Security and release checklist

- Verify Python unit/integration tests and existing enterprise fulfillment tests on pinned SHA.
- Verify operator/worker separation, wrong-tenant denial, idempotency replay/conflict, cross-tenant access, lease expiration/old-token rejection, three-attempt review, and audit-chain tamper detection.
- Add managed PostgreSQL + advisory/row locking, tenant-specific identity/RBAC, backup/restore and disaster recovery, centralized observability, request quotas/rate limits, and externally anchored audit signatures **before** claiming a distributed, customer-facing enterprise platform.
- Do not deploy publicly until persistent storage, HTTPS ingress, secrets, access boundaries, incident response and rollback are configured and tested.
- Do not claim SOC 2 certification or live customer revenue from passing local tests.

## Execute an actual bounded internal advisory task (no network)

The included `enterprise.mission_worker` executes one previously approved step from a locally supplied, digest-verified JSON source. It supports four internal capabilities. It writes a new private (0600) JSON result outside Git, records the exact result hash in the transactional audit ledger, and never sends or charges anything. It does not implicitly register as a service or run unattended.

1. Put an authorized input JSON file in a private directory; calculate its real SHA-256 (e.g., `sha256sum /private/input.json`). Use that exact digest when proposing the corresponding step through the API.
2. Create the mission, propose the step and approve it with the operator token through the API; this only authorizes an **internal advisory task**, not GAR-530 email/charge approval.
3. On the same protected single-node host, run:

```
python -m enterprise.mission_worker --db /private/garcar/mission-control.sqlite3 \
  --tenant garcar --step stp_REAL_ID --worker-id local-worker-01 \
  --input /private/input.json --output /private/output.json
```

4. Inspect the private result and hash-linked timeline; only the authorized operator can act on the advice after separate provider-specific controls are satisfied.

`ANALYZE_EVIDENCE` inventories the input's type and count **without asserting buyer verification**. `CHECK_POLICY` invokes the existing Garcar commercial offer/suppression gate. `PREPARE_UNSENT_DRAFT` invokes the existing private revenue mission preparation logic, which may include personal data in the private output and still requires GAR-530 for any send. `REVIEW_SCOPE` reports missing agreement fields and explicitly sets payment/signature verification to **unverified**. Missing source file, mismatched digest, unapproved step, non-private output location or unregistered capability fail closed.

This implementation is single-node only. It must not be scaled to multiple container replicas or offered directly to external tenants without porting the ledger and atomic lease protocol to a managed transactional database and adding tenant-scoped identity controls.


## Mission Control X55 hardening release — 2026-11-29

This is a **revision of the same single-node advisory control plane**, not a
claim of 55x performance or an unrestricted autonomous production system.
Changes are designed to be backward compatible with existing SQLite rows:

- **Tenant-scoped role secrets:** For multiple allowed tenants,
  `GARCAR_MISSION_TENANT_TOKENS_JSON` must be a secret-managed JSON object
  mapping each tenant to `operator` and `worker` strings, each independently
  random and >=32 characters. Every configured tenant must have its own distinct
  operator and worker token. Shared global tokens now fail closed in multi-tenant
  mode. Single-tenant legacy `GARCAR_MISSION_OPERATOR_TOKEN` and
  `GARCAR_MISSION_WORKER_TOKEN` remain supported. Never publish JSON containing
  actual tokens, including in workflow logs or GitHub issues. This is still
  token-based isolation, **not an OIDC/SSO customer identity provider**.
- **Atomic worker queue:** Approved READY actions can be claimed with
  `POST /v1/mission-control/tenants/{tenant}/steps/claim-next` by a worker
  role, with a bounded 10–300 second token lease. The transaction prevents two
  concurrent claims of the same action. No missing input is fabricated.
- **Emergency suspension:** `GARCAR_MISSION_KILL_FILE` may contain the absolute
  pathname of a restricted operator-owned marker file. When that file exists,
  both explicit lease and claim-next fail closed. The marker is managed by the
  local operator outside this API. It blocks new leases but **does not remotely
  stop a worker that already holds a lease**; cancelling its step invalidates
  the stored lease token and prevents late completion.
- **Revocation:** Operator `POST .../tenants/{tenant}/steps/{id}/cancel`
  accepts an 8–240 character reason; a cancellation hashes the reason into the
  per-mission timeline, nulls the lease token and sets the compatible terminal
  status `REJECTED`. It never changes a completed action and cannot cancel
  real side effects of some outside service.
- **Operational observability:** Operator `GET .../tenants/{tenant}/steps`
  supports `status`, `limit` (1–100) and `offset` (0–10000); operator
  `GET .../tenants/{tenant}/metrics` reports status totals without PII, private
  customer records, gross sales, credentials or lease tokens. Worker role
  cannot read these operator endpoints.
- **Bounded local supervisor:** run one sweep of up to 20 pre-approved internal
  advisory jobs, **not** a resident daemon. The operator first stores the
  exact authorized input bytes as `/private/input/<sha256>.json`, where the
  file name is the SHA-256 used in the previously approved step. Then run:

  ```sh
  python -m enterprise.mission_supervisor \
    --db /private/garcar/mission.sqlite3 \
    --tenant garcar --worker-id worker-operator-approved \
    --input-dir /private/input --output-dir /private/output --limit 20
  ```

  No webhook, messaging, trading, billing or paid provider connection is
  created. The supervisor skips missing data and unapproved tasks. Output
  contains potentially sensitive evidence and must remain owner-restricted.
  It is not automatically scheduled or provisioned by this release.
- **Transactional verified backup:** `python -m enterprise.mission_ops_cli
  --db /private/garcar/mission.sqlite3 backup --output
  /private/backups/mission-20261129.sqlite3`. This uses SQLite's online backup
  API, verifies SQL integrity and all mission audit chains, and refuses to
  overwrite an existing destination. It reports `production_restore_validated`
  as **false** until a separate real restoration exercise is performed. Keep
  backup directories mode 0700, encrypted at rest, and independently retained.
- **Signed mission checkpoint:** An operator may set the separately managed
  `GARCAR_MISSION_AUDIT_SIGNING_KEY` (>=32 bytes) and run:

  ```sh
  python -m enterprise.mission_ops_cli --db /private/garcar/mission.sqlite3 \
    checkpoint --tenant garcar --mission mis_REAL_ID \
    --output /private/checkpoints/mission-0001.json
  python -m enterprise.mission_ops_cli --db /private/garcar/mission.sqlite3 \
    verify --checkpoint /private/checkpoints/mission-0001.json
  ```

  The HMAC verifies the stored mission event hash at the signed sequence. This
  checkpoint is **not independently published or protected against rollback**;
  store a verified copy on a separate append-only or WORM service before
  asserting independent tamper resistance. Never store its key in the repo.

### Release constraints that remain

This remains a single-node, private-network, internal advisory system. No
managed PostgreSQL, SSO/OIDC, customer-facing tenant IAM, cross-region active
replicas, real-money execution, bank access, enterprise SOC 2 attestation,
verified restore drills, or externally anchored audit service has been
activated. Local smoke tests and GitHub CI are evidence of code behavior,
not a substitute for production verification. Existing GAR-530 approvals still
apply at every eventual send or charge boundary; Mission Control decisions
**never authorize an external side effect**. Do not deploy or merge until all
required checks pass on the exact commit.


## Enterprise v2 reliability/security upgrade (2026-11-29)

The existing X55 single-node mission engine now gains an **atomic tenant execution
state** stored in the same private SQLite database as approved work. These are
additional defense-in-depth controls, NOT a certificate of production readiness:

- **Tenant-bound operator stop/resume**: only a tenant's operator bearer can
  suspend or resume that tenant through
  `POST /v1/mission-control/tenants/{tenant}/runtime/suspend` or `/resume`, with
  JSON `{"reason":"at least eight characters"}`. A stop revokes every active
  lease inside the same SQLite transaction and appends mission and tenant audit
  records. Other tenants remain unaffected.
- **Atomic lease gate**: both explicit leases and atomic `claim-next` check the
  tenant's database suspension state under the active write transaction. A
  previously-issued worker token cannot complete a revoked job. A kill-file
  remains an independent, extra local gate but is not the sole guard.
- **Tenant audit chain**: stop/resume reasons are SHA-256 digested (raw reason
  is not persisted). Tenant security events are SHA-256 linked, and an
  independent runtime tip/sequence rejects naive deletion of those events.
  This remains **administrator-mutable**, not WORM or external attestation.
- **Workload admission**: each tenant is limited to 500 waiting/ready/running
  steps; admission uses the same serialized transaction as step creation.
  Retired/terminal work is not counted toward the pending cap. This is **not**
  an HTTP brute-force or global resource quota.
- **Privileged recovery rehearsal**: a private, SHA-256 checked backup can be
  restored into a **new private file**, then verified for database integrity,
  per-mission timeline integrity and tenant-control chain integrity. It never
  overwrites a live DB and does not prove offsite DR or your RTO/RPO.
- **Explicit legacy migration**: migration from previous X55 DBs is manual,
  not triggered by HTTP or by starting a worker. Existing tenants are inserted
  as **SUSPENDED**, and any pre-migration RUNNING lease is atomically
  revoked. A worker holding an old lease token cannot complete after the
  migration. The operator must review the migration and explicitly
  resume each tenant; no implicit reactivation after restart.

### Upgrade safely from an existing X55 SQLite database

1. Pause local advisory workers and establish exclusive operational custody of
   the private persistent volume. Record a snapshot/verified backup outside Git.
2. Run a private backup on an existing DB (the new backup tool supports the
   old schema for this purpose):

```bash
python -m enterprise.mission_ops_cli --db /private/garcar/mission.sqlite backup \
  --output /private/backups/pre-v2.sqlite
```

3. Record the returned `sha256` away from the mutable machine. Rehearse the
   restore with exactly that digest:

```bash
python -m enterprise.mission_ops_cli --db /private/garcar/mission.sqlite \
  rehearse-restore --input /private/backups/pre-v2.sqlite \
  --output /private/backups/rehearsal-v2.sqlite --sha256 <REAL_BACKUP_SHA256>
```

4. Only after the backup/rehearsal succeeds, explicitly upgrade:

```bash
python -m enterprise.mission_ops_cli --db /private/garcar/mission.sqlite \
  upgrade-runtime --acknowledge-verified-backup
```

5. Confirm each tenant's runtime state is `execution_suspended:true` and
   verify `/runtime/audit`. Resume **only the verified, authorized tenant**
   using that tenant's operator token after its risk and source evidence review.
   The `/readyz` endpoint tests DB/schema/secret readiness, not whether tenant
   execution is enabled, and it is NOT an SLA certificate.

### API lifecycle examples (no external action)

`GET /v1/mission-control/tenants/{tenant}/runtime` and
`GET /v1/mission-control/tenants/{tenant}/runtime/audit` are operator-only.
Worker bearer tokens cannot read the tenant control plane or stop/resume it.
All action types remain restricted to internal advisory capabilities; the
existing GAR-530 permission gate remains mandatory for any future provider-side
send, charge, contract, payout or deployment adapter.

### Important remaining production requirements

**Still single-node and local-only.** Multi-region or horizontal execution
requires a transactionally-equivalent PostgreSQL store, tenant-scoped external
identity/authorization, managed secret rotation, separate supervisory roles,
network and request rate controls, SIEM audit delivery, signed offsite immutable
checkpoints, encrypted and exercised offsite backups, synthetic-free SLO
observability, alerting, tenant provisioning/deprovisioning controls, and
operational runbooks. Design/implementation tests are not evidence of SOC 2
certification, payment capture, customer fulfillment or uptime guarantees.


## Enterprise identity v3: opt-in, offline-JWKS operator access tokens

**Release scope:** This is an optional standards-based JWT **access-token verification** layer, not a hosted login portal, new IdP, automatic user provisioning or an independently tested SSO deployment. The existing internal worker bearer credentials remain tenant-specific and machine-managed. No endpoint permits external side effects. Default `GARCAR_MISSION_AUTH_MODE=static` preserves existing single-tenant or tenant-bound operator token configurations.

To switch operator authentication to `oidc` **after provisioning a real compatible identity provider and secret manager**, explicitly set all of the following in private deployment configuration (never Git):

- `GARCAR_MISSION_AUTH_MODE=oidc`
- `GARCAR_MISSION_TENANTS=garcar,client-a` (or your actual permitted tenants)
- `GARCAR_MISSION_DB_PATH=/private/garcar/mission-control.sqlite3`
- `GARCAR_MISSION_OIDC_ISSUER` — an exact HTTPS issuer identifier, never inferred from the token
- `GARCAR_MISSION_OIDC_AUDIENCE` — an exact dedicated Mission Control API audience
- `GARCAR_MISSION_OIDC_JWKS_JSON` — explicitly trusted public RSA JWK set supplied by the operator, with nonduplicated `kid` values, `kty=RSA`, `alg=RS256`, `use=sig`; at least 2048-bit key strength
- `GARCAR_MISSION_OIDC_OPERATORS_JSON` — mapping from each tenant ID to an explicitly authorized list of exact IdP subject IDs, for example `{"garcar":["idp-subject-A"],"client-a":["idp-subject-B"]}`
- `GARCAR_MISSION_TENANT_TOKENS_JSON` — mapping from every tenant to a different 32+-character **worker** token, for example `{"garcar":{"worker":"<private secret>"},"client-a":{"worker":"<different private secret>"}}`; operator static tokens are not accepted in this mode

For exactly one tenant, an independently configured `GARCAR_MISSION_WORKER_TOKEN` can stand in for the worker JSON mapping. Both the identity grant and worker token must be present for the API to become ready. `GET /v1/mission-control/readyz` fails with HTTP 503 if the issuer, key set, audience, subject grants or worker credentials are missing or malformed. It does not attempt IdP discovery or reach out to a JWKS URL.

### Required signed access-token profile

Tokens must be **JWT access tokens**, not ID tokens. The JWT header must include `typ=at+jwt`, `alg=RS256` and a `kid` matching an explicitly configured key. The signed claims must contain matching `iss`, exact single-value `aud`, `sub`, `iat`, `nbf`, `exp`, the exact `garcar_tenant` and OAuth-style space-separated `scope`. An operator must be on the tenant's independent subject allowlist and have `mission-control:operator` in scope; **tenant suspend/resume** additionally requires `mission-control:tenant-admin`. Token lifetime is limited to 900 seconds from `iat` to `exp`; signature, key strength, issuer, audience, expiration, not-before and scope are checked. Invalid or unsigned tokens are always rejected and never fall back to a static operator secret.

This profile is intentionally strict; some identity providers require explicit configuration to emit access tokens with these custom tenant/scope claims and the RFC 9068 `at+jwt` header. Do not substitute an ID token or loosen validation to satisfy an incompatible provider. Configure a suitable access-token authorization server or retain static private internal mode until integration is demonstrated.

### Identity operations and release proof

1. Configure the IdP to issue RS256 access tokens for the dedicated audience with a short lifetime, tenant identity and permitted scopes; verify how it publishes or rotates signing keys.
2. Load only operator-approved public JWKs from that issuer, into private deployment configuration. Do not fetch a signing URL from untrusted `kid`, `jku` or claims. Rotate by temporarily keeping both verified old/new JWKs and update issuer subject grants; remove revoked keys promptly.
3. Grant subjects separately for each tenant; revoking a subject in the allowlist invalidates its authority on the next request (without waiting for token expiration). **A signed token alone is insufficient for permission.**
4. Run isolated API tests for the actual issuer, signature rotation, expected scopes and tenant isolation against an approved test IdP. The repository's RSA tests use **locally generated fixture keys** and are not evidence of actual provider integration.
5. Use a managed HTTPS reverse proxy, IP/rate controls, private worker networking and secret manager. Current API is single-node SQLite; identity validation does not make it suitable for distributed replicas or customer-facing use.
6. Maintain an emergency path for operating a suspended tenant that does not accept broad, long-lived operator credentials in OIDC mode. Distinct audit attribution and automated external identity/event retention remain separate work.

**No login UI, live IdP setup, money movement, outbound communication, PostgreSQL migration or production deployment occurs in this release.** The existing GAR-530 send/charge approval is independent and still mandatory.
