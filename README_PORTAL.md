# Garcar Customer-to-Cash Portal v1

A runnable no-third-party-dependency Python full-stack portal for the **$497 Lead Follow-Up Review**, including public intake, Stripe live payment verification, offline-review integration, and a protected operator console.

**Start** from a directory containing `portal/` and `fulfillment/callback_review.py` (already in Garcar Enterprise Production):

```bash
export GARCAR_OPERATOR_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
./launch_garcar.sh
```

Open http://127.0.0.1:8091. See `docs/CASHFLOW_DEPLOYMENT.md` for data authorization, Stripe restricted-key setup and delivery.

This ZIP is designed to be applied to the existing `Garrettc123/garcar-enterprise-production` repository; it does not bundle that repository's already-existing customer CSV processor. Unit tests run with `python -m unittest discover -s tests -p test_portal.py -v`.

Not a guarantee of sales, a compliance certification, or evidence of a successful external charge. No unsolicited outreach, refunds, trades, payouts or cloud deployments.