# Garcar Enterprise — Live Offer

**Buyer:** real-estate team leads  
**Product:** backup rules around the CRM they already use so new leads get called  
**Implementation:** $2,500 one time, subject to written scope and acceptance criteria  
**Entry review:** $497 for one buyer-authorized lead export (1–50 records); installation credit only if expressly included in the written agreement

**Active lead-recovery offer policy (verified 2026-11-30):** The primary entry offer is a **$497 buyer-owned lead-export review** (1–50 records), followed only if appropriate by a **$2,500 total Callback Clock installation** after written scope, compatibility review, and an expressly agreed credit for an eligible paid review. The historical **$47 Lead Loss Audit is retired**; never recreate or pitch that checkout. The separate **$299 AI Automation Audit** is an active general-workflow offer, **not** the default lead-recovery product. Do not conflate the two. No published link is evidence of a successful payment.

**Verified Stripe checkout (live account, 2026-11-30):** $497, one-time, SKU `MLS-497`, active Payment Link `plink_1UEcv4FKGbk21LK57hRic0dR` at https://buy.stripe.com/8x2eVddjf0hQ86Tf0f43S2h. This establishes checkout configuration only; successful collection, customer ownership, payment capture, delivery authorization and fulfillment require separate independent evidence. Use an agreed secure intake method for buyer-owned lead records; do not solicit raw lists through public pages or regular email.

Page: https://garrettc123.github.io/  
One-pager to send after a call: https://garrettc123.github.io/overview.html  
Call script: `CASH_COMMAND.md`

Do not sell MARS, AI, or automation on the phone.
Sell: new leads get called back before they go somewhere else.

Use the verified $497 link only for the scoped review when a buyer elects to purchase. The $2,500 installation is **scope-first**, with written deliverables and compatible systems confirmed before payment. Do not infer automatic fulfillment or credit from checkout alone.

Documented Stripe webhook target (end-to-end production delivery **not verified by this README**): `https://garcar-payments.garrettc123.workers.dev/stripe-webhook`

## Recovery Status (2026-10-24)

Company domain `garcar.io` is unregistered (NXDOMAIN). All operational and customer contact is routed exclusively to the verified inbox `gwc2780@gmail.com`.

The primary lead-recovery path is the $497 review → scope-qualified $2,500 installation. A separate $299 general automation audit exists; do not treat its active checkout as verified delivery capability. All case-study claims and unproven feeds remain on hold until source-backed results and delivery evidence exist.

As of 2026-11-30, the live Stripe account had a negative available balance and no successful charges in a direct read. Payout verification and readiness require their own current checks. Historical failed test-card attempts do not establish a new customer payment or current checkout failure.

## Founder

Garrett Carrol · gwc2780@gmail.com · Grandview / Kopperl, TX

---

---

# Immutable Wealth Machine — guarded implementation

## Repository status
This branch contains a guarded implementation candidate. It is not a production deployment, compliance certification, live GraphRAG connection, or authorization for autonomous financial activity.

## Implemented foundation
- FastAPI permit-ingress endpoint.
- Vault-backed runtime secret retrieval with token or AWS IAM authentication.
- Fail-closed startup when Vault is required; production cannot disable Vault.
- Canonical JSON and SHA-256 ledger fingerprints.
- S3 writes request Object Lock Compliance retention and conditional create.
- Terraform provisions a versioned, private S3 bucket with Object Lock and KMS server-side encryption.
- Stripe webhook signature verification before payout-event recording.
- Payout records retain integer minor units and event identifiers.
- Permit decisions default to REVIEW_REQUIRED; no invented contractor ratings or automatic approval.
- Container runs non-root, read-only, with dropped Linux capabilities.
- CI runs unit tests, dependency audit and Terraform validation.

## Deliberately disabled
- GraphRAG provider connections and retrieval.
- Outbound email, SMS or customer outreach.
- Payout initiation, transfers or capital allocation.
- Autonomous approval of permits, contracts or payments.
- Production deployment and live customer traffic.

These require source-backed data, versioned policy definitions, idempotency/reconciliation tests, least-privilege cloud roles, monitoring, incident procedures and explicit release approval.

## Local checks
```bash
python -m pip install -r requirements.txt
pytest -q
python -m compileall -q src tests
terraform -chdir=terraform fmt -check -recursive
terraform -chdir=terraform init -backend=false
terraform -chdir=terraform validate
```

## Production prerequisites
1. Provision a uniquely named S3 Object Lock bucket; Object Lock must be enabled at bucket creation.
2. Review and apply Terraform using an authorized AWS deployment identity.
3. Configure an IAM workload role restricted to the ledger bucket and encryption key.
4. Configure Vault AWS IAM auth or a short-lived Vault token and attach `vault/policies/app-policy.hcl`.
5. Store the Stripe endpoint signing secret at `secret/garcar/production/keys` as `STRIPE_WEBHOOK_SECRET`.
6. Set `S3_LEDGER_BUCKET`, `AWS_REGION`, `VAULT_ADDR`, and the selected Vault authentication settings in the runtime.
7. Test against isolated AWS and Stripe test resources, then verify alerting, backups, retention and incident response.
8. Require passing CI and a reviewed deployment plan before production traffic.

**No cloud resources are created by CI.** Terraform validation is not a Terraform apply. S3 Object Lock COMPLIANCE retention is intentionally irreversible for the configured retention window; review retention and legal requirements before provisioning.
