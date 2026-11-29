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
