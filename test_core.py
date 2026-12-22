import os
import tempfile
import unittest
from decimal import Decimal

from core import Books, BooksError


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.b = Books(":memory:")
        self.cid = self.b.save_customer("Тест ДООЕЛ", "4030000000000", "Скопје")

    def items(self):
        return [
            {"description": "Услуга А", "qty": "2", "unit_price": "1000", "vat_rate": "18"},
            {"description": "Книга", "qty": "1", "unit_price": "500,50", "vat_rate": "5"},
        ]

    def test_invoice_totals_and_journal(self):
        iid = self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        inv, items = self.b.get_invoice(iid)
        self.assertEqual(inv["number"], "2026-0001")
        self.assertEqual(inv["net"], Decimal("2500.50"))
        self.assertEqual(inv["vat"], Decimal("385.03"))      # 360 + 25.03 (25.025 -> 25.03)
        self.assertEqual(inv["total"], Decimal("2885.53"))
        self.assertEqual(len(items), 2)
        tb = self.b.trial_balance()
        self.assertEqual(tb["totals"]["debit"], tb["totals"]["credit"])
        bal = self.b.account_balances()
        self.assertEqual(bal["120"], Decimal("2885.53"))

    def test_sequence_per_year(self):
        a = self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        b = self.b.create_invoice(self.cid, "2026-04-01", "2026-04-16", self.items())
        c = self.b.create_invoice(self.cid, "2027-01-05", "2027-01-20", self.items())
        self.assertEqual(self.b.get_invoice(a)[0]["number"], "2026-0001")
        self.assertEqual(self.b.get_invoice(b)[0]["number"], "2026-0002")
        self.assertEqual(self.b.get_invoice(c)[0]["number"], "2027-0001")

    def test_payment_and_cancel(self):
        iid = self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        self.b.mark_paid(iid, "2026-03-10", "100")
        self.assertEqual(self.b.get_invoice(iid)[0]["status"], "paid")
        self.assertEqual(self.b.account_balances().get("120", 0), 0)
        self.assertEqual(self.b.account_balances()["100"], Decimal("2885.53"))
        with self.assertRaises(BooksError):
            self.b.cancel_invoice(iid, "2026-03-11")
        jid = self.b.create_invoice(self.cid, "2026-03-02", "2026-03-17", self.items())
        self.b.cancel_invoice(jid, "2026-03-03")
        self.assertEqual(self.b.get_invoice(jid)[0]["status"], "canceled")
        self.assertEqual(self.b.vat_report("2026-01-01", "2026-12-31")["output_vat"], Decimal("385.03"))

    def test_expense_and_vat_report(self):
        self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        self.b.add_expense("2026-03-05", "Добавувач", "Ф-1", "Канцелариски", "400", "1000", "18", "220")
        r = self.b.vat_report("2026-03-01", "2026-03-31")
        self.assertEqual(r["output_vat"], Decimal("385.03"))
        self.assertEqual(r["input_vat"], Decimal("180.00"))
        self.assertEqual(r["payable"], Decimal("205.03"))
        self.assertEqual([x[0] for x in r["sales_by_rate"]], ["18", "5"])
        exp = self.b.list_expenses()
        self.assertEqual(exp[0]["total"], Decimal("1180.00"))
        self.assertEqual(exp[0]["net"], Decimal("1000.00"))

    def test_statements_balance(self):
        self.b.post_entry("2026-01-01", "Почетна состојба", [("100", 50000, 0), ("300", 0, 50000)])
        iid = self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        self.b.mark_paid(iid, "2026-03-05")
        self.b.add_expense("2026-03-06", "", "", "Закуп", "440", "3000", "0", "100")
        inc = self.b.income_statement("2026-01-01", "2026-12-31")
        self.assertEqual(inc["total_revenue"], Decimal("2500.50"))
        self.assertEqual(inc["total_expense"], Decimal("3000.00"))
        self.assertEqual(inc["profit"], Decimal("-499.50"))
        bs = self.b.balance_sheet("2026-12-31")
        self.assertEqual(bs["difference"], Decimal("0.00"))
        self.assertEqual(bs["result"], Decimal("-499.50"))

    def test_ledger(self):
        self.b.post_entry("2026-01-01", "Старт", [("100", 1000, 0), ("300", 0, 1000)])
        self.b.post_entry("2026-02-01", "Уште", [("100", 500, 0), ("300", 0, 500)])
        led = self.b.ledger("100", "2026-02-01", "2026-12-31")
        self.assertEqual(led["opening"], Decimal("1000.00"))
        self.assertEqual(led["closing"], Decimal("1500.00"))
        self.assertEqual(len(led["rows"]), 1)

    def test_validation(self):
        with self.assertRaises(BooksError):
            self.b.post_entry("2026-01-01", "Небаланс", [("100", 100, 0), ("300", 0, 99)])
        with self.assertRaises(BooksError):
            self.b.post_entry("2026-01-01", "Непозната", [("999", 100, 0), ("300", 0, 100)])
        with self.assertRaises(BooksError):
            self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16",
                                  [{"description": "x", "qty": "1", "unit_price": "1", "vat_rate": "10"}])
        with self.assertRaises(BooksError):
            self.b.create_invoice(self.cid, "2026-03-01", "2026-02-01", self.items())
        with self.assertRaises(BooksError):
            self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items(), revenue_account="100")
        # неуспешна фактура не смее да остави траги/број
        self.assertEqual(self.b.list_invoices(), [])
        iid = self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        self.assertEqual(self.b.get_invoice(iid)[0]["number"], "2026-0001")
        with self.assertRaises(BooksError):
            self.b.delete_customer(self.cid)

    def test_delete_manual_only(self):
        eid = self.b.post_entry("2026-01-01", "Старт", [("100", 1000, 0), ("300", 0, 1000)])
        self.b.delete_manual_entry(eid)
        self.assertEqual(self.b.journal(), [])
        self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items())
        first = self.b.journal()[0]["eid"]
        with self.assertRaises(BooksError):
            self.b.delete_manual_entry(first)

    def test_pdf(self):
        try:
            import reportlab  # noqa: F401
            from core import _register_fonts
            _register_fonts()
        except Exception as e:
            self.skipTest(f"PDF не може да се тестира овде: {e}")
        self.b.set_settings({"company_name": "Моја Фирма ДООЕЛ", "bank_account": "300000000000000"})
        iid = self.b.create_invoice(self.cid, "2026-03-01", "2026-03-16", self.items(), notes="Благодариме!")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f.pdf")
            self.b.invoice_pdf(iid, p)
            self.assertGreater(os.path.getsize(p), 1000)
            with open(p, "rb") as fh:
                self.assertTrue(fh.read(5) == b"%PDF-")


if __name__ == "__main__":
    unittest.main()
