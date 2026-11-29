# Garcar Mission Control — PostgreSQL staging adapter (P0 implementation slice)

**Not deployed, not production-certified, not active by default.** This is an opt-in PostgreSQL storage implementation for **internal advisory workflow state**, not a payments, outbound-sales, trading or deployment executor. Existing SQLite Mission Control and GAR-530 remain unchanged.

## Capabilities in this change

- Explicit one-time PostgreSQL schema bootstrap; versioned schema table. No automatic migration or production cutover.
- Composite `(tenant, id)` primary/foreign keys, tenant-scoped idempotency, approval decisions, bounded pending queue, three-attempt retry ceiling, atomic worker lease and completion, durable tenant suspension and lease revocation, cancellation, hash-chained mission and tenant events, scoped queue/metrics/read endpoints.
- Every mutating operation takes the same `tenant_runtime FOR UPDATE` lock. Both lease acquisition and emergency suspension serialize at that row. `claim_next` additionally uses `FOR UPDATE SKIP LOCKED` on the READY step.
- Bounded connection pool (default min 1/max 4; hard max 8), five-second queue and connection timeouts, seven-second statement timeout and four-second lock timeout. For non-test deployments, TLS verification requires `sslmode=verify-full` and an explicit trust root.
- New tenants are provisioned **suspended**, require an independent operator resume, and are not implicitly enabled by duplicate provisioning. A local kill file remains defense-in-depth, but the shared tenant stop is authoritative across replicas.
- Existing worker and operator API are **not routed** to PostgreSQL by this PR. Run PostgreSQL tests and inspect the adapter first; approve and test an API/worker cutover separately after full parity and verified restore.

## Security limits

This code does not create a PostgreSQL cluster, user, credential, encryption key, backup, secret, tenant identity or production workload. It cannot independently prove cloud network security, offsite PITR, SOC 2, real IdP trust or production scale. Hash chains detect many kinds of modification, but are not independently anchored and do not make a database immutable. Application-level tenant filters and composite FKs are in place; **database-native row-level security and least-privilege production roles still require design and testing**.

Do not mix this schema into an existing production database or treat a test run as approval to import buyer records. The adapter's `bootstrap` is destructive on exception only to its own uncommitted transaction and rejects an already installed schema. `provision_tenant` and `set_tenant_suspension` are privileged operator functions; do not expose them to generic workers.

## Zero-cost isolated CI proof

The `.github/workflows/mission-postgres-ci.yml` job starts an ephemeral PostgreSQL 16 service, installs the pinned optional pool driver, asserts an exact test database name, then exercises actual transactions and independently constructed connections/processes. It verifies one-winner claims, tenant suspension vs claims, old-token denial, tenant-scoped reads, idempotency, tamper detection and no external capabilities.

**Locally**, if `GARCAR_PG_TEST_DSN` is absent, PostgreSQL integration tests are skipped; local contract tests do not prove the adapter works with a real PostgreSQL server. CI must show executed integration tests (not skips) before approval.

## Future gate for first staging cutover

1. Add a real operator-selected PostgreSQL cluster and restricted roles with TLS, network allowlists and safe secret rotation. A tenant-specific identity provider is required before separate external customer access.
2. Design and test an explicit, read-only SQLite export with row-count, SHA-256 and full event-chain reconciliation into a clean staging PostgreSQL instance. Preserve every status/lease and start all tenants **suspended**. Never silently reset in-flight work.
3. Build the API/worker adapter behind a new fail-closed `GARCAR_MISSION_BACKEND=postgres` staging switch. Do not change default SQLite behavior. Run full end-to-end parity against real PostgreSQL and a real OIDC staging provider.
4. Demonstrate PITR and backup restoration, RPO/RTO, external audit anchors, load tests and rollback, then separately authorize a deploy.

All `SUCCEEDED` statuses remain internal-worker result claims, not proof of a customer transaction or business outcome. No money or outbound capabilities are registered by this adapter.

## HTTP API and bounded worker integration (new staged release)

