import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from werkzeug.test import Client

import mail_sync
from formats import Review, digest, receipt, row, bank_money, t_movement
from journal import Ledger

BASE = """2020-01-01 open Assets:Test:RUB
2020-01-01 open Expenses:Groceries
2020-01-02 * "Samokat" ^test
  Assets:Test:RUB  -10 RUB
  Expenses:Groceries  10 RUB
"""
CHECK = """Кассовый чек / Приход ДАТА ВЫДАЧИ 02.01.2020 12:00
ФН 1234567890123456 ФД 123 ФПД 456
Место расчетов: samokat.ru
Цена за ед. Кол. Сумма 1. Товар 5.00 2 10.00 Товар Полный расчет ИТОГО 10.00"""


class Mail:
    def ids(self, query):
        return ["ab", "ab", "cd"]

    def message(self, uid):
        msg = EmailMessage()
        msg["Return-Path"] = "<test@ofd.invalid>"
        msg["Received"] = "from mail.ofd.invalid by mx.google.com with ESMTPS"
        msg["Authentication-Results"] = "mx.google.com; dkim=pass header.d=ofd.invalid"
        msg["From"] = "test@ofd.invalid"
        msg.set_content(CHECK)
        return msg


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sources = dict(
            ofd=["ofd.invalid"],
            banks=[],
            since=0,
            accounts={"test": "Assets:Test:RUB"},
            originals=[],
        )
        self.ledger = Ledger(BASE, self.sources, self.root)

    def statement(self, *rows):
        return self.ledger.statement([("test", "RUB", rows)], "doc")

    def test_replay(self):
        first = mail_sync.synchronize(self.ledger, Mail())
        self.assertEqual(
            (first["processed"], first["transactions"], first["receipts"]), (2, 1, 1)
        )
        restored = Ledger(BASE, self.sources, self.root)
        self.assertEqual(mail_sync.synchronize(restored, Mail())["processed"], 0)
        self.assertEqual(restored.render().count(b'event "receipt-item"'), 1)
        self.assertIn(b'bank_ref: "test"', restored.render())

    def test_overlap(self):
        old = row("2020-01-02", -1000, "Samokat")
        fresh = row("2020-01-09", -1000, "Samokat")
        self.assertEqual(self.statement(old, fresh, fresh), "added")
        self.assertEqual(self.statement(fresh, fresh), "overlap")
        self.assertEqual(self.ledger.publish()["transactions"], 3)
        with self.assertRaisesRegex(Review, "posting-date-overlap"):
            self.statement(
                row("2020-02-15", -300, "New"), row("2020-01-03", -1000, "Samokat")
            )

        self.assertEqual(self.ledger.publish()["transactions"], 3)
        with self.assertRaisesRegex(Review, "ambiguous-overlap"):
            self.statement(old, old)
        with self.assertRaisesRegex(Review, "ambiguous-overlap"):
            self.statement(row("2020-01-02", -1000, "Other shop"))
        with self.assertRaisesRegex(Review, "posting-date-overlap"):
            self.statement(
                row("2020-03-02", -200, "Shop"), row("2020-03-03", -200, "Shop")
            )

    def test_delayed_statement(self):
        self.sources["bank_shops"] = {"example": "shop.invalid"}
        ledger = Ledger(BASE, self.sources, self.root)
        text = CHECK.replace("samokat.ru", "shop.invalid").replace("02.01", "12.01")
        ledger.ticket(text)
        self.assertIn(b'reconciliation: "no-operation"', ledger.render())
        ledger.statement(
            [
                (
                    "test",
                    "RUB",
                    [
                        row("2020-01-12", -1000, "NOTEXAMPLE"),
                        row("2020-01-12", -1000, "EXAMPLE_123"),
                        row("2020-01-12", 1000, "EXAMPLE"),
                    ],
                )
            ],
            "doc",
        )
        self.assertIn(b'bank_ref: "mail-', ledger.render())
        ledger.ticket(text.replace("ФД 123", "ФД 124"))
        self.assertEqual(ledger.render().count(b'reconciliation: "ambiguous"'), 2)
        self.assertNotIn(b'bank_ref: "mail-', ledger.render())

    def test_issuer_and_replay(self):
        text = CHECK.replace("Место расчетов: samokat.ru", "Shop ИНН: 0000000000")
        subject = "Shop 02.01.2020 12:00"
        issuer = digest("inn:0000000000")
        self.sources["issuer_names"] = {
            issuer: "Shop",
            digest("inn:0000000001"): "Shop",
        }
        self.sources["issuer_shops"] = {issuer: "samokat.ru"}
        self.ledger.ticket(text, "Another shop")
        self.assertIn(b'reconciliation: "unknown-shop"', self.ledger.render())
        self.assertIsNone(self.ledger.verified_issuer("Buyer ИНН: 0000000000", subject))
        self.ledger.ticket(text, subject)
        self.assertIn(b'bank_ref: "test"', self.ledger.render())
        self.assertNotIn(b"0000000000", self.ledger.render())
        self.ledger.state.pop("issuers")
        self.sources["receipt_issuers"] = {receipt(text)["id"]: issuer}
        self.assertIn(b'bank_ref: "test"', self.ledger.render())
        self.assertEqual(self.ledger.ticket(text), "known")
        with self.assertRaisesRegex(Review, "conflicting-issuer"):
            self.ledger.ticket(text.replace("0000000000", "0000000001"), subject)

    def test_private_aliases(self):
        for bad in ([], {"label": []}, {"label": ""}):
            with self.assertRaisesRegex(Review, "invalid-bank_shops"):
                Ledger(BASE, dict(self.sources, bank_shops=bad), self.root)
        ledger = Ledger(
            BASE.replace("Samokat", "Samokat Vkusvill"), self.sources, self.root
        )
        ledger.ticket(CHECK)
        self.assertIn(b'reconciliation: "ambiguous"', ledger.render())
        self.assertIn(b'bank_ref: ""', ledger.render())

    def test_ambiguous_bank(self):
        self.ledger.ticket(CHECK)
        bank = self.ledger.purchases
        self.assertEqual(next(self.ledger.reconcile(bank + bank))[3], "ambiguous")
        self.assertEqual(next(self.ledger.reconcile([]))[3], "no-operation")

    def test_backlog(self):
        class Many(Mail):
            def ids(self, query):
                return (str(i) for i in range(50))

        self.assertTrue(mail_sync.synchronize(self.ledger, Many())["more"])
        self.assertNotIn("checkpoint", self.ledger.state)
        self.assertEqual(mail_sync.synchronize(self.ledger, Many())["processed"], 10)
        self.assertIn("checkpoint", self.ledger.state)

    def test_refund_and_conflict(self):
        self.assertEqual(
            receipt(CHECK.replace("Приход", "Возврат прихода"))["items"][0]["quantity"],
            "-2",
        )
        self.ledger.ticket(CHECK)
        with self.assertRaisesRegex(Review, "conflicting-receipt"):
            self.ledger.ticket(CHECK.replace("Товар 5", "Другой 5"))
        with self.assertRaisesRegex(Review, "receipt-total"):
            receipt(CHECK.replace("ИТОГО 10", "ИТОГО 19"))
        with self.assertRaisesRegex(Review, "advance"):
            receipt(CHECK + " Способ расчета аванс")

    def test_currency_restricted_category(self):
        base = BASE.replace("open Expenses:Groceries", "open Expenses:Groceries RUB")
        base = base.replace(
            "2020-01-01 open Expenses", "2020-02-01 open Expenses"
        ).replace("2020-01-02 *", "2020-02-02 *")
        base += "2020-01-01 open Assets:Test:USD\n"
        self.sources["accounts"]["other"] = "Assets:Test:USD"
        ledger = Ledger(base, self.sources, self.root)
        ledger.statement(
            [("other", "USD", [row("2020-01-04", -200, "Samokat")])], "doc"
        )
        self.assertIn(b"open Expenses:Groceries:USD", ledger.render())
        self.assertEqual(ledger.publish()["transactions"], 2)

    def test_trigger(self):
        key = self.root / "key"
        key.write_text("test")
        with (
            patch.object(mail_sync, "KEY", key),
            patch.object(mail_sync, "CREDENTIAL", self.root / "absent"),
        ):
            c = Client(mail_sync.handler)
            self.assertEqual(c.get("/sync").status_code, 404)
            self.assertEqual(c.post("/sync").status_code, 403)
            self.assertEqual(
                c.post("/sync", headers={"X-Fava-Trigger": "test"}).status_code, 503
            )

    def test_card_movement(self):
        payment = (
            "02.01.2020\n10:01\n03.01.2020\n11:05\n-5.00 ₽ -5.00 ₽ Оплата в SHOP 1234\n"
        )
        credit = "02.01.2020\n08:15\n02.01.2020\n08:15\n+20.00 ₽ +20.00 ₽ Внутренний перевод —\n"
        doc = (
            "Справка о движении средств\nНомер лицевого счета: "
            + "1" * 20
            + "\nДвижение средств за период с 01.01.2020 по 31.01.2020\n"
            + payment * 2
            + credit
            + "20,00 ₽Пополнения:\n10,00 ₽Расходы:"
        )
        account_hash, rows, period = t_movement(doc)
        with self.assertRaisesRegex(Review, "unknown-movement"):
            self.ledger.movement(account_hash, rows, "doc", period)
        self.sources["movement_accounts"] = {account_hash: "Liabilities:TBank:Test:RUB"}
        with patch("journal.pdf_text", return_value=doc):
            self.assertEqual(self.ledger.document(b"%PDF example"), "added")
            self.assertEqual(self.ledger.document(b"%PDF example"), "known")
            self.assertEqual(self.ledger.document(b"%PDF resend"), "overlap")
        self.assertEqual(self.ledger.publish()["transactions"], 4)
        self.assertIn(b"Assets:Clearing:Transfers", self.ledger.render())
        with self.assertRaisesRegex(Review, "ambiguous-movement"):
            self.ledger.movement(account_hash, rows[1:], "incomplete", period)
        with self.assertRaisesRegex(Review, "incomplete-movement"):
            self.ledger.movement(account_hash, rows[:2], "missing-credit", period)
        with self.assertRaisesRegex(Review, "conflicting-period"):
            self.ledger.movement(
                account_hash, rows + [dict(rows[0], time="10:02")], "extra", period
            )
        with self.assertRaisesRegex(Review, "ambiguous-movement"):
            self.ledger.movement(
                account_hash,
                [dict(rows[0], posted="2020-01-04"), *rows[1:]],
                "revised",
                period,
            )
        later = dict(rows[0], date="2020-02-01", posted="2020-02-01")
        self.assertEqual(
            self.ledger.movement(
                account_hash, [later], "next", ("2020-02-01", "2020-02-01", True)
            ),
            "added",
        )
        self.assertEqual(
            self.ledger.movement(
                account_hash,
                [later, dict(later, time="10:04")],
                "complete",
                ("2020-02-01", "2020-02-01", False),
            ),
            "added",
        )
        with self.assertRaisesRegex(Review, "movement-total"):
            t_movement(doc.replace("10,00 ₽", "11,00 ₽"))
        self.assertEqual(self.ledger.publish()["transactions"], 6)

    def test_sender_and_storage(self):
        reordered = Mail().message("a")
        del reordered["Return-Path"]
        reordered["Return-Path"] = "<test@ofd.invalid>"
        self.assertIn("dkim=pass", mail_sync.gmail_auth(reordered))
        extra = Mail().message("a")
        extra["Received"] = "from bogus.invalid by mx.google.com"
        with self.assertRaisesRegex(Review, "sender-verification"):
            mail_sync.process(self.ledger, extra, "a")
        duplicate = Mail().message("a")
        duplicate["Authentication-Results"] = "mx.google.com; dkim=fail"
        with self.assertRaisesRegex(Review, "sender-verification"):
            mail_sync.process(self.ledger, duplicate, "a")
        msg = Mail().message("a")
        msg.replace_header(
            "Authentication-Results",
            "mx.google.com; dkim=pass header.d=ofd.invalid.example",
        )
        with self.assertRaisesRegex(Review, "sender-verification"):
            mail_sync.process(self.ledger, msg, "a")
        self.ledger.publish()
        with self.assertRaisesRegex(Review, "changed-baseline"):
            Ledger(BASE + "\n", self.sources, self.root)
        self.ledger.index.unlink()
        with self.assertRaisesRegex(Review, "missing-index"):
            Ledger(BASE, self.sources, self.root)

    def test_separators(self):
        for value in ("1,230.45", "1230,45", "1.230,45", "1 230,45", 1230.45):
            self.assertEqual(bank_money(value), 123045)
        with self.assertRaises(Review):
            bank_money("1,230")
        with self.assertRaises(Review):
            bank_money("12 30,45")

    def test_processing_deadline(self):
        with patch.object(mail_sync, "monotonic", side_effect=[0, 0, 0, 0, 151]):
            result = mail_sync.synchronize(self.ledger, Mail())
        self.assertTrue(result["more"])
        self.assertNotIn("checkpoint", self.ledger.state)
