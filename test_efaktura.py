import base64
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import Books, BooksError
from efaktura import Client, EFakturaError, Signer, _chunks, sync_incoming

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID
    HAVE_CRYPTO = True
except ImportError:  # pragma: no cover
    HAVE_CRYPTO = False


def make_p12(path, password=b"test123"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Firma")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(0xABC123).not_valid_before(dt.datetime(2020, 1, 1))
            .not_valid_after(dt.datetime(2040, 1, 1)).sign(key, hashes.SHA256()))
    with open(path, "wb") as fh:
        fh.write(pkcs12.serialize_key_and_certificates(b"t", key, cert, None,
                                                        serialization.BestAvailableEncryption(password)))
    return cert


def b64u_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


INVOICES = [
    {"euid": "E-1", "statusCode": "01", "statusName": "Испратена (Нова)", "docNumber": "A-100",
     "docDate": "2026-12-01", "docDeliveryDate": "2026-12-01", "docNetAmount": 1000, "docVatAmount": 180,
     "docGrossAmountR": 1180, "docAvansAmount": 0, "docFinalAmount": 1180, "sellerTin": "4030111111111"},
    {"euid": "E-2", "statusCode": "07", "statusName": "Сторнирана", "docNumber": "A-101",
     "docDate": "2026-12-02", "docDeliveryDate": "2026-12-02", "docNetAmount": 500, "docVatAmount": 90,
     "docGrossAmountR": 590, "docAvansAmount": 0, "docFinalAmount": 590, "sellerTin": "4030222222222"},
    {"euid": "E-3", "statusCode": "03", "statusName": "Прифатена", "docNumber": "A-102",
     "docDate": "2026-12-03", "docDeliveryDate": "2026-12-03", "docNetAmount": 200.5, "docVatAmount": 36.09,
     "docGrossAmountR": 236.59, "docAvansAmount": 0, "docFinalAmount": 236.59, "sellerTin": "4030111111111"},
]


