# Autonomous Sales Fleet

Five agent roles. One job: **convert verified buyer interest into paid, fulfilled reviews without fabricated revenue claims.**

| Agent | Job |
|-------|-----|
| Scout | Source only operator-supplied or Apollo leads (no synthetic fallback) |
| Scorer | Rank by title / geo / email presence |
| Outreacher | Personalize Texas-trades copy |
| Closer | Attach live Stripe SKU link; optional Resend send |
| Watcher | Confirm `garcar-payments` edge is healthy (webhook path) |

## Run locally

```bash
# Dry-run (default) — generates outreach packets, does not send
PYTHONPATH=. python -m agents.sales_fleet.fleet --sku 497 --limit 10

# Live send is intentionally approval-gated (GAR-530). Do not activate until
# contact verification, compliance review and recipient-bound approval are in place.
# FLEET_DRY_RUN=false also requires RESEND_API_KEY and FLEET_APPROVAL_ID.
```

## Env

| Var | Purpose |
|-----|---------|
| `FLEET_DRY_RUN` | `true` (default) or `false` |
| `FLEET_MAX_LEADS` | Cap per cycle (default 25) |
| `FLEET_MIN_SCORE` | Outreach threshold (default 55) |
| `GARCAR_DEFAULT_SKU` | `497` / `2500` |
| `RESEND_API_KEY` | Required for live email |
| `EMAIL_FROM` | Sender |
| `APOLLO_API_KEY` | Optional lead source |
| `FLEET_LEAD_JSON` | JSON array of real, authorized leads; no example fallback |
| `FLEET_SUPPRESSED_EMAILS` | Comma-separated additional blocked recipients |
| `FLEET_SUPPRESSED_DOMAINS` | Comma-separated additional blocked domains |
| `FLEET_APPROVAL_ID` | Recipient-bound approval identifier required for each live send |
| `GARCAR_PAYMENTS_URL` | Edge health check |

## Revenue path

```
Fleet outreach → stranger clicks SKU link → Stripe Checkout
  → /stripe-webhook (edge, signature verified, queue)
  → fulfillment job → entitlement + email
```

A reachable edge does not prove valid webhooks, paid charges, or fulfilled orders. Reconcile live Stripe charges and webhook delivery separately.

## GitHub Action

`.github/workflows/sales-fleet.yml` is **manual dispatch only**; its old schedule remains disabled. No unattended outbound is enabled by this PR.
Default is dry-run. Set secrets + live input only when ready to send.

## Deliverability and source integrity

No fabricated contact seed records are loaded. With no operator-supplied leads and no reachable authorized lead source, the fleet must return **zero leads**, not substitute example prospects. A known-delivery-failure suppression list is checked **before** a send approval or network call (nine unique recipients from late October–November 2026 Gmail failures; their hashes, not raw addresses, are tracked in `suppression.py`). Additional suppression lists can be provided through environment variables. Temporary delivery failures are held until re-verification. This protects only the `agents/sales_fleet` send path; external outbound tools must maintain their own suppression synchronization.

**Pre-send evidence requirement:** A syntactically valid address is not proof of opt-in, deliverability, or authorization. The existing GAR-530 recipient-bound approval remains mandatory. Do not interpret dry-run packets, sent messages, scheduled jobs, or delivered email as paid customers.

**Verification:** Run `pytest -q tests/test_sales_fleet_deliverability.py tests/test_gated_call_sites.py`. If CI is unavailable, tests remain *unverified* until they execute successfully in a controlled environment.

## 2026-11-29 revenue truth / commercial policy update

Canonical selling path: **$497 Lead Follow-Up Review**, then a separately
scoped and approved **$2,500 Callback Clock installation**. Both payment
links were independently confirmed active on the connected Garcar live
Stripe account, but an active link is not a payment or a buyer. Obsolete
$47 products are deliberately rejected; an unknown SKU never falls back
to a retired checkout.

Cold-introduction drafts contain **no Stripe checkout URL**, no unproven
ROI figures, and no promise that a customer has an unresolved problem.
A price-linked packet is preserved for operator review only. Calls to
`send_email` check the current offer, recipient, company, scope and exact
approved copy before GAR-530's recipient-specific approval gate. No recipient
is considered verified by default.

Required operator secrets for optional *reviewed* sends:
`FLEET_VERIFIED_EMAILS` (explicit comma-separated recipient allowlist);
for the $2,500 offer also `FLEET_SCOPE_APPROVED_EMAILS` (written scopes
confirmed outside the model). `FLEET_SUPPRESSED_EMAILS`,
`FLEET_SUPPRESSED_DOMAINS` and `FLEET_SUPPRESSED_COMPANIES` are independent
blocklists. Already confirmed organization holds (Tarrant Roofing, Alliance
Roofing DFW, DFW Roofing Pro) remain hard-blocked in the module.
These lists do not replace legal review or the GAR-530 send approval.

Missing lead fields do not default to fictional "Owner", "HVAC" or "DFW"
qualifications. An empty real lead source produces zero outbound candidates.
External Grok or third-party sales tools are **not** controlled by this code
and must use their own explicit suppression and product synchronization.

Do not report a sale from email drafts, sent mail, opened checkouts, payment
intent creation or an active payment link. Reconcile only succeeded live
payments, buyer identity and authorization before fulfillment. A payment
health endpoint does not establish end-to-end webhook delivery.


For manual GitHub Actions runs, configure the verified-recipient and
suppression allowlists as GitHub Actions **secrets**, then pass them into the
fleet job using the existing secret references. Do not place personal email
lists in committed workflow inputs or terminal logs. Missing secret values
remain blank and **block all live sends**. For $2,500 installation emails,
`FLEET_SCOPE_APPROVED_EMAILS` must be populated separately after written
scope approval. The GAR-530 recipient-bound authorization remains required
even when these allowlists are present.
