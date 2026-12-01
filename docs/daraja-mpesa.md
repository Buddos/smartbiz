# Safaricom Daraja M-Pesa

Daraja calls are server-to-server. Consumer credentials and the encryption key
must never be put in browser code or committed to source control. The default
business environment is **sandbox**; use sandbox app credentials and test
shortcodes until all test cases pass.

## Server configuration

Set these variables in the server's secret manager or local `.env`:

- `MPESA_CONSUMER_KEY` and `MPESA_CONSUMER_SECRET`: platform Daraja app
  credentials.
- `MPESA_ENCRYPTION_KEY`: Fernet key used to encrypt each business passkey.
  Generate once using
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
  Keep the same key across deployments and backups. Losing or rotating it
  without re-encrypting saved passkeys makes them unreadable.
- `MPESA_CALLBACK_BASE_URL`: the public HTTPS origin, for example
  `https://shop.example.com` (no trailing slash). It must route to this Django
  deployment.

Install the requirements and apply database migrations. In Business Settings →
M-Pesa / Daraja, enter the shortcode, choose Paybill or Till, leave the
environment on Sandbox, and enter the passkey. The saved passkey is encrypted
at rest and is never returned to the page. Select **Test connection** to check
the platform's Daraja credentials. **Register C2B URLs** registers the
business-specific C2B validation and confirmation URLs with Safaricom.

## Callback URLs

The settings page shows tokenized URLs. Configure the exact displayed URLs in
the Daraja app/portal as required:

- STK callback: `https://<public-host>/sales/mpesa/callback/<business-token>/stk/`
- C2B validation: `https://<public-host>/sales/mpesa/callback/<business-token>/validation/`
- C2B confirmation: `https://<public-host>/sales/mpesa/callback/<business-token>/confirmation/`

The opaque per-business path token is a callback secret. Do not publish it
outside the Daraja configuration. The server identifies STK tenants by matching
the CheckoutRequestID to a persisted request and its configured token; it does
not trust business claims in callback JSON. Callback routes accept POST only
and return Safaricom-compatible acknowledgements. HTTPS and a reachable public
address are required; localhost cannot receive production callbacks.

## Sandbox test checklist

1. Use a sandbox shortcode, passkey, consumer key, and consumer secret. Confirm
   the environment says Sandbox and **Test connection** succeeds.
2. Create an unpaid sale with M-Pesa selected. Confirm it remains unpaid until
   Daraja confirms payment.
3. Use a sandbox test phone number to send an STK request. Confirm the page
   shows a waiting state, and that the sale remains unpaid while the request is
   pending.
4. Send a successful sandbox payment. Confirm the callback creates one verified
   payment with the Safaricom receipt, updates the sale balance, and publishes
   a `mpesa_transaction` business WebSocket event. Reload the page and confirm
   the saved receipt still appears.
5. Test a declined/cancelled request and an unanswered request. Confirm failed,
   cancelled, or timeout states leave the sale unpaid and allow retry or manual
   entry.
6. Replay an identical callback and verify no duplicate payment is created.
   Submit a callback with a different amount and one with another transaction's
   CheckoutRequestID; neither should settle the sale.
7. Test a C2B confirmation. Confirm it appears under **Unmatched M-Pesa** and
   can be allocated to an eligible sale or recorded as customer credit.
8. Enter a manual receipt. Confirm it is labelled unverified, does not update
   the sale balance, and is only applied after an owner, manager, or admin
   approves it. Try reusing the receipt in the same business and confirm it is
   rejected.
9. Test Kenya mobile formats `07…`, `01…`, `2547…`, `2541…`, and `+254…`.
   Invalid or non-Kenyan numbers must be rejected before calling Daraja.

## Go live

Complete the sandbox checklist first. Request Safaricom production access and
confirm the business shortcode, shortcode type, passkey, and app credentials
are production-approved. Set production credentials in the server secret
manager, keep `MPESA_ENCRYPTION_KEY` unchanged, and set
`MPESA_CALLBACK_BASE_URL` to the production HTTPS domain. In the business
settings, test the connection against production, verify the displayed
tokenized callback URLs, and register C2B URLs. Run a low-value controlled
transaction and reconcile the Safaricom receipt before enabling routine use.

Never mark an M-Pesa sale paid based only on a browser response. Only verified
Daraja callbacks or a logged manager-approved manual override settle a sale.
