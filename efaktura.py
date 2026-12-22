"""Клиент за е-Фактура API на УЈП, според документацијата "eInvoice-single-processing-api".

ВАЖНО - што е документирано, а што е претпоставка:
  * Адресите, заглавијата (X-EUJP-ID, X-EDB, X-SERIAL-NUMBER) и полињата на барањата и
    одговорите се преземени од PDF документацијата.
  * Барањата означени "signed as JWS" се праќаат како компактен JWS потпишан со вашиот
    квалификуван сертификат. Алгоритмот (RS256), заглавието на JWS и Content-Type НЕ се
    наведени во PDF-от. Овде се претпоставки (JWS_HEADER, JWS_CONTENT_TYPE) на едно место,
    за лесно менување ако тест-околината бара поинаку.
  * Не е тестирано против вистинскиот сервер на УЈП (нема пристап). Тестирано е против
    локален лажен сервер (test_efaktura.py).
"""
import base64
import json
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal

DEFAULT_BASE_URL = "https://efakturatest.ujp.gov.mk/einvoice_api"
JWS_HEADER = {"alg": "RS256"}          # ПРЕТПОСТАВКА
JWS_CONTENT_TYPE = "text/plain"        # ПРЕТПОСТАВКА
MAX_RANGE_DAYS = 31                    # големи периоди се делат на парчиња


