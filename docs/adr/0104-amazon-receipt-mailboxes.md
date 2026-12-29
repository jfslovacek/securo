# 0104. Read Amazon receipts on the operator's computer

- Status: Accepted for the jfslovacek fork
- Extends [0016](0016-outbound-calls-and-no-telemetry.md)

## Decision

Personal Amazon accounts can share a payment card while their order confirmations reach different mailboxes. The optional host command in `backend/scripts/amazon_receipts.py` contacts only its configured IMAP hosts over TLS and the operator's Securo transaction API when invoked. An operator can schedule it with cron. Securo's backend and workers acquire no mailbox credentials or new network access.

A private local report carries the source account and links to candidate charges for review. The tool uses a workspace-scoped read token. Only the person's choices in Securo write financial data. This accommodates orders whose items have different categories or whose shipment totals differ from the order total.

## Enforced by

`backend/tests/test_amazon_receipts.py` covers mailbox separation, cached reads, order parsing, candidate selection and the read-only API request.
