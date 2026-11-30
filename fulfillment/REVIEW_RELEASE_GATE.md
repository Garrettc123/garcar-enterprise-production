# Independent callback review release evidence (operator-only)

Status: **source-code proposal, not deployed, not a customer acceptance or SOC 2 certificate**.

This gate checks a real customer review *after* the existing offline processor produces a CSV and JSON manifest. It recomputes every row from the private buyer export and the pinned rules version, compares the exact output bytes, rejects modified manifests and unsafe file permissions, and optionally creates an HMAC-signed **integrity-only** receipt.

## Trust boundaries

- **Integrity is not acceptance:** The report says only that files match deterministic rules and have not changed. It does not establish the customer's identity, actual CRM events, consent, payment, operator QA, receipt of delivery, or earned revenue.
- **No buyer records in GitHub or CI:** Keep the customer CSV, results and receipt in a restricted directory on an approved operator machine. CI uses isolated fixtures only.
- **No network:** This module never calls Stripe, a CRM, an email service, or an external HTTP endpoint.
- **No unauthorized external action:** The default operation reads files only. The optional receipt is local, created with private permissions, and cannot overwrite existing files.
- **Key custody:** Supply GARCAR_REVIEW_ATTESTATION_KEY from a private operator-managed secret source (at least 32 UTF-8 bytes). Never commit, echo, or upload it. An HMAC establishes possession of that shared key, not third-party independent notarization. For stronger tamper resistance, separately retain its digest in independently protected storage.
- **Do not use the signed receipt as customer acceptance or delivery confirmation.**

## Running the gate

An operator first validates buyer authority, negotiates a secure data-transfer and retention agreement, and reviews source permissions. For Linux/macOS local files: restrict source, output and manifest to mode 0600 before checking.

Run the existing review engine on a real, explicitly authorized export:

~~~sh
python -m fulfillment.callback_review \
  --input "$AUTHORIZED_LEAD_EXPORT" \
  --output "$REVIEW_OUTPUT_CSV" \
  --as-of "$REVIEW_AS_OF_WITH_TIMEZONE"
~~~

This creates "$REVIEW_OUTPUT_CSV.manifest.json".

Inspect without writing:

~~~sh
python -m fulfillment.review_release_gate \
  --input "$AUTHORIZED_LEAD_EXPORT" \
  --output "$REVIEW_OUTPUT_CSV" \
  --manifest "$REVIEW_OUTPUT_CSV.manifest.json"
~~~

The result always reports payment_verified=false, buyer_authorization_verified=false and delivery_performed=false; those facts are out of scope. If any row is UNVERIFIED, the release_state is HOLD_FOR_SOURCE_CORRECTION; otherwise it is PENDING_HUMAN_QA, **never automatically approved**.

For an optional signed, local audit artifact (new path only), set the signing key privately and run:

~~~sh
python -m fulfillment.review_release_gate \
  --input "$AUTHORIZED_LEAD_EXPORT" \
  --output "$REVIEW_OUTPUT_CSV" \
  --manifest "$REVIEW_OUTPUT_CSV.manifest.json" \
  --attest "$PRIVATE_NEW_ATTESTATION_JSON"
~~~

To verify the receipt later against *the unchanged original files*:

~~~sh
python -m fulfillment.review_release_gate \
  --input "$AUTHORIZED_LEAD_EXPORT" \
  --output "$REVIEW_OUTPUT_CSV" \
  --manifest "$REVIEW_OUTPUT_CSV.manifest.json" \
  --check-attestation "$PRIVATE_NEW_ATTESTATION_JSON"
~~~

No PII or individual lead identifiers appear in the command's JSON result. Note that any **file paths typed into a command** can still appear in local process listings or command history; use operator-protected directories.

## Human customer acceptance requirements

Before delivery, a human operator must separately confirm:

1. A real, successful, currently unreversed $497 Stripe order through the approved payment gate, with matching price and Checkout Session; an active link is not payment proof.
2. Written customer authorization to process the exact buyer-owned export and an approved secure channel.
3. Every output row against actual source activity history, timestamps, field mapping, unique source IDs, and customer-agreed priority criteria. No missing-call claim without evidence.
4. A private record of the payment reference, dataset arrival, data retention/deletion terms, QA decision, encrypted transfer, delivery acknowledgment and corrections.
5. A recheck for charge reversal or dispute immediately before release.

The 48-hour target applies only after confirmed payment and usable, securely transferred data. No automatic CRM write, call, text, email, billing transaction, or third-party upload is authorized by this module.

## Test and release boundary

Run: python -m unittest discover -s tests -p test_review_release_gate.py -v

Review failures are **stop conditions**; do not bypass them to deliver a report. Merge only after PR security and regression checks pass. Remote staging/production and a real buyer dataset are separate release gates.
