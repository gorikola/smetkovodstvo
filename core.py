"""Јадро на сметководствениот софтвер (без графички интерфејс).

Двојно книговодство врз SQLite. Износите се чуваат како цели броја (денари/центи),
а се пресметуваат со Decimal за да нема грешки при заокружување.
"""
import os
import sqlite3
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from xml.sax.saxutils import escape

VAT_RATES = (Decimal("18"), Decimal("5"), Decimal("0"))

TYPES = {
    "asset": "Средства",
    "liability": "Обврски",
    "equity": "Капитал",
    "revenue": "Приходи",
    "expense": "Расходи",
}

# Поедноставен контен план. Прилагодете го со вашиот сметководител.
DEFAULT_ACCOUNTS = [
    ("100", "Жиро-сметка", "asset"),
    ("102", "Благајна", "asset"),
    ("120", "Купувачи во земјата", "asset"),
    ("130", "ДДВ - претходен данок (влезен)", "asset"),
    ("220", "Добавувачи во земјата", "liability"),
    ("230", "Обврски за плати", "liability"),
    ("240", "ДДВ - излезен данок (обврска)", "liability"),
    ("300", "Основачки капитал", "equity"),
    ("360", "Нераспределена добивка", "equity"),
    ("400", "Трошоци за материјали", "expense"),
    ("410", "Трошоци за енергија и гориво", "expense"),
    ("420", "Трошоци за услуги", "expense"),
    ("430", "Трошоци за плати", "expense"),
    ("440", "Трошоци за закуп", "expense"),
    ("470", "Останати расходи", "expense"),
    ("600", "Приходи од продажба на стоки", "revenue"),
    ("610", "Приходи од продажба на услуги", "revenue"),
    ("690", "Останати приходи", "revenue"),
]

DEFAULT_SETTINGS = {
    "company_name": "",
    "tax_id": "",
    "address": "",
    "bank_name": "",
    "bank_account": "",
    "currency": "МКД",
    "payment_days": "15",
    "ef_base_url": "https://efakturatest.ujp.gov.mk/einvoice_api",
    "ef_eujp_id": "",
    "ef_edb": "",
    "ef_cert_path": "",
    "ef_cert_serial": "",
}

STATUS_LABELS = {"open": "Неплатена", "paid": "Платена", "canceled": "Сторнирана"}


class BooksError(Exception):
    """Грешка што се прикажува на корисникот."""


# ---------- помошни функции ----------

def D(x):
    if isinstance(x, Decimal):
        return x
    s = str(x).strip().replace(" ", "")
    if not s:
        return Decimal(0)
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        raise BooksError(f"Невалиден број: {x}")


def q2(x):
    return D(x).quantize(Decimal("0.01"), ROUND_HALF_UP)


def to_cents(x):
    return int(q2(x) * 100)


def from_cents(c):
    return (Decimal(int(c or 0)) / 100).quantize(Decimal("0.01"))


def fmt(x):
    """1234.5 -> 1.234,50"""
    s = f"{q2(x):,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def parse_date(s):
    """Прифаќа ДД.ММ.ГГГГ или ГГГГ-ММ-ДД и враќа ISO текст."""
    s = str(s).strip()
    for f in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    raise BooksError(f"Невалиден датум: '{s}'. Користете ДД.ММ.ГГГГ")


def show_date(iso):
    if not iso:
        return ""
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d.%m.%Y")


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(
    code TEXT PRIMARY KEY, name TEXT NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('asset','liability','equity','revenue','expense')));
