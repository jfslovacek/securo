"""The opt-in host script reads mail and the existing transaction API."""

from datetime import date, datetime
from email.message import EmailMessage
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from unittest.mock import MagicMock

import pytest

from scripts import amazon_receipts as sync


def account(name):
    return dict(
        name=name,
        sender="auto-confirm@amazon.com",
        user=name,
        host="imap.example.org",
        password_env="TEST_MAIL_PASSWORD",
        dollar_currency="USD",
    )


def message(html=False):
    msg = EmailMessage()
    msg["Subject"] = "Your Amazon.com order <ordered>"
    msg["Date"] = "Wed, 3 Jun 2026 12:00:00 -0400"
    msg["From"] = "Amazon.com <auto-confirm@amazon.com>"
    msg.set_content("Order 123-1234567-1234567\nCamera lens\nQty: 1\nOrder Total: $29.95")
    if html:
        msg.add_alternative(
            '<p>Order 123-1234567-1234567</p><a href="https://www.amazon.com/dp/ASIN">'
            "Camera lens</a><table><tr><td>Order Total:</td><td>$29.95</td></tr></table>",
            subtype="html",
        )
    return msg


@pytest.mark.parametrize("html", [True, False])
def test_extracts_titles_and_exact_order_total(html):
    receipt = sync.parse_receipt(message(html).as_bytes(), account("A"))
    assert receipt["products"] == ["Camera lens"]
    assert (receipt["currency"], receipt["total"], receipt["day"]) == ("USD", "29.95", "2026-06-03")
    assert receipt["order"] == "123-1234567-1234567"


def test_missing_or_conflicting_total_and_wrong_sender():
    msg = message()
    msg.set_content("Subtotal: $20.00\nTax: $2.00")
    assert not sync.parse_receipt(msg.as_bytes(), account("A"))["total"]
    msg.set_content("Grand Total: $22.00\nOrder Total: $24.00")
    assert not sync.parse_receipt(msg.as_bytes(), account("A"))["total"]
    msg.replace_header("From", "auto-confirm@amazon.com.example.org")
    assert sync.parse_receipt(msg.as_bytes(), account("A")) is None


def charge(**changes):
    row = dict(
        id="one",
        account_id="card",
        date="2026-06-04",
        amount="-29.95",
        currency="USD",
        description="AMZN Marketplace",
    )
    return row | changes


def test_match_respects_currency_card_date_amount_and_ambiguity():
    a = account("A") | {"card_ids": ["card"]}
    receipt = sync.parse_receipt(message().as_bytes(), a)
    rows = [
        charge(),
        charge(id="two"),
        charge(currency="CAD"),
        charge(account_id="other"),
        charge(date="2026-06-11"),
        charge(amount="-29.94"),
    ]
    assert sync.candidates(receipt, rows, a) == rows[:2]
    assert not sync.candidates(receipt | {"total": ""}, rows, a)


def test_scoped_read_only_transaction_pages(monkeypatch):
    requests = []

    def opened(request, timeout):
        import json

        assert (
            request.get_method() == "GET" and request.get_header("Authorization") == "Bearer test"
        )
        query = parse_qs(urlsplit(request.full_url).query)
        requests.append((query["q"][0], query["page"][0]))
        assert query["workspace_only"] == ["true"] and query["type"] == ["debit"]
        items = [charge(), charge(id="unrelated", description="Somewhere else")]
        return BytesIO(json.dumps(dict(items=items, total=501)).encode())

    opener = MagicMock()
    opener.open.side_effect = opened
    monkeypatch.setattr(sync, "build_opener", lambda handler: opener)
    assert sync.fetch_charges(
        "https://securo.example", "test", date(2026, 6, 1), date(2026, 6, 30)
    ) == [charge()]
    assert requests == [("amazon", "1"), ("amazon", "2"), ("amzn", "1"), ("amzn", "2")]