The existing `/v1/mission-control` FastAPI router can use the PostgreSQL adapter
**without changing API contracts**. SQLite remains the default, with no implicit
migration, startup provisioning, or automatic tenant activation. PostgreSQL must
be explicitly opted into for an **isolated staging deployment**:

```
GARCAR_MISSION_BACKEND=postgres
GARCAR_MISSION_POSTGRES_ACK=I_UNDERSTAND_STAGING_ONLY_NO_MIGRATION
GARCAR_MISSION_PG_DSN='postgresql://.../STAGING_DB?sslmode=verify-full&sslrootcert=/private/ca.crt'
GARCAR_MISSION_TENANTS='garcar'
GARCAR_MISSION_AUTH_MODE=oidc
# GARCAR_MISSION_OIDC_*: issuer, exact audience, trusted JWKS, operator allowlist
# GARCAR_MISSION_TENANT_TOKENS_JSON: per-tenant worker credentials
```

**All credentials must be injected through a secret manager.** Avoid shell history,
GitHub Actions public artifacts and logs. For local trusted staging with strictly
internal access, the previous static operator mode remains supported but is **not**
an approved public customer setup. `GARCAR_MISSION_POSTGRES_ACK` only authorizes
*configuration of the adapter*, not source database migration, public exposure,
new spend, or real-world external execution.

Provision the **empty** and restricted PostgreSQL database with an operator-owned
account, from a network-isolated shell. Commands never print connection URLs or
secret-bearing exceptions:

```
python -m enterprise.mission_pg_admin bootstrap
python -m enterprise.mission_pg_admin provision --tenant garcar --reason 'Approved isolated staging tenant'
python -m enterprise.mission_pg_admin status --tenant garcar
```

The tenant starts **suspended**. After source validation, access reviews and explicit
operator authorization, the operator may run:

```
python -m enterprise.mission_pg_admin resume --tenant garcar --reason 'Approved bounded staging advisory work'
```

To stop work, use the existing authenticated `runtime/suspend` API or the CLI:

```
python -m enterprise.mission_pg_admin suspend --tenant garcar --reason 'Operator safety stop for review'
```

**Worker on the isolated host** (PG backend selected above):

```
python -m enterprise.mission_worker \
  --tenant garcar --step stp_APPROVED_STEP_ID --worker-id internal-worker-001 \
  --input /private/input.json --output /private/result.json
python -m enterprise.mission_supervisor \
  --tenant garcar --worker-id internal-worker-002 \
  --input-dir /private/inputs --output-dir /private/results --limit 10
```

Omit `--db` for PostgreSQL; SQLite requires it. The worker remains local and
operates only on SHA-256-pinned, previously operator-approved advisory evidence.
The API reuses a **bounded, per-process pool**, rejects DSN changes or inherited
forked pools, and never returns driver errors to callers. Workers close their pools.
Zero network-provider adapters are added by this release.

### Automated integration evidence

The existing PostgreSQL CI workflow now also tests the **full** FastAPI
operator/worker sequence against disposable PostgreSQL 16, with a separate
worker database connection. It checks idempotent mission creation, step approval,
operator/worker role separation, authorization failure, real internal processing,
ledger verification, tenant suspension, old-lease revocation and resumption.
The workflow's insecure-loopback exception is hard-coded to the ephemeral test
database name `garcar_mission_pg_test` at `127.0.0.1`. This exception cannot
be used for managed production databases. All other PostgreSQL connections
require validated TLS with a configured CA root and `sslmode=verify-full`.

### Outstanding production gates

- A real managed PostgreSQL instance with non-admin runtime credentials,
  restricted network access, verified backups/PITR and tested RPO/RTO.
- Controlled **SQLite-to-PostgreSQL** migration, dual verification of source
  and target data, and a documented rollback plan; no import code is invoked
  by switching `GARCAR_MISSION_BACKEND`.
- Real OIDC issuer/JWKS key rotation and offboarding tests, ingress controls,
  per-tenant role boundaries and rate limits.
- Independently retained audit anchors and evidence-backed incident drills.
- Human approval to deploy, cut over and decommission any legacy live backend.

A clean CI run establishes contract correctness in ephemeral staging only. It
is not SOC 2 certification, a production rollout or a revenue event.