CREATE TABLE IF NOT EXISTS customers(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    tax_id TEXT DEFAULT '', address TEXT DEFAULT '', phone TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS journal_entries(
    id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, description TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'manual', ref TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS journal_lines(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    account_code TEXT NOT NULL REFERENCES accounts(code),
    debit INTEGER NOT NULL DEFAULT 0, credit INTEGER NOT NULL DEFAULT 0,
    CHECK(debit >= 0 AND credit >= 0));
CREATE TABLE IF NOT EXISTS invoices(
    id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT UNIQUE NOT NULL,
    date TEXT NOT NULL, due_date TEXT NOT NULL,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL DEFAULT 'open', paid_date TEXT, notes TEXT DEFAULT '',
    revenue_account TEXT NOT NULL,
    net INTEGER NOT NULL, vat INTEGER NOT NULL, total INTEGER NOT NULL,
    entry_id INTEGER REFERENCES journal_entries(id));
CREATE TABLE IF NOT EXISTS invoice_items(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    description TEXT NOT NULL, qty TEXT NOT NULL, unit_price TEXT NOT NULL,
    vat_rate TEXT NOT NULL, net INTEGER NOT NULL, vat INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_lines_entry ON journal_lines(entry_id);
CREATE INDEX IF NOT EXISTS ix_lines_acc ON journal_lines(account_code);
CREATE INDEX IF NOT EXISTS ix_entries_date ON journal_entries(date);
CREATE TABLE IF NOT EXISTS einvoice_inbox(
    euid TEXT PRIMARY KEY, status_code TEXT DEFAULT '', status_name TEXT DEFAULT '',
    doc_number TEXT DEFAULT '', doc_date TEXT DEFAULT '', delivery_date TEXT DEFAULT '',
    net INTEGER NOT NULL DEFAULT 0, vat INTEGER NOT NULL DEFAULT 0, gross INTEGER NOT NULL DEFAULT 0,
    advance INTEGER NOT NULL DEFAULT 0, final INTEGER NOT NULL DEFAULT 0,
    seller_tin TEXT DEFAULT '', supplier_name TEXT DEFAULT '', supplier_address TEXT DEFAULT '',
    description TEXT DEFAULT '', expense_account TEXT NOT NULL DEFAULT '400',
    pay_account TEXT NOT NULL DEFAULT '220',
    local_state TEXT NOT NULL DEFAULT 'new' CHECK(local_state IN ('new','booked','ignored')),
    entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
    fetched_at TEXT DEFAULT '');
"""


class Books:
    def __init__(self, path):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        with self.db:
            if not self.db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                self.db.executemany("INSERT INTO accounts VALUES (?,?,?)", DEFAULT_ACCOUNTS)
            for k, v in DEFAULT_SETTINGS.items():
                self.db.execute("INSERT OR IGNORE INTO settings VALUES (?,?)", (k, v))

    def close(self):
        self.db.close()

    def backup(self, dest):
        out = sqlite3.connect(dest)
        try:
            self.db.backup(out)
        finally:
            out.close()

    # ---------- поставки ----------
    def get_settings(self):
        return {r["key"]: r["value"] for r in self.db.execute("SELECT * FROM settings")}

    def set_settings(self, values):
        with self.db:
            for k, v in values.items():
                self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, str(v)))

    # ---------- конта ----------
    def list_accounts(self, type_=None):
        sql, p = "SELECT * FROM accounts", ()
        if type_:
            sql += " WHERE type=?"
            p = (type_,)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY code", p)]

    def get_account(self, code):
        r = self.db.execute("SELECT * FROM accounts WHERE code=?", (code,)).fetchone()
        if not r:
            raise BooksError(f"Непозната сметка: {code}")
        return dict(r)

    def add_account(self, code, name, type_):
        code, name = code.strip(), name.strip()
        if not code or not name:
            raise BooksError("Шифрата и називот се задолжителни.")
        if type_ not in TYPES:
            raise BooksError("Невалиден тип на сметка.")
        try:
            with self.db:
                self.db.execute("INSERT INTO accounts VALUES (?,?,?)", (code, name, type_))
        except sqlite3.IntegrityError:
            raise BooksError(f"Сметка со шифра {code} веќе постои.")

    # ---------- клиенти ----------
    def list_customers(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM customers ORDER BY name COLLATE NOCASE")]

    def get_customer(self, cid):
        r = self.db.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if not r:
            raise BooksError("Клиентот не постои.")
        return dict(r)

    def save_customer(self, name, tax_id="", address="", phone="", cid=None):
        name = name.strip()
        if not name:
            raise BooksError("Називот на клиентот е задолжителен.")
        with self.db:
            if cid:
                self.db.execute("UPDATE customers SET name=?,tax_id=?,address=?,phone=? WHERE id=?",
                                (name, tax_id.strip(), address.strip(), phone.strip(), cid))
                return cid
            cur = self.db.execute("INSERT INTO customers(name,tax_id,address,phone) VALUES (?,?,?,?)",
                                  (name, tax_id.strip(), address.strip(), phone.strip()))
            return cur.lastrowid

    def delete_customer(self, cid):
        if self.db.execute("SELECT 1 FROM invoices WHERE customer_id=?", (cid,)).fetchone():
            raise BooksError("Клиентот има фактури и не може да се избрише.")
        with self.db:
            self.db.execute("DELETE FROM customers WHERE id=?", (cid,))

    # ---------- книжења ----------
    def _post(self, iso_date, description, lines, kind="manual", ref=""):
        """lines = [(шифра, должи, побарува)]. Не прави commit - го прави повикувачот."""
        date.fromisoformat(iso_date)
        if not description.strip():
            raise BooksError("Описот на налогот е задолжителен.")
        prepared, td, tc = [], 0, 0
        for code, deb, cred in lines:
            deb, cred = to_cents(deb), to_cents(cred)
            if deb < 0 or cred < 0:
                raise BooksError("Износите не смеат да бидат негативни.")
            if deb and cred:
                raise BooksError("Една ставка не може да има и должи и побарува.")
            if not deb and not cred:
                continue
            self.get_account(code)
            td += deb
            tc += cred
            prepared.append((code, deb, cred))
        if len(prepared) < 2:
            raise BooksError("Налогот мора да има најмалку две ставки со износ.")
        if td != tc:
            raise BooksError(f"Налогот не е избалансиран: должи {fmt(from_cents(td))}, "
                             f"побарува {fmt(from_cents(tc))}.")
        cur = self.db.execute("INSERT INTO journal_entries(date,description,kind,ref) VALUES (?,?,?,?)",
                              (iso_date, description.strip(), kind, ref))
        eid = cur.lastrowid
        self.db.executemany(
            "INSERT INTO journal_lines(entry_id,account_code,debit,credit) VALUES (?,?,?,?)",
            [(eid, c, d, k) for c, d, k in prepared])
        return eid

    def post_entry(self, iso_date, description, lines, ref=""):
        with self.db:
            return self._post(iso_date, description, lines, "manual", ref)

    def delete_manual_entry(self, entry_id):
        r = self.db.execute("SELECT kind FROM journal_entries WHERE id=?", (entry_id,)).fetchone()
        if not r:
            raise BooksError("Налогот не постои.")
        if r["kind"] != "manual":
            raise BooksError("Само рачно внесени налози може да се бришат. "
                             "Фактурите се сторнираат, а трошоците се коригираат со нов налог.")
        with self.db:
            self.db.execute("DELETE FROM journal_entries WHERE id=?", (entry_id,))

    def journal(self, d1=None, d2=None):
        sql = ("SELECT e.id eid,e.date,e.description,e.kind,e.ref,l.account_code,a.name aname,l.debit,l.credit "
               "FROM journal_entries e JOIN journal_lines l ON l.entry_id=e.id "
               "JOIN accounts a ON a.code=l.account_code WHERE 1=1")
        p = []
        if d1:
            sql += " AND e.date>=?"
            p.append(d1)
        if d2:
            sql += " AND e.date<=?"
            p.append(d2)
        sql += " ORDER BY e.date, e.id, l.id"
        out = []
        for r in self.db.execute(sql, p):
            d = dict(r)
            d["debit"], d["credit"] = from_cents(r["debit"]), from_cents(r["credit"])
            out.append(d)
        return out

    # ---------- фактури ----------
    def create_invoice(self, customer_id, inv_date, due_date, items, revenue_account="610", notes=""):
        """items = [{'description','qty','unit_price','vat_rate'}]; датумите се ISO."""
        date.fromisoformat(inv_date)
        date.fromisoformat(due_date)
        if due_date < inv_date:
            raise BooksError("Рокот на плаќање не може да биде пред датумот на фактурата.")
        cust = self.get_customer(customer_id)
        acc = self.get_account(revenue_account)
        if acc["type"] != "revenue":
            raise BooksError("Сметката за приход мора да биде од тип 'Приходи'.")
        if not items:
            raise BooksError("Фактурата нема ставки.")
        rows, net_t, vat_t = [], Decimal(0), Decimal(0)
        for it in items:
            desc = str(it["description"]).strip()
            qty, price, rate = D(it["qty"]), D(it["unit_price"]), D(it["vat_rate"])
            if not desc:
                raise BooksError("Секоја ставка мора да има опис.")
            if qty <= 0:
                raise BooksError("Количината мора да биде поголема од 0.")
            if price < 0:
                raise BooksError("Цената не може да биде негативна.")
            if rate not in VAT_RATES:
                raise BooksError("Дозволени стапки на ДДВ: 18%, 5%, 0%.")
            net = q2(qty * price)
            vat = q2(net * rate / 100)
            net_t += net
            vat_t += vat
            rows.append((desc, format(qty.normalize(), "f"), format(price.normalize(), "f"),
                         format(rate.normalize(), "f"), to_cents(net), to_cents(vat)))
        total = net_t + vat_t
        year = inv_date[:4]
        with self.db:
            r = self.db.execute("SELECT value FROM settings WHERE key=?", (f"seq_{year}",)).fetchone()
            seq = (int(r["value"]) if r else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (f"seq_{year}", str(seq)))
            number = f"{year}-{seq:04d}"
            lines = [("120", total, 0), (revenue_account, 0, net_t)]
            if vat_t > 0:
                lines.append(("240", 0, vat_t))
            eid = self._post(inv_date, f"Фактура {number} - {cust['name']}", lines, "invoice", number)
            cur = self.db.execute(
                "INSERT INTO invoices(number,date,due_date,customer_id,notes,revenue_account,net,vat,total,entry_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (number, inv_date, due_date, customer_id, notes.strip(), revenue_account,
                 to_cents(net_t), to_cents(vat_t), to_cents(total), eid))
            iid = cur.lastrowid
            self.db.executemany(
                "INSERT INTO invoice_items(invoice_id,description,qty,unit_price,vat_rate,net,vat) "
                "VALUES (?,?,?,?,?,?,?)", [(iid,) + r for r in rows])
        return iid

    @staticmethod
    def _inv_dict(r):
        d = dict(r)
        for k in ("net", "vat", "total"):
            d[k] = from_cents(d[k])
        return d

    def list_invoices(self, status=None):
        sql = ("SELECT i.*, c.name customer FROM invoices i JOIN customers c ON c.id=i.customer_id")
        p = ()
        if status:
            sql += " WHERE i.status=?"
            p = (status,)
        sql += " ORDER BY i.date DESC, i.id DESC"
        return [self._inv_dict(r) for r in self.db.execute(sql, p)]

    def get_invoice(self, iid):
        r = self.db.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()
        if not r:
            raise BooksError("Фактурата не постои.")
        items = []
        for it in self.db.execute("SELECT * FROM invoice_items WHERE invoice_id=? ORDER BY id", (iid,)):
            d = dict(it)
            d["qty"], d["unit_price"], d["vat_rate"] = D(d["qty"]), D(d["unit_price"]), D(d["vat_rate"])
            d["net"], d["vat"] = from_cents(d["net"]), from_cents(d["vat"])
            items.append(d)
        return self._inv_dict(r), items

    def mark_paid(self, iid, iso_date, bank_account="100"):
        inv, _ = self.get_invoice(iid)
        if inv["status"] != "open":
            raise BooksError("Само неплатена фактура може да се означи како платена.")
        if bank_account not in ("100", "102"):
            raise BooksError("Плаќањето оди на жиро-сметка (100) или благајна (102).")
        date.fromisoformat(iso_date)
        with self.db:
            self._post(iso_date, f"Наплата на фактура {inv['number']}",
                       [(bank_account, inv["total"], 0), ("120", 0, inv["total"])], "payment", inv["number"])
            self.db.execute("UPDATE invoices SET status='paid', paid_date=? WHERE id=?", (iso_date, iid))

    def cancel_invoice(self, iid, iso_date):
        inv, _ = self.get_invoice(iid)
        if inv["status"] != "open":
            raise BooksError("Може да се сторнира само неплатена фактура.")
        date.fromisoformat(iso_date)
        net = inv["net"]
        lines = [("120", 0, inv["total"]), (inv["revenue_account"], net, 0)]
        if inv["vat"] > 0:
            lines.append(("240", inv["vat"], 0))
        with self.db:
            self._post(iso_date, f"Сторно на фактура {inv['number']}", lines, "storno", inv["number"])
            self.db.execute("UPDATE invoices SET status='canceled' WHERE id=?", (iid,))

    # ---------- трошоци ----------
    def add_expense(self, iso_date, supplier, doc_no, description, expense_account, net, vat_rate, pay_account):
        """pay_account: '100', '102' или '220' (неплатено - обврска кон добавувач)."""
        acc = self.get_account(expense_account)
        if acc["type"] != "expense":
            raise BooksError("Сметката за трошок мора да биде од тип 'Расходи'.")
        if pay_account not in ("100", "102", "220"):
            raise BooksError("Невалиден начин на плаќање.")
        net, rate = q2(net), D(vat_rate)
        if net <= 0:
            raise BooksError("Износот мора да биде поголем од 0.")
        if rate not in VAT_RATES:
            raise BooksError("Дозволени стапки на ДДВ: 18%, 5%, 0%.")
        vat = q2(net * rate / 100)
        desc = f"{supplier.strip()}: {description.strip()}" if supplier.strip() else description.strip()
        lines = [(expense_account, net, 0)]
        if vat > 0:
            lines.append(("130", vat, 0))
        lines.append((pay_account, 0, net + vat))
        with self.db:
            return self._post(iso_date, desc, lines, "expense", doc_no.strip())

    def list_expenses(self, d1=None, d2=None):
        sql = ("SELECT e.id,e.date,e.description,e.ref,"
               "SUM(l.debit) total, "
               "SUM(CASE WHEN l.account_code='130' THEN l.debit ELSE 0 END) vat "
               "FROM journal_entries e JOIN journal_lines l ON l.entry_id=e.id "
               "WHERE e.kind='expense'")
        p = []
        if d1:
            sql += " AND e.date>=?"
            p.append(d1)
        if d2:
            sql += " AND e.date<=?"
            p.append(d2)
        sql += " GROUP BY e.id ORDER BY e.date DESC, e.id DESC"
        out = []
        for r in self.db.execute(sql, p):
            d = dict(r)
            d["total"], d["vat"] = from_cents(r["total"]), from_cents(r["vat"])
            d["net"] = d["total"] - d["vat"]
            out.append(d)
        return out

    # ---------- влезни е-фактури (преглед пред книжење) ----------
    _INBOX_API = ("status_code", "status_name", "doc_number", "doc_date", "delivery_date",
                  "net", "vat", "gross", "advance", "final")

    def upsert_inbox(self, items):
        """Додава нови и освежува податоци од УЈП. Вашите измени (добавувач, сметки, опис) остануваат."""
        new = upd = 0
        now = datetime.now().isoformat(timespec="seconds")
        with self.db:
            for it in items:
                vals = {k: it.get(k, "") for k in self._INBOX_API}
                for k in ("net", "vat", "gross", "advance", "final"):
                    vals[k] = to_cents(it.get(k, 0))
                if self.db.execute("SELECT 1 FROM einvoice_inbox WHERE euid=?", (it["euid"],)).fetchone():
                    sets = ",".join(f"{k}=?" for k in vals)
                    self.db.execute(f"UPDATE einvoice_inbox SET {sets}, seller_tin=?, fetched_at=? WHERE euid=?",
                                    list(vals.values()) + [it.get("seller_tin", ""), now, it["euid"]])
                    upd += 1
                else:
                    cols = ",".join(vals)
                    q = ",".join("?" * len(vals))
                    self.db.execute(
                        f"INSERT INTO einvoice_inbox(euid,{cols},seller_tin,description,fetched_at) VALUES (?,{q},?,?,?)",
                        [it["euid"]] + list(vals.values()) +
                        [it.get("seller_tin", ""), f"е-Фактура {it.get('doc_number', '')}".strip(), now])
                    new += 1
        return new, upd

    def inbox_missing_suppliers(self):
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT seller_tin FROM einvoice_inbox WHERE supplier_name='' AND seller_tin!=''")]

    def set_inbox_supplier(self, tin, name, address=""):
        with self.db:
            self.db.execute("UPDATE einvoice_inbox SET supplier_name=?, supplier_address=? "
                            "WHERE seller_tin=? AND supplier_name=''", (name, address, tin))

    def _inbox_row(self, r):
        d = dict(r)
        for k in ("net", "vat", "gross", "advance", "final"):
            d[k] = from_cents(d[k])
        return d

    def list_inbox(self, state=None):
        sql, p = "SELECT * FROM einvoice_inbox", ()
        if state:
            sql += " WHERE local_state=?"
            p = (state,)
        return [self._inbox_row(r) for r in self.db.execute(sql + " ORDER BY doc_date DESC, euid", p)]

    def get_inbox(self, euid):
        r = self.db.execute("SELECT * FROM einvoice_inbox WHERE euid=?", (euid,)).fetchone()
        if not r:
            raise BooksError("Фактурата не постои во листата.")
        return self._inbox_row(r)

    def update_inbox(self, euid, supplier_name=None, description=None, expense_account=None, pay_account=None):
        row = self.get_inbox(euid)
        if row["local_state"] == "booked":
            raise BooksError("Книжена фактура не може да се менува. Избришете го трошокот во табот „Трошоци“ "
                             "за повторно да ја уредите.")
        if expense_account is not None and self.get_account(expense_account)["type"] != "expense":
            raise BooksError("Видот на трошок мора да биде сметка од тип 'Расходи'.")
        if pay_account is not None and pay_account not in ("100", "102", "220"):
            raise BooksError("Невалиден начин на плаќање.")
        new = {"supplier_name": supplier_name, "description": description,
               "expense_account": expense_account, "pay_account": pay_account}
        new = {k: (v.strip() if isinstance(v, str) else v) for k, v in new.items() if v is not None}
        if not new:
            return
        with self.db:
            self.db.execute(f"UPDATE einvoice_inbox SET {','.join(k + '=?' for k in new)} WHERE euid=?",
                            list(new.values()) + [euid])

    def ignore_inbox(self, euid, ignore=True):
        row = self.get_inbox(euid)
        if row["local_state"] == "booked":
            raise BooksError("Книжена фактура не може да се игнорира.")
        with self.db:
            self.db.execute("UPDATE einvoice_inbox SET local_state=? WHERE euid=?",
                            ("ignored" if ignore else "new", euid))

    def book_inbox(self, euid, iso_date=None):
        """Ја книжи влезната е-фактура како трошок (трошок + влезен ДДВ / жиро, благајна или добавувач)."""
        row = self.get_inbox(euid)
        if row["local_state"] == "booked":
            raise BooksError("Оваа фактура е веќе книжена.")
        if row["status_code"] == "07":
            raise BooksError("Фактурата е сторнирана кај УЈП и не може да се книжи.")
        net, vat, gross = row["net"], row["vat"], row["gross"]
        if net + vat != gross:
            raise BooksError(f"Износите од УЈП не се совпаѓаат: основица {fmt(net)} + ДДВ {fmt(vat)} "
                             f"≠ вкупно {fmt(gross)}. Проверете ја фактурата кај УЈП.")
        if gross <= 0:
            raise BooksError("Износот на фактурата е 0.")
        day = iso_date or row["doc_date"] or date.today().isoformat()
        desc = (f"{row['supplier_name']}: " if row["supplier_name"] else "") + (row["description"] or "е-Фактура")
        lines = [(row["expense_account"], net, 0)]
        if vat > 0:
            lines.append(("130", vat, 0))
        lines.append((row["pay_account"], 0, gross))
        with self.db:
            eid = self._post(day, desc, lines, "expense", row["doc_number"])
            self.db.execute("UPDATE einvoice_inbox SET local_state='booked', entry_id=? WHERE euid=?", (eid, euid))
        return eid

    def delete_expense(self, entry_id):
        """Го брише книжењето на трошок. Ако доаѓа од е-фактура, таа се враќа меѓу 'нови'."""
        r = self.db.execute("SELECT kind FROM journal_entries WHERE id=?", (entry_id,)).fetchone()
        if not r or r["kind"] != "expense":
            raise BooksError("Изберете трошок.")
        with self.db:
            self.db.execute("UPDATE einvoice_inbox SET local_state='new', entry_id=NULL WHERE entry_id=?", (entry_id,))
            self.db.execute("DELETE FROM journal_entries WHERE id=?", (entry_id,))

    # ---------- извештаи ----------
    def _sums(self, d1=None, d2=None):
        sql = ("SELECT l.account_code c, SUM(l.debit) d, SUM(l.credit) k FROM journal_lines l "
               "JOIN journal_entries e ON e.id=l.entry_id WHERE 1=1")
        p = []
        if d1:
            sql += " AND e.date>=?"
            p.append(d1)
        if d2:
            sql += " AND e.date<=?"
            p.append(d2)
        sql += " GROUP BY l.account_code"
        return {r["c"]: (r["d"], r["k"]) for r in self.db.execute(sql, p)}

    def account_balances(self):
        """Салдо по сметка (должи минус побарува) за сите книжења."""
        s = self._sums()
        return {c: from_cents(d - k) for c, (d, k) in s.items()}

    def trial_balance(self, d1=None, d2=None):
        sums = self._sums(d1, d2)
        rows = []
        tot = dict(debit=0, credit=0, bal_debit=0, bal_credit=0)
        for a in self.list_accounts():
            deb, cred = sums.get(a["code"], (0, 0))
            if not deb and not cred:
                continue
            diff = deb - cred
            row = dict(code=a["code"], name=a["name"], type=a["type"],
                       debit=from_cents(deb), credit=from_cents(cred),
                       bal_debit=from_cents(max(diff, 0)), bal_credit=from_cents(max(-diff, 0)))
            rows.append(row)
            tot["debit"] += deb
            tot["credit"] += cred
            tot["bal_debit"] += max(diff, 0)
            tot["bal_credit"] += max(-diff, 0)
        return {"rows": rows, "totals": {k: from_cents(v) for k, v in tot.items()}}

    def income_statement(self, d1, d2):
        sums = self._sums(d1, d2)
        rev, exp = [], []
        for a in self.list_accounts():
            deb, cred = sums.get(a["code"], (0, 0))
            if a["type"] == "revenue" and (deb or cred):
                rev.append((a["code"], a["name"], from_cents(cred - deb)))
            elif a["type"] == "expense" and (deb or cred):
                exp.append((a["code"], a["name"], from_cents(deb - cred)))
        tr = sum((x[2] for x in rev), Decimal(0))
        te = sum((x[2] for x in exp), Decimal(0))
        return {"revenues": rev, "expenses": exp, "total_revenue": tr,
                "total_expense": te, "profit": tr - te}

    def balance_sheet(self, as_of):
        sums = self._sums(None, as_of)
        assets, liab, equity = [], [], []
        res = 0
        for a in self.list_accounts():
            deb, cred = sums.get(a["code"], (0, 0))
            if a["type"] == "asset" and (deb or cred):
                assets.append((a["code"], a["name"], from_cents(deb - cred)))
            elif a["type"] == "liability" and (deb or cred):
                liab.append((a["code"], a["name"], from_cents(cred - deb)))
            elif a["type"] == "equity" and (deb or cred):
                equity.append((a["code"], a["name"], from_cents(cred - deb)))
            elif a["type"] == "revenue":
                res += cred - deb
            elif a["type"] == "expense":
                res -= deb - cred
        result = from_cents(res)
        ta = sum((x[2] for x in assets), Decimal(0))
        tl = sum((x[2] for x in liab), Decimal(0))
        te = sum((x[2] for x in equity), Decimal(0)) + result
        return {"assets": assets, "liabilities": liab, "equity": equity, "result": result,
                "total_assets": ta, "total_liabilities": tl, "total_equity": te,
                "difference": ta - tl - te}

    def vat_report(self, d1, d2):
        s = self._sums(d1, d2)
        d240, k240 = s.get("240", (0, 0))
        d130, k130 = s.get("130", (0, 0))
        out_vat = from_cents(k240 - d240)
        in_vat = from_cents(d130 - k130)
        by_rate = []
        sql = ("SELECT it.vat_rate r, SUM(it.net) n, SUM(it.vat) v FROM invoice_items it "
               "JOIN invoices i ON i.id=it.invoice_id WHERE i.status!='canceled' "
               "AND i.date>=? AND i.date<=? GROUP BY it.vat_rate ORDER BY CAST(it.vat_rate AS REAL) DESC")
        for r in self.db.execute(sql, (d1, d2)):
            by_rate.append((r["r"], from_cents(r["n"]), from_cents(r["v"])))
        return {"output_vat": out_vat, "input_vat": in_vat, "payable": out_vat - in_vat,
                "sales_by_rate": by_rate}

    def ledger(self, code, d1=None, d2=None):
        acc = self.get_account(code)
        opening = 0
        if d1:
            opening = self.db.execute(
                "SELECT COALESCE(SUM(l.debit-l.credit),0) FROM journal_lines l "
                "JOIN journal_entries e ON e.id=l.entry_id WHERE l.account_code=? AND e.date<?",
                (code, d1)).fetchone()[0]
        sql = ("SELECT e.date,e.description,e.ref,l.debit,l.credit FROM journal_lines l "
               "JOIN journal_entries e ON e.id=l.entry_id WHERE l.account_code=?")
        p = [code]
        if d1:
            sql += " AND e.date>=?"
            p.append(d1)
        if d2:
            sql += " AND e.date<=?"
            p.append(d2)
        sql += " ORDER BY e.date, e.id, l.id"
        running, rows = opening, []
        for r in self.db.execute(sql, p):
            running += r["debit"] - r["credit"]
            rows.append(dict(date=r["date"], description=r["description"], ref=r["ref"],
                             debit=from_cents(r["debit"]), credit=from_cents(r["credit"]),
                             balance=from_cents(running)))
        return {"account": acc, "opening": from_cents(opening), "rows": rows,
                "closing": from_cents(running)}

    # ---------- PDF ----------
    def invoice_pdf(self, iid, path):
        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.lib import colors
            from reportlab.lib.units import mm
            from reportlab.lib.styles import ParagraphStyle
            from reportlab.lib.enums import TA_RIGHT
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer
        except ImportError:
            raise BooksError("Недостасува пакетот 'reportlab'. Инсталирајте го со: pip install reportlab")
        font, bold = _register_fonts()
        inv, items = self.get_invoice(iid)
        cust = self.get_customer(inv["customer_id"])
        st = self.get_settings()
        cur = st.get("currency", "МКД")

        def P(text, size=9, b=False, align=None, color=colors.black):
            style = ParagraphStyle("x", fontName=bold if b else font, fontSize=size,
                                   leading=size + 3, textColor=color, alignment=align or 0)
            return Paragraph(escape(str(text)).replace("\n", "<br/>"), style)

        R = TA_RIGHT
        story = []
        company = [P(st.get("company_name") or "(внесете име на фирма во Поставки)", 12, True)]
        if st.get("address"):
            company.append(P(st["address"]))
        if st.get("tax_id"):
            company.append(P(f"ЕДБ: {st['tax_id']}"))
        title = [P(f"ФАКТУРА бр. {inv['number']}", 14, True, R),
                 P(f"Датум: {show_date(inv['date'])}", 9, False, R),
                 P(f"Рок на плаќање: {show_date(inv['due_date'])}", 9, False, R)]
        if inv["status"] == "canceled":
            title.append(P("СТОРНИРАНА", 11, True, R, colors.red))
        head = Table([[company, title]], colWidths=[90 * mm, 87 * mm])
        head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story += [head, Spacer(1, 8 * mm)]

        buyer = [P("Купувач", 8, False, None, colors.grey), P(cust["name"], 11, True)]
        if cust["address"]:
            buyer.append(P(cust["address"]))
        if cust["tax_id"]:
            buyer.append(P(f"ЕДБ: {cust['tax_id']}"))
        bt = Table([[buyer]], colWidths=[90 * mm])
        bt.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.grey),
                                ("LEFTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 5),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
        story += [bt, Spacer(1, 6 * mm)]

        hdr = ["Бр.", "Опис", "Кол.", "Цена", "ДДВ %", "Основица", "ДДВ", "Вкупно"]
        data = [[P(h, 8, True, R if i > 1 else None) for i, h in enumerate(hdr)]]
        for n, it in enumerate(items, 1):
            data.append([P(n, 8), P(it["description"], 8),
                         P(format(it["qty"].normalize(), "f"), 8, False, R),
                         P(fmt(it["unit_price"]), 8, False, R),
                         P(format(it["vat_rate"].normalize(), "f"), 8, False, R),
                         P(fmt(it["net"]), 8, False, R), P(fmt(it["vat"]), 8, False, R),
                         P(fmt(it["net"] + it["vat"]), 8, False, R)])
        it_t = Table(data, colWidths=[11 * mm, 54 * mm, 13 * mm, 21 * mm, 15 * mm, 22 * mm, 19 * mm, 22 * mm],
                     repeatRows=1)
        it_t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                                  ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
                                  ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
        story += [it_t, Spacer(1, 5 * mm)]

        by_rate = {}
        for it in items:
            k = format(it["vat_rate"].normalize(), "f")
            n, v = by_rate.get(k, (Decimal(0), Decimal(0)))
            by_rate[k] = (n + it["net"], v + it["vat"])
        rate_rows = [[P("Стапка ДДВ", 8, True), P("Основица", 8, True, R), P("ДДВ", 8, True, R)]]
        for k in sorted(by_rate, key=lambda x: -float(x)):
            rate_rows.append([P(f"{k}%", 8), P(fmt(by_rate[k][0]), 8, False, R), P(fmt(by_rate[k][1]), 8, False, R)])
        rt = Table(rate_rows, colWidths=[22 * mm, 25 * mm, 22 * mm])
        rt.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.25, colors.grey)]))
        tot = Table([[P("Основица:", 9), P(f"{fmt(inv['net'])} {cur}", 9, False, R)],
                     [P("ДДВ:", 9), P(f"{fmt(inv['vat'])} {cur}", 9, False, R)],
                     [P("ВКУПНО:", 10, True), P(f"{fmt(inv['total'])} {cur}", 10, True, R)]],
                    colWidths=[45 * mm, 38 * mm])
        tot.setStyle(TableStyle([("LINEABOVE", (0, 2), (-1, 2), 0.75, colors.black)]))
        summary = Table([[rt, tot]], colWidths=[90 * mm, 87 * mm])
        summary.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story += [summary, Spacer(1, 8 * mm)]

        pay = []
        if st.get("bank_account"):
            pay.append(P(f"Жиро-сметка: {st['bank_account']}" +
                         (f" ({st['bank_name']})" if st.get("bank_name") else ""), 9))
        pay.append(P(f"Начин на плаќање: уплата на жиро-сметка, рок {show_date(inv['due_date'])}", 9))
        if inv["notes"]:
            pay += [Spacer(1, 3 * mm), P(inv["notes"], 9)]
        story += pay + [Spacer(1, 20 * mm)]
        sig = Table([[P("Фактурирал: ______________", 9), P("Примил: ______________", 9, False, R)]],
                    colWidths=[88 * mm, 89 * mm])
        story.append(sig)

        doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=15 * mm, rightMargin=18 * mm,
                                topMargin=15 * mm, bottomMargin=15 * mm,
                                title=f"Фактура {inv['number']}")
        doc.build(story)
        return path


_FONT_PAIRS = [
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("C:\\Windows\\Fonts\\arial.ttf", "C:\\Windows\\Fonts\\arialbd.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
     "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
]
_fonts = None


def _register_fonts():
    """Наоѓа фонт со кирилица. Може да ставите DejaVuSans.ttf и DejaVuSans-Bold.ttf до програмата."""
    global _fonts
    if _fonts:
        return _fonts
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    here = os.path.dirname(os.path.abspath(__file__))
    pairs = [(os.path.join(here, "DejaVuSans.ttf"), os.path.join(here, "DejaVuSans-Bold.ttf"))] + _FONT_PAIRS
    for reg, bld in pairs:
        if os.path.exists(reg) and os.path.exists(bld):
            pdfmetrics.registerFont(TTFont("MK", reg))
            pdfmetrics.registerFont(TTFont("MK-Bold", bld))
            _fonts = ("MK", "MK-Bold")
            return _fonts
    raise BooksError("Не е пронајден фонт со кирилица за PDF. Ставете ги датотеките "
                     "DejaVuSans.ttf и DejaVuSans-Bold.ttf во папката на програмата.")
