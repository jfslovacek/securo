"""Build a local Amazon receipt review from IMAP and the Securo read API."""

import argparse
import imaplib
import json
import os
import re
import sqlite3
import ssl
import sys
import tempfile
import tomllib
from datetime import date, datetime, timedelta
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
ORDER = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")
TOTAL = re.compile(
    r"(?im)^\s*(?:order total|grand total|total charged|total)\s*:?\s*"
    r"(USD|CAD|GBP|EUR|\$|£|€)\s*((?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2})(?![\d,])"
)
MERCHANT = re.compile(r"\b(?:amazon|amzn)", re.I)


class ReceiptHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines = []
        self.products = []
        self.recommendations = False
        self.product = None
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self.hidden = True
        if tag in ("p", "br", "tr", "td", "div", "li"):
            self.lines.append("\n")
        if tag == "a" and re.search(
            r"/(?:dp|gp/product|gp/aw/d)/", unquote(dict(attrs).get("href") or "")
        ):
            self.product = []

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self.hidden = False
        if tag == "a" and self.product is not None:
            title = " ".join("".join(self.product).split())
            if title and not self.recommendations:
                self.products.append(title)
            self.product = None
        if tag in ("p", "tr", "td", "div", "li"):
            self.lines.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            if re.match(
                r"^(?:recommended for you|you might also like|customers who bought|buy it again)\b",
                data.strip(),
                re.I,
            ):
                self.recommendations = True
            self.lines.append(data)
            if self.product is not None:
                self.product.append(data)


def parse_receipt(raw, account):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if parseaddr(str(message.get("From", "")))[1].casefold() != account["sender"].casefold():
        return None
    subject = str(message.get("Subject", ""))
    part = message.get_body(preferencelist=("html", "plain"))
    body = ""
    if part is not None:
        try:
            body = part.get_content()
        except LookupError:  # Some senders mislabel the charset.
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                body = payload.decode("utf-8", errors="replace")
    products = []
    if part and part.get_content_type() == "text/html":
        parser = ReceiptHTML()
        parser.feed(body)
        body = "".join(parser.lines)
        products = parser.products
    # Plain text and some email tracking links omit the product URL. In the
    # English confirmation the item title commonly precedes its quantity.
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not products:
        products = [
            lines[i - 1]
            for i, line in enumerate(lines)
            if i
            and re.fullmatch(r"(?:Qty|Quantity)\s*:\s*\d+", line, re.I)
            and not lines[i - 1].lower().startswith(("http", "www."))
        ]
    order = ORDER.search(subject + "\n" + body)
    totals = set()
    for symbol, amount in TOTAL.findall(body):
        currency = {"$": account["dollar_currency"], "£": "GBP", "€": "EUR"}.get(
            symbol, symbol.upper()
        )
        totals.add((currency, str(Decimal(amount.replace(",", "")))))
    currency, total = totals.pop() if len(totals) == 1 else ("", "")
    try:
        day = parsedate_to_datetime(str(message["Date"])).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        day = ""
    return dict(
        order=order[0] if order else "",
        day=day,
        subject=subject,
        products=list(dict.fromkeys(products)),
        currency=currency,
        total=total,
    )


def checked(response):
    status, data = response
    if status != "OK":
        raise RuntimeError("IMAP server declined the mailbox operation")
    return data


def sync_account(db, account, since):
    # Include the source settings and UIDVALIDITY so a rebuilt or changed
    # mailbox cannot accidentally reuse another message's cache entry.
    with imaplib.IMAP4_SSL(
        account["host"], ssl_context=ssl.create_default_context(), timeout=45
    ) as mail:
        mail.login(account["user"], os.environ[account["password_env"]])
        folder = account.get("folder", "INBOX")
        if not re.fullmatch(r"[\w ./@-]+", folder) or not re.fullmatch(
            r"[\w.+-]+@[\w.-]+", account["sender"]
        ):
            raise ValueError("Unsupported folder name or sender address")
        checked(mail.select(f'"{folder}"', readonly=True))
        validity = mail.response("UIDVALIDITY")[1][0]
        if not validity:
            raise RuntimeError("Mailbox did not report UIDVALIDITY")
        source = json.dumps(
            [account[k] for k in ("name", "host", "user", "sender", "dollar_currency")]
            + [folder, validity.decode()]
        )
        uids = checked(
            mail.uid(
                "search",
                "SINCE",
                f"{since.day:02d}-{MONTHS[since.month - 1]}-{since.year}",
                "FROM",
                account["sender"],
            )
        )[0].split()
        receipts = {}
        for uid in uids:
            key = (source, int(uid))
            cached = db.execute(
                "SELECT receipt FROM messages WHERE source=? AND uid=?", key
            ).fetchone()
            if cached is None:
                parts = checked(mail.uid("fetch", uid, "(BODY.PEEK[])"))
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if raw is None:
                    raise RuntimeError("Unable to fetch a receipt; retry the sync")
                receipt = parse_receipt(raw, account)
                db.execute(
                    "INSERT OR REPLACE INTO messages VALUES (?, ?, ?)", (*key, json.dumps(receipt))
                )
            else:
                receipt = json.loads(cached[0])
            if receipt:
                # Identical copies of a confirmation (including a repeated
                # search) yield a single review row. Revised totals stay visible.
                fingerprint = json.dumps(receipt, sort_keys=True)
                receipts[fingerprint] = receipt
        return list(receipts.values())


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_charges(url, token, since, until):
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Expected a Securo base URL")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("Use HTTPS or a loopback URL for Securo")
    opener = build_opener(NoRedirect())
    charges = {}
    for term in ("amazon", "amzn"):
        page = 1
        while True:
            params = {
                "q": term,
                "type": "debit",
                "from": since.isoformat(),
                "to": until.isoformat(),
                "page": page,
                "limit": 500,
                "statement_view": "true",
                "workspace_only": "true",
                "exclude_ignored": "true",
                "exclude_transfers": "true",
                "status": "posted",
            }
            request = Request(
                f"{url}/api/transactions?{urlencode(params)}",
                headers={"Authorization": f"Bearer {token}"},
            )
            with opener.open(request, timeout=45) as response:
                result = json.load(response, parse_float=Decimal)
            for row in result["items"]:
                if any(
                    MERCHANT.search(row.get(k) or "")
                    for k in (
                        "description",
                        "original_description",
                        "payee",
                        "payee_name",
                        "payee_raw",
                    )
                ):
                    charges[row["id"]] = row
            if not result["items"] or page * params["limit"] >= result["total"]:
                break
            page += 1
    return list(charges.values())