class EFakturaError(Exception):
    """Грешка што се прикажува на корисникот."""


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Signer:
    """Потпишува JWS со приватниот клуч од .p12/.pfx датотека."""

    def __init__(self, key, cert):
        self.key, self.cert = key, cert

    @classmethod
    def from_p12(cls, path, password):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as e:
            raise EFakturaError(f"Не може да се прочита сертификатот: {e}")
        try:
            key, cert, _ = pkcs12.load_key_and_certificates(data, (password or "").encode() or None)
        except Exception:
            raise EFakturaError("Сертификатот не може да се отвори. Погрешна лозинка или невалидна датотека.")
        if key is None or cert is None:
            raise EFakturaError("Датотеката не содржи приватен клуч и сертификат.")
        if not isinstance(key, rsa.RSAPrivateKey):
            raise EFakturaError("Поддржани се само RSA сертификати.")
        return cls(key, cert)

    @property
    def serial(self):
        return format(self.cert.serial_number, "X")

    def sign(self, payload):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        head = _b64u(json.dumps(JWS_HEADER, separators=(",", ":")).encode())
        body = _b64u(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        signing_input = f"{head}.{body}".encode()
        sig = self.key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{body}.{_b64u(sig)}"


def _dec(x):
    return Decimal(str(x if x is not None else 0))


def _chunks(d1, d2, days=MAX_RANGE_DAYS):
    a = date.fromisoformat(d1)
    b = date.fromisoformat(d2)
    if b < a:
        raise EFakturaError("Крајниот датум е пред почетниот.")
    while a <= b:
        e = min(a + timedelta(days=days - 1), b)
        yield a.isoformat(), e.isoformat()
        a = e + timedelta(days=1)


class Client:
    def __init__(self, base_url, eujp_id, edb, signer=None, serial=None, timeout=30):
        self.base = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.eujp_id, self.edb = str(eujp_id).strip(), str(edb).strip()
        self.signer = signer
        self.serial = serial or (signer.serial if signer else None)
        self.timeout = timeout
        self._offset = None

    # ---------- ниско ниво ----------
    def _timestamp(self):
        """Времето на барањето мора да е во рамки од 5 минути од серверот, па го усогласуваме."""
        if self._offset is None:
            ts = self.server_time()
            try:
                server = datetime.fromisoformat(ts.split(".")[0])
            except ValueError:
                raise EFakturaError(f"Неочекуван формат на серверско време: {ts}")
            self._offset = server - datetime.now()
        return (datetime.now() + self._offset).replace(microsecond=0).isoformat(timespec="seconds")

    def _call(self, method, path, body=None, signed=False):
        headers = {"X-EUJP-ID": self.eujp_id, "X-EDB": self.edb, "Accept": "application/json"}
        data = None
        if signed:
            if not self.signer:
                raise EFakturaError("За ова барање е потребен дигитален сертификат.")
            payload = dict(body or {})
            payload["requestTimestamp"] = self._timestamp()
            data = self.signer.sign(payload).encode()
            headers["Content-Type"] = JWS_CONTENT_TYPE
            headers["X-SERIAL-NUMBER"] = self.serial
        elif body is not None:
            payload = dict(body)
            payload.setdefault("requestTimestamp", self._timestamp())
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:400]
            raise EFakturaError(f"УЈП врати грешка {e.code}: {text}")
        except urllib.error.URLError as e:
            raise EFakturaError(f"Нема врска со серверот на УЈП ({e.reason}).")
        except OSError as e:
            raise EFakturaError(f"Грешка во врската: {e}")
        try:
            resp = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise EFakturaError("Серверот врати невалиден одговор.")
        if isinstance(resp, dict) and resp.get("success") is False:
            err = resp.get("errorStatus")
            raise EFakturaError("УЈП го одби барањето: " + (json.dumps(err, ensure_ascii=False) if err else "непозната грешка"))
        return resp

    # ---------- шифрарници и информации (без потпис) ----------
    def server_time(self):
        return self._call("GET", "/api/v1/server-time")["timestamp"]

    def currencies(self):
        return self._call("GET", "/api/v1/currency").get("currencyList", [])

    def tax_indicators(self):
        return self._call("GET", "/api/v1/tax-indicators").get("taxIndicators", [])

    def tax_groups(self):
        return self._call("GET", "/api/v1/tax-groups").get("taxGroupList", [])

    def reject_reasons(self):
        return [r for r in self._call("GET", "/api/v1/reject-reasons").get("rejectReasonList", [])
                if r.get("isActive", True)]

    def company(self, tax_number):
        c = self._call("GET", f"/api/v1/companies/{tax_number}").get("company") or {}
        a = c.get("address") or {}
        street = " ".join(x for x in (a.get("street"), a.get("number")) if x)
        city = " ".join(x for x in (a.get("zip"), a.get("city")) if x)
        return {"tin": c.get("taxNumber") or tax_number, "name": c.get("name") or "",
                "address": ", ".join(x for x in (street, city) if x)}

    # ---------- влезни фактури (со потпис) ----------
    @staticmethod
    def _norm(inv):
        return {
            "euid": inv.get("euid", ""), "status_code": str(inv.get("statusCode", "")),
            "status_name": inv.get("statusName", ""), "doc_number": inv.get("docNumber", ""),
            "doc_date": inv.get("docDate") or "", "delivery_date": inv.get("docDeliveryDate") or "",
            "net": _dec(inv.get("docNetAmount")), "vat": _dec(inv.get("docVatAmount")),
            "gross": _dec(inv.get("docGrossAmountR")), "advance": _dec(inv.get("docAvansAmount")),
            "final": _dec(inv.get("docFinalAmount")), "seller_tin": inv.get("sellerTin", ""),
        }

    def purchase_invoices(self, date_from, date_to):
        """Листа на влезни фактури (ISO датуми). Го враќа полето од одговорот 'invoices'."""
        out, seen = [], set()
        for a, b in _chunks(date_from, date_to):
            resp = self._call("POST", "/api/v1/documents/purchase-invoice/invoices-status",
                              {"dateFrom": a, "dateTo": b}, signed=True)
            for inv in resp.get("invoices", []):
                n = self._norm(inv)
                if n["euid"] and n["euid"] not in seen:
                    seen.add(n["euid"])
                    out.append(n)
        return out

    def accept_reject(self, euid, accept, reject_reason_code=None, comment=None):
        if not accept and not reject_reason_code:
            raise EFakturaError("За одбивање мора да се избере причина.")
        body = {"euid": euid, "isAccepted": bool(accept),
                "rejectReasonCode": None if accept else reject_reason_code,
                "comment": comment or None}
        self._call("POST", "/api/v1/documents/purchase-invoice/accept-reject", body, signed=True)

    def purchase_invoice_pdf(self, euid):
        resp = self._call("POST", "/api/v1/documents/purchase-invoice/pdf", {"euid": euid}, signed=True)
        try:
            return base64.b64decode(resp["pdfBase64"])
        except (KeyError, ValueError):
            raise EFakturaError("Серверот не врати PDF.")


def sync_incoming(books, client, date_from, date_to):
    """Ги повлекува влезните фактури и ги става во листата за преглед.
    Името на добавувачот се наоѓа преку ЕДБ (ако пребарувањето не успее, останува празно)."""
    items = client.purchase_invoices(date_from, date_to)
    new, updated = books.upsert_inbox(items)
    missing = 0
    for tin in books.inbox_missing_suppliers():
        try:
            c = client.company(tin)
            books.set_inbox_supplier(tin, c["name"], c["address"])
        except EFakturaError:
            missing += 1
    return {"total": len(items), "new": new, "updated": updated, "unknown_suppliers": missing}
