# GARCAR ENTERPRISE — First Verified Revenue Operating Pack

Version 2026-11-29. **Ready for owner review; NOT a claim of customers, delivered work or automated payments.**

## Commercial source of truth

**Primary:** $497 one-time Lead Follow-Up Review (buyer-owned export of up to 50 lead records, evidence-based callback and follow-up review).

**Secondary, only after written scope:** $2,500 one-time Callback Clock installation (configuration of named owners, backup owners and timers in the customer's agreed workflow).

The actual Garcar Enterprise live Stripe link for the $497 review is:
https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h

The actual live Stripe link for the $2,500 installation is:
https://buy.stripe.com/6oUaEX4MJ0hQevhf0f43S2i

Both URLs and their USD one-time prices were checked against the connected live Stripe account on November 29, 2026. They are not evidence of paid orders. Verify link state again before giving a specific buyer a checkout link. No payments, deployments, leads or outreach are authorized by this document. The old $47 sales path must never be used in this funnel.

## Autonomous agents with human-controlled boundaries

| Agent | Required input | Output | Must not do |
| --- | --- | --- | --- |
| Scout | Real inbound Gmail buyer reply, buyer-supplied request or operator-owned contact record with source | Source-linked opportunity candidate | Fabricate leads, unlock paid enrichment without approval |
| Resolver | Source link, known CRM history, opt-out and suppression | Duplicate and identity disposition | Infer that a HubSpot deal proves buying intent |
| Qualifier | Exact workflow and buyer's words | One relevant offer or one clarifying question | Promise recovered revenue or guess their problems |
| Draft agent | Operator-verified recipient, buyer provenance, consent, current SKU | Private unsent, exact-copy review packet | Auto-send, place checkout link into cold mass email |
| Approval owner | Exact recipient + copy + GAR-530 record | Explicit recipient-specific send authorization | Grant blanket autonomous send rights |
| Payment verifier | Direct connected Stripe livemode record | Verified succeeded charge/PaymentIntent, USD amount, correct buyer and SKU | Count link, open intent, unpaid session or test charge |
| Fulfillment | Buyer-accepted scope, real payment, secure authorized CSV | Independently reviewed review sheet and manifest | Contact the buyer's leads or upload their private CSV to GitHub |
| Expansion agent | Accepted deliverable and real buyer request | Separate written installation scope | Charge for an install or promise an unverified CRM integration |

The existing hourly Garcar revenue automation remains the monitoring layer; do not duplicate it. The local mission CLI is an **offline preparation tool** and cannot replace live CRM evidence, a reviewed send approval, a real Stripe payment or buyer acceptance.

## Private opportunity intake

Use a local, access-restricted JSON file containing a list of **genuine buyer evidence rows**, not synthetic CRM records. Each row requires:

- company, contact_name, email, title, vertical, city
- evidence_url: HTTPS link to the source record, with access controlled at source
- evidence_note: minimum 12 characters describing the buyer statement, not a model guess
- source_type: buyer_inbound, buyer_introduction, existing_customer, or cold_business
- verified_at: a timezone-aware ISO-8601 timestamp for operator's verification
- verified_by_operator: true only after an actual person checks the source
- offer_key: either 497 or 2500
- optional last_outbound_at: timezone-aware timestamp for prior contact deduplication

The app holds cold-business entries and unverified recipients, regardless of how persuasive generated copy sounds. A ready-for-review state is not a send authorization. The operator must separately configure the FLEET_VERIFIED_EMAILS secret/allowlist. For any $2,500 proposal, FLEET_SCOPE_APPROVED_EMAILS must also be configured after accepted written scope. Known company/email/domain suppressions stay in force.

Run from repo root:

    python -m agents.sales_fleet.revenue_mission --input /private/buyers.json --output /private/owner_review.json

The output includes the prospect's private contact details. The file is created owner-only (0600) and never overwritten. Keep its directory private; do not upload it to a CI artifact, public issue, analytics service or chatbot. The CLI prints only counts and hold reasons; no email sending, CRM write or payment call occurs.

With an empty JSON list the CLI returns zero buyer records; it never invents substitutes.

## Buyer discovery and qualification

Ask the buyer one testable question:

"Would you like an evidence-based review of a recent lead export so you can see which follow-up records need checking before buying more leads?"

Do not say that the business is missing calls, losing revenue, has no CRM, or needs a bot without evidence. If interested, confirm whether their own CRM or spreadsheet can export up to 50 recent lead records with timestamped activity. Explain the review is an offline analysis, not CRM migration or automated customer messaging.

### What $497 buys

- One CSV of 1 to 50 real buyer-owned leads.
- Evidence-backed first-contact, follow-up, estimate, and appointment record-gap review, if the buyer's export contains the relevant columns.
- A prioritized callback **review** queue, no guarantee that someone was never called.
- A reviewed output CSV and manifest with row counts, SHA-256 input/output hashes and reason codes.
- Delivery through an agreed secure channel and an opportunity to request corrections.

Target turnaround is 48 hours only **after** agreed scope, verified payment, usable authorized data and delivery capacity are established. Do not promise a guaranteed deadline before those are confirmed.

### When $2,500 is appropriate

After the buyer acknowledges an addressable gap and asks for implementation, scope the actual CRM, intake sources, authorized users, backup assignment policy, timeouts, alerts, after-hours handling, data flows, deployment method, testing/rollback, acceptance criteria and support. Only then invite payment. Any $497 credit is conditional on explicit written terms, not an automatic discount.

## Deal and payment proof

Do not fabricate a customer or declare a deal closed based on CRM fields. Before moving to fulfillment, the owner checks:

1. A written accepted scope with the real buyer identity and permitted data usage.
2. The exact Stripe live **succeeded** payment, corresponding amount/currency, timestamp, customer and SKU (not merely active checkout, created invoice or unpaid PaymentIntent).
3. Any fraud, refund, reversal, negative balance or payment-provider hold that affects delivery.
4. Secure file-transfer destination, access permissions, retention/deletion period and buyer contact.
5. Recipient-bound communication approval for any outgoing message.

Record proof in an access-controlled system outside public GitHub. No automated billing retry, subscription, invoice, refund, or disbursement is authorized.

## Buyer CSV contract

Existing processor: fulfillment/callback_review.py. Existing detailed runbook: fulfillment/README_CALLBACK_REVIEW.md.

Required case-sensitive headers: lead_id and inquiry_at. Optional: first_contact_at, last_contact_at, followup_due_at, followup_completed_at, estimate_sent_at, estimate_response_at, customer_reply_at, next_action, assigned_owner, appointment_at, appointment_confirmed_at.

Times must include an ISO-8601 timezone offset. A missing first-contact timestamp is only "not recorded in this export," not proof no one called. Do not create missing IDs, fabricate events, attach contact rows to Gmail, or leak customer data to GitHub logs.

Operator runs, only on an **authorized** customer CSV:

    python -m fulfillment.callback_review --input /private/buyer.csv --output /private/review.csv --as-of 2026-11-29T10:00:00-06:00

This creates a review CSV and a local JSON manifest; the target path must not already exist. Inspect every proposed P1/P2/P3/VERIFY_DATA classification before delivering. Correct any unsupported conclusion.

## Delivery and acceptance

- Authorized customer and scope verified.
- Correct real succeeded payment verified and reconciled.
- Input contains 1–50 unique real lead IDs and timezone-aware inquiry times.
- Processor tests passing and secure buyer export stored outside Git.
- Reviewer's recorded check of output rows, priorities and manifest hashes.
- Buyer receives output by agreed secure channel and acknowledges receipt.
- Corrections, retention/deletion and support documented.
- Only then, if requested, open a new scoped $2,500 installation discussion.

The staging payment-receipt/fulfillment integration is separately tracked in PR #47. A health endpoint or draft webhook is not proof of automatic fulfillment.

## Operating cadence and measurable funnel

Existing hourly monitor: only identify real buyer replies, new paid events, security/contact incidents, and actionable approvals. Never create repeated drafts or count emails as customers.

Daily owner review: sourced candidates, verified inbound buyers, consent/suppression holds, exact unsent drafts ready for approval, buyer acceptance, settled/live payment evidence, delivered reports and feedback.

Weekly: qualified buyer-to-accepted-scope conversion, succeeded payment volume from Stripe, fulfillment lead time, accuracy corrections, and retention/referral opportunities. Use denominators from verified records only; zero/unknown is preferable to made-up conversion percentages.

## Current known constraints

- External Grok automation reportedly created obsolete $47 drafts, including suppressed companies. It is outside the repository's reach; see issue #52. Do not assume its schedule or policy was changed.
- The HubSpot recent-deal sample contains many legacy $47 opportunities, including closed-lost and duplicates. Searches for Callback, 497, and 2500 deal names yielded no matching current opportunities. Stages and dollar figures are not verified sales.
- The connected live Stripe metric showed zero succeeded PaymentIntent volume for Oct 29–Nov 29 buckets, refreshed Nov 28. This is not a statement about unrefreshed later transactions.
- No new real qualified buyer can be produced from absent consented data.
- No credit-consuming enrichment, paid bids, outbound sends or automated charges should occur without prior explicit approval.

## Immediate operator action

Review any actual inbound buyer response, verify the contact source and permission, and run the mission CLI using only genuine evidence. A complete private packet can then be approved, sent and converted **only** through the existing controlled stages. The objective is the first independently verified $497 paid customer with a fulfillable scope, not another speculative lead list.
