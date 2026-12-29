# Review purchases from two Amazon accounts

The receipt reader builds a private review page on your computer. Each row shows which Amazon account placed an order, the subject, available product names and the order total. Possible matches open the existing charge in Securo, where you can choose a category or split the charge between categories.

## Connect the mailboxes

Use Python 3.11 or newer on a computer that can reach both IMAP mailboxes and your Securo installation. The program uses the Python standard library. Enable IMAP and create an app password for each mailbox with your mail provider. For a provider that requires OAuth and disallows app passwords, use a compatible receipt mailbox or a mail rule that preserves the original sender. Use distinct folders if both accounts deliver to one mailbox.

In the Securo workspace containing the card charges, create an access token with only **Transactions → Read**. Sign in to that workspace in your browser when reviewing matches.

Store the following configuration in a private directory outside the checkout, for example `~/.config/securo-amazon/accounts.toml`. Replace the example email addresses, hostnames and URL. Set each sender to the **exact From address** of that account's Amazon order confirmations. The configuration names the environment variables that contain the three secrets.

```toml
securo_url = "https://finance.example.com"
token_env = "SECURO_RECEIPTS_TOKEN"
lookback_days = 90

[[account]]
name = "Personal"
host = "imap.gmail.com"
user = "personal@example.com"
folder = "INBOX"
sender = "auto-confirm@amazon.com"
password_env = "AMAZON_MAIL_PERSONAL"
dollar_currency = "USD"
# Optional: limit possible matches to these Securo financial account UUIDs.
# card_ids = ["00000000-0000-0000-0000-000000000001"]

[[account]]
name = "Household"
host = "imap.gmail.com"
user = "household@example.com"
folder = "INBOX"
sender = "auto-confirm@amazon.com"
password_env = "AMAZON_MAIL_HOUSEHOLD"
dollar_currency = "USD"

[categories]
Groceries = ["oatmeal", "coffee beans"]
Electronics = ["camera lens", "usb cable"]
```

Use category names from your workspace. A keyword in the subject or an item title suggests that category. A mixed order can have several suggestions. The account's `dollar_currency` resolves a bare dollar sign in that mailbox.

## Run and schedule

Set `SECURO_RECEIPTS_TOKEN`, `AMAZON_MAIL_PERSONAL` and `AMAZON_MAIL_HOUSEHOLD` in the scheduler environment. For cron you can put three shell-quoted `export NAME='value'` lines in `~/.config/securo-amazon/secrets.env`. Keep that file owner-readable only (`chmod 600`). Run once, replacing `/path/to/securo` with your checkout location.

```sh
. "$HOME/.config/securo-amazon/secrets.env"
python3 /path/to/securo/backend/scripts/amazon_receipts.py \
  "$HOME/.config/securo-amazon/accounts.toml" "$HOME/.local/share/securo-amazon"
```

Open `~/.local/share/securo-amazon/review.html` in your browser. An hourly crontab entry runs the same sync after setup. Use the absolute path to your Python interpreter if your scheduler has a different PATH.

```cron
15 * * * * . "$HOME/.config/securo-amazon/secrets.env" && python3 /path/to/securo/backend/scripts/amazon_receipts.py "$HOME/.config/securo-amazon/accounts.toml" "$HOME/.local/share/securo-amazon"
```

## What appears in the review

- The reader opens each folder read-only and reads confirmations in the configured lookback window (1–366 days). It caches extracted fields in a local SQLite file to avoid re-downloading unchanged mail. The cache can retain older receipts. Deleting the private output directory clears the cache and report, and a subsequent run rebuilds the current window.
- The parser recognizes English-language order confirmations, Amazon order numbers, product links or titles before a quantity, and explicitly labeled order totals. Amazon sometimes omits the items or total. Such receipts remain visible for manual review. Digital orders or other messages from additional sender addresses require separate configuration entries.
- A possible charge is a posted Amazon or AMZN debit with the same currency and exact amount, dated from one day before the receipt through seven days after. Restrict an account to its usual cards with `card_ids` when appropriate. Same-price purchases can yield several candidates. Split shipments, gift-card payments, later postings and refunds may need manual reconciliation. Verify the charge before applying a category.
- Sync reads Securo with the workspace-scoped token. Category changes happen in Securo when you save them. The report is replaced after a successful run of both mailboxes and the Securo query. Its update timestamp lets you spot a stale report if a scheduled run fails.