## Explicit SQLite backup to empty PostgreSQL import (new)

**Migration is never triggered by setting `GARCAR_MISSION_BACKEND`.** The
stand-alone tool `enterprise.mission_pg_migrate_cli` requires the owner to
provide two independent SHA-256 digests and a full import acknowledgment.
This is a controlled operation for a **new, isolated staging PostgreSQL
schema**. Do not use it to overwrite a running production database.

1. Operator stops each source SQLite tenant using the authenticated
   `runtime/suspend` endpoint or the owner-only operations command.
   Check `tenant_status` for all affected tenants and confirm that no
   RUNNING step remains. Coordinate a maintenance freeze to prevent writers.
2. Create a **new private** consistent SQLite backup with the established
   `enterprise.mission_ops_cli backup` command. Retain its SHA-256 independently
   from the data file and review the integrity evidence.
3. Export the verified, frozen backup to a new private JSON bundle:

```
python -m enterprise.mission_pg_migrate_cli export \
  --backup /private/backup.sqlite3 \
  --backup-sha256 THE_INDEPENDENT_SHA256_FROM_BACKUP \
  --output /private/mission-migration.json
```

The export rejects any source tenant not suspended, RUNNING steps, mismatched
backup SHA, changed source backup, invalid SQLite integrity, or broken
mission/tenant event chains. It writes private (0600) data **outside Git**.
The returned export SHA-256 must be retained independently. The bundle
**contains business information**; never upload it to CI, public tickets or
analytics services.

4. Separately bootstrap an **empty, restricted** isolated PostgreSQL schema
   with `mission_pg_admin bootstrap`. It must have zero tenant, mission,
   step and event rows. Set the explicit staging selection and verified TLS
   connection described above, then import:

```
python -m enterprise.mission_pg_migrate_cli import \
  --bundle /private/mission-migration.json \
  --bundle-sha256 THE_INDEPENDENT_EXPORT_SHA256 \
  --ack I_APPROVE_EMPTY_ISOLATED_POSTGRES_IMPORT
```

Import takes an exclusive table lock and refuses populated databases. Its
writes are one transaction; any validation error rolls back the entire
import. It verifies the imported tenant and mission SHA-256 event chains,
adds migration audit events, clears every previous lease token, and **forces
all tenants suspended**. Previously READY steps become WAITING_APPROVAL,
with an explicit revocation event: the new operator must reapprove them.
No customer action, worker, or data-processing job can resume merely because
the import succeeded.

5. Independently compare `counts`, `source_rows_sha256`, tenant timelines and
   mission timelines against the retained source evidence. Verify application
   connections in a restricted staging environment. After a written operator
   acceptance and identity review, issue fresh scoped step approvals and
   independently resume each tenant. Do **not** change production routing,
   credentials or aliases as part of import.

Rollback is **not** an automated reverse migration. Keep the original SQLite
state frozen, preserve the verified backup, and stop all staging tenants if
there is any discrepancy. A real production cutover needs a tested write
freeze, final delta validation, point-in-time recovery, and a separately
approved rollback/reconciliation procedure. The migration's correctness tests
run against a real, **independent** ephemeral PostgreSQL 16 CI service in a
separate job so the empty-target requirement is genuinely exercised.

### Build an isolated PostgreSQL-capable staging image

The enterprise container preserves its previous default. The optional
PostgreSQL connection-pool dependency is installed **only** with this explicit
build argument:

```
docker build -f Dockerfile.enterprise --build-arg ENABLE_MISSION_POSTGRES=true \
  -t garcar-mission-staging:reviewed .
```

Building the image does **not** provision PostgreSQL, set secrets, route
production traffic, activate tenants, or perform a cutover. Supply the
staging-only backend acknowledgment and verified TLS configuration at runtime,
never as Docker build arguments, image layers, build logs or committed files.
Do not deploy the image publicly without a separate security and availability
assessment. Production Docker builds without the flag still omit the optional
PostgreSQL pool driver, so accidentally enabling the runtime backend alone
fails closed rather than opening an unverified connection.