class Mock(BaseHTTPRequestHandler):
    log = []
    pub = None

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        Mock.log.append(("GET", self.path, dict(self.headers), None))
        if self.path == "/api/v1/server-time":
            # серверот е "пред" за 2 часа - клиентот мора да се усогласи
            ts = (dt.datetime.now() + dt.timedelta(hours=2)).replace(microsecond=0).isoformat()
            return self._send({"timestamp": ts})
        if self.path == "/api/v1/companies/4030111111111":
            return self._send({"success": True, "company": {
                "taxNumber": "4030111111111", "name": "Добавувач ДООЕЛ",
                "address": {"street": "ул. Тест", "number": "5", "city": "Скопје", "zip": "1000"}}})
        if self.path.startswith("/api/v1/companies/"):
            return self._send({"success": False, "errorStatus": {"code": "NF"}})
        if self.path == "/api/v1/currency":
            return self._send({"success": True, "currencyList": [{"code": "MKD"}, {"code": "EUR"}]})
        if self.path == "/api/v1/reject-reasons":
            return self._send({"success": True, "rejectReasonList": [
                {"code": "O-1", "rejectReason": "ДДВ", "isActive": True},
                {"code": "O-9", "rejectReason": "Старо", "isActive": False}]})
        self._send({"success": False}, 404)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        head, body, sig = raw.split(".")
        # проверка на потписот
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        Mock.pub.verify(b64u_dec(sig), f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        payload = json.loads(b64u_dec(body))
        Mock.log.append(("POST", self.path, dict(self.headers), payload))
        ts = dt.datetime.fromisoformat(payload["requestTimestamp"])
        server_now = dt.datetime.now() + dt.timedelta(hours=2)
        if abs((server_now - ts).total_seconds()) > 300:
            return self._send({"success": False, "errorStatus": "timestamp"}, 400)
        if self.path.endswith("/purchase-invoice/invoices-status"):
            d1 = payload["dateFrom"]
            sel = INVOICES if d1 <= "2026-12-01" else []
            return self._send({"success": True, "errorStatus": None, "invoices": sel})
        if self.path.endswith("/accept-reject"):
            return self._send({"success": True})
        if self.path.endswith("/purchase-invoice/pdf"):
            return self._send({"success": True, "pdfBase64": base64.b64encode(b"%PDF-1.4 x").decode()})
        self._send({"success": False}, 404)


@unittest.skipUnless(HAVE_CRYPTO, "нема cryptography")
class EFakturaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.p12 = os.path.join(cls.tmp, "c.p12")
        cert = make_p12(cls.p12)
        Mock.pub = cert.public_key()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Mock.log.clear()
        self.signer = Signer.from_p12(self.p12, "test123")
        self.client = Client(self.url, "EUJP-1", "4030999000000", self.signer)
        self.books = Books(":memory:")

    def test_wrong_password(self):
        with self.assertRaises(EFakturaError):
            Signer.from_p12(self.p12, "pogresna")

    def test_signed_request_headers_and_time_sync(self):
        inv = self.client.purchase_invoices("2026-12-01", "2026-12-20")
        self.assertEqual(len(inv), 3)
        post = [x for x in Mock.log if x[0] == "POST"][0]
        h = {k.lower(): v for k, v in post[2].items()}
        self.assertEqual(h["x-eujp-id"], "EUJP-1")
        self.assertEqual(h["x-edb"], "4030999000000")
        self.assertEqual(h["x-serial-number"], "ABC123")
        self.assertEqual(post[3]["dateFrom"], "2026-12-01")  # потписот е веќе проверен во серверот
        self.assertEqual(inv[2]["net"], Decimal("200.5"))
        self.assertEqual(inv[0]["seller_tin"], "4030111111111")

    def test_long_range_is_chunked(self):
        self.assertEqual(len(list(_chunks("2026-01-01", "2026-03-31"))), 3)
        self.client.purchase_invoices("2026-10-01", "2026-12-20")
        posts = [x for x in Mock.log if x[0] == "POST"]
        self.assertEqual(len(posts), 3)
        self.assertEqual(posts[0][3]["dateFrom"], "2026-10-01")
        self.assertEqual(posts[-1][3]["dateTo"], "2026-12-20")

    def test_unsigned_client_cannot_call_signed(self):
        c = Client(self.url, "E", "T")
        with self.assertRaises(EFakturaError):
            c.purchase_invoices("2026-12-01", "2026-12-02")

    def test_accept_reject_pdf_reasons(self):
        self.client.accept_reject("E-1", True)
        self.client.accept_reject("E-3", False, "O-1", "Погрешен ДДВ")
        posts = [x[3] for x in Mock.log if x[0] == "POST"]
        self.assertTrue(posts[0]["isAccepted"] and posts[0]["rejectReasonCode"] is None)
        self.assertFalse(posts[1]["isAccepted"])
        self.assertEqual(posts[1]["rejectReasonCode"], "O-1")
        with self.assertRaises(EFakturaError):
            self.client.accept_reject("E-3", False)
        self.assertEqual([r["code"] for r in self.client.reject_reasons()], ["O-1"])
        self.assertTrue(self.client.purchase_invoice_pdf("E-1").startswith(b"%PDF"))

    def test_server_error_is_readable(self):
        c = Client(self.url + "/nepostoi", "E", "T", self.signer)
        with self.assertRaises(EFakturaError):
            c.server_time()
        with self.assertRaises(EFakturaError):
            Client("http://127.0.0.1:1", "E", "T").server_time()

    def test_sync_edit_book(self):
        r = sync_incoming(self.books, self.client, "2026-12-01", "2026-12-20")
        self.assertEqual((r["total"], r["new"]), (3, 3))
        self.assertEqual(r["unknown_suppliers"], 1)       # 4030222222222 не е пронајден
        rows = {x["euid"]: x for x in self.books.list_inbox()}
        self.assertEqual(rows["E-1"]["supplier_name"], "Добавувач ДООЕЛ")
        self.assertEqual(rows["E-3"]["supplier_name"], "Добавувач ДООЕЛ")
        self.assertIn("ул. Тест 5", rows["E-1"]["supplier_address"])

        # вашите измени не се пребришуваат при повторно освежување
        self.books.update_inbox("E-1", description="Канцелариски материјал", expense_account="400", pay_account="100")
        r2 = sync_incoming(self.books, self.client, "2026-12-01", "2026-12-20")
        self.assertEqual((r2["new"], r2["updated"]), (0, 3))
        self.assertEqual(self.books.get_inbox("E-1")["description"], "Канцелариски материјал")

        # книжење
        eid = self.books.book_inbox("E-1")
        self.assertTrue(eid)
        self.assertEqual(self.books.get_inbox("E-1")["local_state"], "booked")
        bal = self.books.account_balances()
        self.assertEqual(bal["400"], Decimal("1000.00"))
        self.assertEqual(bal["130"], Decimal("180.00"))
        self.assertEqual(bal["100"], Decimal("-1180.00"))
        tb = self.books.trial_balance()
        self.assertEqual(tb["totals"]["debit"], tb["totals"]["credit"])
        exp = self.books.list_expenses()
        self.assertEqual(exp[0]["ref"], "A-100")
        self.assertIn("Добавувач ДООЕЛ", exp[0]["description"])

        with self.assertRaises(BooksError):      # двојно книжење
            self.books.book_inbox("E-1")
        with self.assertRaises(BooksError):      # измена на книжена
            self.books.update_inbox("E-1", description="x")
        with self.assertRaises(BooksError):      # сторнирана кај УЈП
            self.books.book_inbox("E-2")
        self.books.book_inbox("E-3")             # заокружување 200.50 + 36.09 = 236.59
        self.assertEqual(self.books.account_balances()["220"], Decimal("-236.59"))

        # бришење на трошокот ја враќа фактурата меѓу нови
        self.books.delete_expense(eid)
        self.assertEqual(self.books.get_inbox("E-1")["local_state"], "new")
        self.assertEqual(self.books.account_balances()["400"], Decimal("200.50"))   # останува само Е-3
        self.assertNotIn("E-1", [e["ref"] for e in self.books.list_expenses()])
        self.books.book_inbox("E-1")             # може повторно

    def test_ignore_and_validation(self):
        sync_incoming(self.books, self.client, "2026-12-01", "2026-12-20")
        self.books.ignore_inbox("E-3")
        self.assertEqual([x["euid"] for x in self.books.list_inbox("ignored")], ["E-3"])
        self.books.ignore_inbox("E-3", False)
        with self.assertRaises(BooksError):
            self.books.update_inbox("E-1", expense_account="100")   # не е расход
        with self.assertRaises(BooksError):
            self.books.update_inbox("E-1", pay_account="120")
        with self.assertRaises(BooksError):
            self.books.get_inbox("нема")

    def test_mismatched_amounts_rejected(self):
        bad = dict(INVOICES[0], euid="E-9", docGrossAmountR=1200)
        self.books.upsert_inbox([Client._norm(bad)])
        with self.assertRaises(BooksError):
            self.books.book_inbox("E-9")


if __name__ == "__main__":
    unittest.main()