def test_two_mailboxes_same_uid_repeat_and_uidvalidity_change(tmp_path, monkeypatch):
    import sqlite3

    db = sqlite3.connect(tmp_path / "db")
    db.execute(
        "CREATE TABLE messages (source TEXT, uid INTEGER, receipt TEXT, PRIMARY KEY(source, uid))"
    )
    mail = MagicMock()
    mail.__enter__.return_value = mail
    mail.select.return_value = ("OK", [b"1"])
    mail.response.return_value = ("UIDVALIDITY", [b"42"])
    fetched = []

    def uid(command, *args):
        if command == "search":
            return "OK", [b"1"]
        assert args == (b"1", "(BODY.PEEK[])")
        fetched.append(1)
        return "OK", [(b"1", message().as_bytes()), b")"]

    mail.uid.side_effect = uid
    monkeypatch.setattr(sync.imaplib, "IMAP4_SSL", lambda *a, **kw: mail)
    monkeypatch.setenv("TEST_MAIL_PASSWORD", "test")
    since = date(2026, 6, 1)
    batches = [(a, sync.sync_account(db, a, since)) for a in (account("A"), account("B"))]
    assert len(fetched) == 2
    assert sync.sync_account(db, account("A"), since) == batches[0][1]
    assert len(fetched) == 2
    mail.response.return_value = ("UIDVALIDITY", [b"43"])
    assert sync.sync_account(db, account("A"), since) == batches[0][1]
    assert len(fetched) == 3
    mail.select.assert_called_with('"INBOX"', readonly=True)
    report = sync.render_report(
        "https://example.org",
        batches,
        [charge()],
        {"Hobbies": ["lens"]},
        since,
        datetime(2026, 6, 4),
    )
    assert "<td>A</td>" in report and "<td>B</td>" in report
    assert report.count("Hobbies") == report.count("/transactions?open=one") == 2
    assert "&lt;ordered&gt;" in report and "<ordered>" not in report


async def test_receipt_matches_via_securo_api_with_read_token(
    monkeypatch, client, auth_headers, test_transactions, session
):
    """Exercise the same URL, parameters and response schema as the scheduled job."""
    import asyncio

    row = test_transactions[0]
    row.description = "AMZN Marketplace"
    row.amount = sync.Decimal("29.95")
    row.date = date(2026, 6, 4)
    row.currency = "USD"
    row_id = str(row.id)
    await session.commit()
    token = await client.post(
        "/api/access-tokens",
        headers=auth_headers,
        json={"name": "Receipt review", "scopes": ["transactions:read"]},
    )
    assert token.status_code == 201
    loop = asyncio.get_running_loop()

    def opened(request, timeout):
        target = urlsplit(request.full_url)
        response = asyncio.run_coroutine_threadsafe(
            client.get(f"{target.path}?{target.query}", headers=dict(request.header_items())),
            loop,
        ).result(timeout)
        assert response.status_code == 200, response.text
        return BytesIO(response.content)

    opener = MagicMock()
    opener.open.side_effect = opened
    monkeypatch.setattr(sync, "build_opener", lambda handler: opener)
    charges = await asyncio.to_thread(
        sync.fetch_charges,
        "https://securo.example",
        token.json()["token"],
        date(2026, 6, 1),
        date(2026, 6, 10),
    )
    receipt = sync.parse_receipt(message().as_bytes(), account("A"))
    assert [r["id"] for r in sync.candidates(receipt, charges, account("A"))] == [row_id]


def test_recommendations_are_excluded_from_item_category_hints():
    msg = message()
    msg.add_alternative(
        '<p><a href="https://www.amazon.com/dp/123">Desk lamp</a></p>'
        "<p>Total: $12.00</p><h2>Recommended for you</h2>"
        '<a href="https://www.amazon.com/dp/456">Camera lens</a>',
        subtype="html",
    )
    receipt = sync.parse_receipt(msg.as_bytes(), account("A"))
    assert receipt["products"] == ["Desk lamp"]
    assert receipt["total"] == "12.00"
