# Garcar Customer-to-Cash Portal v1 (safe release candidate)

**Status:** Source code and isolated test suite, **not deployed**. Does not guarantee revenue, prove customer acceptance, or independently verify platform-wide production readiness.

This feature is the narrow revenue loop for the existing **MLS-497** $497 one-time callback-review offer. It deliberately reuses `fulfillment.callback_review.review_csv` already on `Garrettc123/garcar-enterprise-production/main`, rather than creating a second CSV rule engine. Its transaction gate is not an AI model, a sales bot, a Stripe checkout creator, or a CRM sender.

## Scope

1. Public responsive website `/`: offer description, real Stripe-hosted checkout URL, buyer-controlled intake form.
2. Intake `/api/intake`: basic buyer-provided business contact info, explicit consent to service follow-up, UUID-like internal order ID; no bulk lead lists or phone numbers.
3. Operator dashboard `/operator`: authenticated token in browser memory only; order states, live charge reconciliation (not net payouts), manual binding of a buyer order to a Stripe checkout ID.
4. Verification `/api/admin/verify`: reads live Checkout Session, live PaymentIntent and live Charge separately. Requires **complete + paid**, expected Payment Link **and** amount, currency, email, status, captured charge, zero refunds/dispute, live mode. A failed read blocks. Payment identifiers are unique to one intake.
5. Data-processing authorization `/api/admin/authorize`: human operator attests to documented buyer authority. This does **not** independently verify their rights.
6. Manual `python -m portal.cli review`: re-verifies live payment and invokes the pre-existing deterministic CSV processor; source data stays off HTTP endpoints. The current main-branch callback processor accepts **1–50 records**; bigger limits require merging and testing PR #49 first.
7. Manual delivery `/api/admin/deliver`: requires review status, operator QA/delivery confirmation, and a fresh live payment check; does not send a message, file or data automatically.
8. Optional Stripe webhook `/api/stripe/webhook`: checks raw bytes and timestamped Stripe signature, records event ID exactly once. **A webhook alone never marks a payment paid.**

## Local execution / Android Termux

Install Python 3.11+ and clone `Garrettc123/garcar-enterprise-production`. In its root directory, copy the included `portal/` directory. No third-party Python packages are required by the portal itself. The existing `fulfillment.callback_review` module must also be present for review processing.

```bash
export GARCAR_OPERATOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(36))')"
export GARCAR_PORTAL_DB="$HOME/.garcar/orders.sqlite3"
export GARCAR_HOST=127.0.0.1
export PORT=8091
python -m portal.server
```

On that same machine, visit `http://127.0.0.1:8091` for the offer; `/operator` for the administration interface. The token is not a customer login and should never be copied into chat, GitHub, logs, or a URL.

The public form and order log work without Stripe credentials. To verify live payments, set a **restricted Stripe live read-only** key with the minimum permissions for Checkout Sessions, PaymentIntents, Charges and charge listing (if using revenue report), in the host's secret manager:

- `GARCAR_STRIPE_READ_KEY`: *server-only*, must be a live key; never put it in JS or commit it.
- `GARCAR_STRIPE_WEBHOOK_SECRET`: optional server-only `whsec_...` for Stripe-signed webhook intake; configure endpoint in Stripe only after testing.

To see the real USD gross captured less refunds, not payouts or profit:

```bash
python -m portal.cli truth --days 30
```

To attach a paid live session and approve authorized export use `/operator`. The buyer's intake email must match the email used at Stripe checkout. The operator must confirm the source organization and data rights in writing. Orders stay **unpaid** unless three independent Stripe resource reads succeed.

Run the review **on the same host with access to the order SQLite database and its private filesystem**, after payment and buyer permission:

```bash
chmod 600 /path/to/approved-leads.csv
mkdir -p "$HOME/.garcar/reviews" && chmod 700 "$HOME/.garcar/reviews"
python -m portal.cli review \
  --order 'GC-ORDER_ID_FROM_DASHBOARD' \
  --input /path/to/approved-leads.csv \
  --outdir "$HOME/.garcar/reviews"
```

Inspect the prioritized CSV and JSON manifest, verify classifications/row counts/source fields and communicate results to the buyer **through your separately approved secure channel**. Then record the actual delivery reference in `/operator`. Do not claim delivery before it occurs.

## Production release safeguards

- Default server binding is loopback. For a reverse-proxy host such as Railway, configure TLS at the managed proxy and set `GARCAR_HOST=0.0.0.0`, `GARCAR_ALLOW_PUBLIC_BIND=1`, and `GARCAR_TLS_EDGE_CONFIRMED=1`. Confirm TLS and endpoint/domain separately; these environment flags alone do not verify it.
- Configure a strong unique `GARCAR_OPERATOR_TOKEN` in secrets; keep the admin page behind access controls or an IP allowlist. The 10/hour in-memory intake rate guard is basic; add edge rate-limiting, anti-spam and abuse prevention before public promotion.
- Mount a persistent, encrypted storage volume for the SQLite file; files containing customer contacts and reports are sensitive. Never commit SQLite or buyer exports. Configure backups, incident handling, retention/deletion and secure delivery. Do not deploy with ephemeral-only customer storage.
- Buyer intake collects personal data. Publish an adequate privacy notice, contact details and retention policy; obtain appropriate legal review, particularly before public rollout.
- No automated cold email/SMS/dialer. Buyers retain authority over their own lead consent and outreach. Human approval is required for each communication.
- Stripe-signed webhooks are stored for diagnostics only. The payment-status gate re-reads live Stripe source data to guard against stale or spoofed events. Refunds, disputes and payouts still require ongoing monitoring.
- Business pricing and the active checkout metadata were independently read on 2026-11-30 from Stripe account `Garcar enterprise`. Product copy currently reads **“Mark the leads that sat”** and should be aligned with the customer-facing scope before promotion.
- CI tests only use internal fixtures; **zero successful customer payments** were observed on 2026-11-30 in the current Stripe account read (five total charge objects, all failed). Do not substitute expected or synthetic activity for real sales.

## Integration and next gates

1. PR #61 proposes additional paid-review verification logic; review it for overlap and decide whether it should become the canonical gateway. Do not maintain duplicate payment authorities.
2. PR #64 adds independent release evidence, and PR #49 proposes a 500-row processor. Integrate only after each passes full CI and actual customer-safe smoke tests.
3. Isolate the portal as a separately configured Railway service or run locally behind a private tunnel. Do not repoint the existing production payment webhook or change Garcar One startup/ports.
4. Provide a real authorized **50-row buyer export**, verify a real captured $497 charge, run processor, human-QA the output and deliver securely. Reconcile Stripe refunds and payout status before claiming net cash.
5. Track paid buyers and actual delivered engagements, not impressions, model projections or checkout visits.
