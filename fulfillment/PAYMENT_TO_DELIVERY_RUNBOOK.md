# $497 Lead Follow-Up Review — Payment-to-delivery gate

**State:** Operator-gated integration proposal. Not automatically deployed, not evidence of customer revenue or delivery. Never put credentials or buyer data in GitHub.

## Verified checkout and existing infrastructure

- Live Stripe Checkout Link: plink_1UEcv4FKGbk21LK57hRic0dR, $497 USD, one time, SKU MLS-497.
- Buyer checkout: https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h
- Existing staging receiver: https://garcar-sales-fulfillment-api-staging.up.railway.app/v1/fulfillment
- Offline data processor: fulfillment/callback_review.py
- Scope: fulfillment/FOLLOW_UP_REVIEW_497_SCOPE.md

## Steps: from customer to completed work

1. Qualify and agree scope; public inquiry forms must not collect buyer lead lists or credentials.
2. A buyer voluntarily completes live Stripe Checkout. An active link, pending payment or incomplete session does not authorize fulfillment.
3. Operator independently checks the real Checkout Session, PaymentIntent, line-item price, settlement and refund history via Stripe reads. Use a securely provisioned STRIPE_SECRET_KEY and run: python -m fulfillment.stripe_paid_gate --session "$BUYER_CHECKOUT_SESSION_ID". By default this is read-only and prints no customer email.
4. Operator can explicitly append --post after independently reviewing the verified result, using a securely configured FULFILLMENT_WEBHOOK_TOKEN. The existing staging receiver persists an idempotent, still-unfulfilled receipt. No production deployment or payment charge is performed.
5. Establish buyer authorization, a secure transfer channel, retention rules and documented field mapping. Do not accept raw customer records in ordinary email, GitHub or CI.
6. Review one authorized CSV of up to 50 rows using: python -m fulfillment.callback_review --input "$AUTHORIZED_LEAD_EXPORT" --output "$REVIEW_OUTPUT_CSV" --as-of "$REVIEW_AS_OF_WITH_TIMEZONE". Output must be a new restricted file.
7. Human validates every evidence-supported reason, customer ID, counts, checksums, summary and priority policy. Missing records are not proof a person was never contacted. No automatic CRM writes or outreach.
8. Deliver by an approved secure channel; record receipt, customer feedback and delivery evidence separately. Do not mark FULFILLED merely because a payment exists.

## Remaining production acceptance gates

- No automatic Stripe event subscriber or customer upload portal is created by this PR.
- Customer completion still requires authorization, suitable secure storage, human QA and delivery confirmation.
- Recheck for later refunds or disputes before delivery; a live payment can be reversed after initial reconciliation.
- Independently verify webhook signature routing, persistent dedupe, security, backups, failure recovery, CI, and the actual buyer flow before production promotion.
- A 48-hour target starts only when both the verified payment and securely received usable file are present.
- No real orders, trading, charges, new spending, emails, or production deployments are initiated.

## Offline verification

Run: python -m unittest discover -s tests -p test_stripe_paid_gate.py -v