def candidates(receipt, charges, account):
    if not receipt["day"] or not receipt["total"]:
        return []
    day = date.fromisoformat(receipt["day"])
    return [
        row
        for row in charges
        if (not account.get("card_ids") or row["account_id"] in account["card_ids"])
        and row["currency"] == receipt["currency"]
        and abs(Decimal(row["amount"])) == Decimal(receipt["total"])
        and -1 <= (date.fromisoformat(row["date"]) - day).days <= 7
    ]


def render_report(url, batches, charges, keywords, since, generated):
    rows = []
    for account, receipts in batches:
        for receipt in receipts:
            titles = " · ".join(receipt["products"])
            evidence = (titles + " " + receipt["subject"]).casefold()
            hints = [
                category
                for category, words in keywords.items()
                if any(word.strip() and word.casefold() in evidence for word in words)
            ]
            links = []
            for row in candidates(receipt, charges, account):
                target = escape(url + "/transactions?" + urlencode({"open": row["id"]}), quote=True)
                label = escape(row["date"] + " " + (row["description"] or "Amazon charge"))
                links.append(f'<a href="{target}">{label}</a>')
            cells = (
                receipt["day"],
                account["name"],
                receipt["order"],
                receipt["subject"],
                titles,
                " ".join((receipt["currency"], receipt["total"])).strip(),
                ", ".join(hints),
            )
            cells_html = "".join("<td>" + escape(cell or "—") + "</td>" for cell in cells)
            rows.append(
                (
                    receipt["day"],
                    "<tr>"
                    + cells_html
                    + "<td>"
                    + ("<br>".join(links) or "Review manually")
                    + "</td></tr>",
                )
            )
    headers = (
        "Email date",
        "Amazon account",
        "Order",
        "Email subject",
        "Items",
        "Order total",
        "Suggested categories",
        "Possible Securo charges",
    )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
        "<title>Amazon receipt review</title><style>body{font:1rem system-ui;margin:2rem}table{border-collapse:collapse}"
        "td,th{padding:.5rem;text-align:left;border-bottom:1px solid #aaa;vertical-align:top}</style>"
        f"<h1>Amazon receipt review</h1><p>Receipts since {since}. Updated {generated.isoformat(timespec='minutes')}.</p>"
        "<p>Open a possible charge to confirm its category or split it by item.</p>"
        "<table><thead><tr>"
        + "".join("<th>" + h + "</th>" for h in headers)
        + "</tr></thead><tbody>"
        + "".join(html for _, html in sorted(rows, reverse=True))
        + "</tbody></table>"
        + ("" if rows else "<p>No receipts in the selected period.</p>")
        + "</html>"
    )


def main(config_path, directory):
    with config_path.open("rb") as f:
        config = tomllib.load(f)
    accounts = config["account"]
    if not accounts or len({a["name"] for a in accounts}) != len(accounts):
        raise ValueError("Each receipt mailbox needs its own account name")
    sources = [
        (a["host"].casefold(), a["user"], a.get("folder", "INBOX"), a["sender"].casefold())
        for a in accounts
    ]
    if len(set(sources)) != len(sources):
        raise ValueError(
            "Choose separate mailboxes or separate receipt folders for each Amazon account"
        )
    days = config.get("lookback_days", 90)
    if not 1 <= days <= 366:
        raise ValueError("lookback_days must be between 1 and 366")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    generated = datetime.now().astimezone()
    today = generated.date()
    since = today - timedelta(days=days - 1)
    url = config["securo_url"].rstrip("/")
    batches = []
    with sqlite3.connect(directory / "receipts.sqlite3") as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS messages (source TEXT, uid INTEGER, receipt TEXT, PRIMARY KEY(source, uid))"
        )
        for account in accounts:
            with db:
                batches.append((account, sync_account(db, account, since)))
    charges = fetch_charges(url, os.environ[config["token_env"]], since - timedelta(days=1), today)
    html = render_report(url, batches, charges, config.get("categories", {}), since, generated)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as f:
        f.write(html)
    Path(f.name).replace(directory / "review.html")
    print(
        f"{sum(len(receipts) for _, receipts in batches)} receipts in {directory / 'review.html'}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("directory", type=Path, help="private cache and report directory")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        main(args.config, args.directory)
    except (ValueError, KeyError, OSError, sqlite3.Error, RuntimeError, imaplib.IMAP4.error) as exc:
        sys.exit(f"Receipt sync failed: {exc}")
