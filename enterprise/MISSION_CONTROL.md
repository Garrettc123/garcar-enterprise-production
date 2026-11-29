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
