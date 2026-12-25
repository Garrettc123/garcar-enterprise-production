# Autonomous Sales Fleet

Run the read-only planning path with `python -m agents.sales_fleet.fleet --sku 497 --limit 10`. The GitHub workflow supports manual dispatch only. The $2,500 installation is scope-first.

Supply operator records through `FLEET_LEAD_JSON` or use optional Apollo People Search. Without either source the fleet reports zero leads. Apollo search provides research records, not unlocked emails. Draft eligibility requires a company, usable email, verified email status, source ID or source URL, a documented consent basis (requested contact, existing customer or opt-in), and the configured fit threshold. Explicitly suppressed and test-tagged rows are excluded. Missing optional title, location and industry stay empty. They are not filled with fictional Owner, HVAC, or DFW values.

Live email requires an explicit live run, a healthy payment endpoint, a configured sender, operator-verified recipient allowlists, a compliant footer, and a recipient-bound GAR-530 approval. A provider acceptance ID is recorded on successful submission. It does not establish inbox delivery or a sale.

Cold-introduction drafts contain no Stripe checkout URL, no unproven ROI figures, and no claim that a customer has an unresolved problem. Canonical offers are the version-controlled $497 Lead Follow-Up Review and the separately scoped $2,500 Callback Clock installation. Obsolete $47 products are rejected. An unknown SKU never falls back to a retired checkout. An active payment link is not a payment or a buyer.

## Env

| Var | Purpose |
|-----|---------|
| `FLEET_DRY_RUN` | `true` (default) or `false` |
| `FLEET_MAX_LEADS` | Cap per cycle (default 25) |
| `FLEET_MIN_SCORE` | Outreach threshold (default 55) |
| `GARCAR_DEFAULT_SKU` | `497` / `2500` |
| `RESEND_API_KEY` | Required for live email |
| `EMAIL_FROM` | Sender |
| `APOLLO_API_KEY` | Optional research source |
| `FLEET_LEAD_JSON` | JSON array of real, authorized leads; no example fallback |
| `FLEET_VERIFIED_EMAILS` | Explicit recipient allowlist; missing values block live sends |
| `FLEET_SCOPE_APPROVED_EMAILS` | Written-scope allowlist required for the $2,500 offer |
| `FLEET_SUPPRESSED_EMAILS` | Additional blocked recipients |
| `FLEET_SUPPRESSED_DOMAINS` | Additional blocked domains |
| `FLEET_SUPPRESSED_COMPANIES` | Additional blocked companies |
| `FLEET_MAILING_ADDRESS` | Required footer address before any live send |
| `FLEET_UNSUBSCRIBE_URL` | Required https opt-out URL before any live send |
| `FLEET_APPROVAL_ID` | Recipient-bound GAR-530 approval required for each live send |
| `GARCAR_PAYMENTS_URL` | Payments health check; HTTP reachability is not a captured charge |

## Deliverability

No fabricated contact seed records are loaded. A known-delivery-failure suppression list is checked before a send approval or network call. These gates protect only `agents/sales_fleet`. Do not report a sale from email drafts, sent mail, opened checkouts, payment-intent creation, or an active payment link. Reconcile succeeded live payments, buyer identity, and authorization before fulfillment.

`.github/workflows/sales-fleet.yml` is manual dispatch only. Configure allowlists as Actions secrets. Do not put personal email lists in committed workflow inputs.
