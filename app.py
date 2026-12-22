"""Сметководство - десктоп програма за мала фирма (tkinter + SQLite).

Стартување:  python app.py
Податоците се во датотеката  smetkovodstvo.db  (во домашната папка на корисникот).
"""
import os
import sys
import shutil
import subprocess
import tkinter as tk
from datetime import date, timedelta
from decimal import Decimal
from tkinter import ttk, messagebox, filedialog, simpledialog

from efaktura import Client, EFakturaError, Signer, DEFAULT_BASE_URL, sync_incoming
from core import (Books, BooksError, TYPES, VAT_RATES, STATUS_LABELS, D, fmt, parse_date,
                  show_date, from_cents)

DB_PATH = os.environ.get("SMETKOVODSTVO_DB") or os.path.join(os.path.expanduser("~"), "smetkovodstvo.db")
APP_TITLE = "Сметководство"


def today_s():
    return date.today().strftime("%d.%m.%Y")


def guard(fn):
    """Ги прикажува BooksError како порака наместо да падне програмата."""
    def wrapper(self, *a, **kw):
        try:
            return fn(self, *a, **kw)
        except (BooksError, EFakturaError) as e:
            messagebox.showwarning(APP_TITLE, str(e), parent=self.winfo_toplevel())
        except Exception as e:  # неочекувана грешка
            messagebox.showerror(APP_TITLE, f"Неочекувана грешка:\n{e}", parent=self.winfo_toplevel())
    return wrapper


def make_tree(parent, columns, height=14):
    """columns = [(id, наслов, ширина, поравнување)]"""
    frame = ttk.Frame(parent)
    tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", height=height,
                        selectmode="browse")
    for cid, title, width, anchor in columns:
        tree.heading(cid, text=title)
        tree.column(cid, width=width, anchor=anchor, stretch=True)
    sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    tree.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")
    return frame, tree


def clear(tree):
    tree.delete(*tree.get_children())


def open_file(path):
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


class Dialog(tk.Toplevel):
    def __init__(self, master, title):
        super().__init__(master)
        self.title(title)
        self.transient(master.winfo_toplevel())
        self.resizable(False, False)
        self.result = None

    def show(self):
        self.update_idletasks()
        self.grab_set()
        self.bind("<Escape>", lambda e: self.destroy())
        self.wait_window(self)
        return self.result


# ------------------------------------------------------------------ клиенти
class CustomerDialog(Dialog):
    def __init__(self, master, books, cust=None):
        super().__init__(master, "Клиент")
        self.b, self.cust = books, cust
        f = ttk.Frame(self, padding=12)
        f.pack()
        self.vars = {}
        for i, (k, label) in enumerate([("name", "Назив *"), ("tax_id", "ЕДБ"),
                                        ("address", "Адреса"), ("phone", "Телефон")]):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            v = tk.StringVar(value=(cust or {}).get(k, ""))
            ttk.Entry(f, textvariable=v, width=40).grid(row=i, column=1, pady=3, padx=(8, 0))
            self.vars[k] = v
        bar = ttk.Frame(f)
        bar.grid(row=5, column=0, columnspan=2, pady=(10, 0), sticky="e")
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Зачувај", command=self.save).pack(side="right")

    @guard
    def save(self):
        v = {k: x.get() for k, x in self.vars.items()}
        self.result = self.b.save_customer(v["name"], v["tax_id"], v["address"], v["phone"],
                                           (self.cust or {}).get("id"))
        self.destroy()


class CustomersTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="Нов клиент", command=self.add).pack(side="left")
        ttk.Button(bar, text="Уреди", command=self.edit).pack(side="left", padx=6)
        ttk.Button(bar, text="Избриши", command=self.delete).pack(side="left")
        f, self.tree = make_tree(self, [("name", "Назив", 260, "w"), ("tax_id", "ЕДБ", 130, "w"),
                                        ("address", "Адреса", 260, "w"), ("phone", "Телефон", 110, "w")])
        f.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.edit())

    def refresh(self):
        clear(self.tree)
        for c in self.app.books.list_customers():
            self.tree.insert("", "end", iid=str(c["id"]),
                             values=(c["name"], c["tax_id"], c["address"], c["phone"]))

    def selected(self):
        s = self.tree.selection()
        return int(s[0]) if s else None

    @guard
    def add(self):
        if CustomerDialog(self, self.app.books).show():
            self.app.refresh_all()

    @guard
    def edit(self):
        cid = self.selected()
        if cid and CustomerDialog(self, self.app.books, self.app.books.get_customer(cid)).show():
            self.app.refresh_all()

    @guard
    def delete(self):
        cid = self.selected()
        if cid and messagebox.askyesno(APP_TITLE, "Да се избрише избраниот клиент?", parent=self):
            self.app.books.delete_customer(cid)
            self.app.refresh_all()


# ------------------------------------------------------------------ фактури
class InvoiceDialog(Dialog):
    def __init__(self, master, books):
        super().__init__(master, "Нова фактура")
        self.b = books
        self.items = []
        self.customers = books.list_customers()
        if not self.customers:
            messagebox.showinfo(APP_TITLE, "Прво додадете клиент во табот „Клиенти“.", parent=master)
            self.after(0, self.destroy)
            return
        st = books.get_settings()
        days = int(st.get("payment_days") or 15)
        self.revs = [a for a in books.list_accounts("revenue")]

        f = ttk.Frame(self, padding=12)
        f.pack(fill="both")
        r = 0
        ttk.Label(f, text="Клиент").grid(row=r, column=0, sticky="w")
        self.cust = ttk.Combobox(f, state="readonly", width=38,
                                 values=[c["name"] for c in self.customers])
        self.cust.current(0)
        self.cust.grid(row=r, column=1, columnspan=3, sticky="w", pady=3)
        r += 1
        ttk.Label(f, text="Датум").grid(row=r, column=0, sticky="w")
        self.d1 = tk.StringVar(value=today_s())
        ttk.Entry(f, textvariable=self.d1, width=14).grid(row=r, column=1, sticky="w", pady=3)
        ttk.Label(f, text="Рок на плаќање").grid(row=r, column=2, sticky="e", padx=(10, 4))
        self.d2 = tk.StringVar(value=(date.today() + timedelta(days=days)).strftime("%d.%m.%Y"))
        ttk.Entry(f, textvariable=self.d2, width=14).grid(row=r, column=3, sticky="w")
        r += 1
        ttk.Label(f, text="Сметка за приход").grid(row=r, column=0, sticky="w")
        self.rev = ttk.Combobox(f, state="readonly", width=38,
                                values=[f"{a['code']} - {a['name']}" for a in self.revs])
        default = next((i for i, a in enumerate(self.revs) if a["code"] == "610"), 0)
        self.rev.current(default)
        self.rev.grid(row=r, column=1, columnspan=3, sticky="w", pady=3)
        r += 1

        box = ttk.LabelFrame(f, text="Ставки", padding=6)
        box.grid(row=r, column=0, columnspan=4, sticky="ew", pady=8)
        add = ttk.Frame(box)
        add.pack(fill="x")
        self.desc, self.qty, self.price = tk.StringVar(), tk.StringVar(value="1"), tk.StringVar()
        self.rate = tk.StringVar(value="18")
        ttk.Label(add, text="Опис").grid(row=0, column=0, sticky="w")
        ttk.Label(add, text="Кол.").grid(row=0, column=1, sticky="w")
        ttk.Label(add, text="Цена (без ДДВ)").grid(row=0, column=2, sticky="w")
        ttk.Label(add, text="ДДВ %").grid(row=0, column=3, sticky="w")
        ttk.Entry(add, textvariable=self.desc, width=34).grid(row=1, column=0, padx=(0, 4))
        ttk.Entry(add, textvariable=self.qty, width=7).grid(row=1, column=1, padx=4)
        ttk.Entry(add, textvariable=self.price, width=14).grid(row=1, column=2, padx=4)
        ttk.Combobox(add, textvariable=self.rate, values=[str(int(x)) for x in VAT_RATES],
                     width=5, state="readonly").grid(row=1, column=3, padx=4)
        ttk.Button(add, text="Додади", command=self.add_item).grid(row=1, column=4, padx=4)
        tf, self.tree = make_tree(box, [("d", "Опис", 250, "w"), ("q", "Кол.", 50, "e"),
                                        ("p", "Цена", 90, "e"), ("r", "ДДВ%", 50, "e"),
                                        ("n", "Основица", 90, "e"), ("v", "ДДВ", 80, "e"),
                                        ("t", "Вкупно", 90, "e")], height=6)
        tf.pack(fill="x", pady=(6, 0))
        ttk.Button(box, text="Отстрани ставка", command=self.remove_item).pack(anchor="w", pady=(4, 0))
        r += 1
        ttk.Label(f, text="Напомена").grid(row=r, column=0, sticky="w")
        self.notes = tk.StringVar()
        ttk.Entry(f, textvariable=self.notes, width=60).grid(row=r, column=1, columnspan=3, sticky="w", pady=3)
        r += 1
        self.total_lbl = ttk.Label(f, text="", font=("TkDefaultFont", 11, "bold"))
        self.total_lbl.grid(row=r, column=0, columnspan=4, sticky="e", pady=(6, 0))
        r += 1
        bar = ttk.Frame(f)
        bar.grid(row=r, column=0, columnspan=4, sticky="e", pady=(8, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Издади фактура", command=self.save).pack(side="right")
        self.update_total()

    @guard
    def add_item(self):
        desc = self.desc.get().strip()
        if not desc:
            raise BooksError("Внесете опис на ставката.")
        qty, price = D(self.qty.get()), D(self.price.get())
        if qty <= 0:
            raise BooksError("Количината мора да биде поголема од 0.")
        self.items.append({"description": desc, "qty": qty, "unit_price": price, "vat_rate": self.rate.get()})
        self.desc.set("")
        self.qty.set("1")
        self.price.set("")
        self.redraw()

    def remove_item(self):
        s = self.tree.selection()
        if s:
            del self.items[int(s[0])]
            self.redraw()

    def calc(self, it):
        net = (D(it["qty"]) * D(it["unit_price"])).quantize(Decimal("0.01"))
        vat = (net * D(it["vat_rate"]) / 100).quantize(Decimal("0.01"))
        return net, vat

    def redraw(self):
        clear(self.tree)
        for i, it in enumerate(self.items):
            n, v = self.calc(it)
            self.tree.insert("", "end", iid=str(i), values=(
                it["description"], it["qty"], fmt(it["unit_price"]), it["vat_rate"], fmt(n), fmt(v), fmt(n + v)))
        self.update_total()

    def update_total(self):
        n = v = Decimal(0)
        for it in self.items:
            a, b = self.calc(it)
            n += a
            v += b
        self.total_lbl.config(text=f"Основица {fmt(n)}   ДДВ {fmt(v)}   ВКУПНО {fmt(n + v)}")

    @guard
    def save(self):
        cust = self.customers[self.cust.current()]
        rev = self.revs[self.rev.current()]["code"]
        iid = self.b.create_invoice(cust["id"], parse_date(self.d1.get()), parse_date(self.d2.get()),
                                    self.items, rev, self.notes.get())
        self.result = iid
        self.destroy()


class PayDialog(Dialog):
    def __init__(self, master, books, inv):
        super().__init__(master, f"Наплата на фактура {inv['number']}")
        f = ttk.Frame(self, padding=12)
        f.pack()
        ttk.Label(f, text=f"Износ: {fmt(inv['total'])}").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="Датум на наплата").grid(row=1, column=0, sticky="w", pady=4)
        self.d = tk.StringVar(value=today_s())
        ttk.Entry(f, textvariable=self.d, width=14).grid(row=1, column=1, padx=6)
        ttk.Label(f, text="Влез на").grid(row=2, column=0, sticky="w")
        self.acc = ttk.Combobox(f, state="readonly", width=22, values=["100 - Жиро-сметка", "102 - Благајна"])
        self.acc.current(0)
        self.acc.grid(row=2, column=1, padx=6)
        bar = ttk.Frame(f)
        bar.grid(row=3, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Потврди", command=self.ok).pack(side="right")
        self.b, self.inv = books, inv

    @guard
    def ok(self):
        self.b.mark_paid(self.inv["id"], parse_date(self.d.get()), self.acc.get()[:3])
        self.result = True
        self.destroy()


class InvoicesTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="Нова фактура", command=self.new).pack(side="left")
        ttk.Button(bar, text="PDF / печати", command=self.pdf).pack(side="left", padx=6)
        ttk.Button(bar, text="Означи како платена", command=self.pay).pack(side="left")
        ttk.Button(bar, text="Сторнирај", command=self.cancel).pack(side="left", padx=6)
        self.filter = ttk.Combobox(bar, state="readonly", width=14,
                                   values=["Сите", "Неплатени", "Платени", "Сторнирани"])
        self.filter.current(0)
        self.filter.pack(side="right")
        self.filter.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        ttk.Label(bar, text="Прикажи:").pack(side="right", padx=4)
        f, self.tree = make_tree(self, [("num", "Број", 90, "w"), ("date", "Датум", 90, "w"),
                                        ("due", "Рок", 90, "w"), ("cust", "Клиент", 240, "w"),
                                        ("net", "Основица", 100, "e"), ("vat", "ДДВ", 90, "e"),
                                        ("total", "Вкупно", 110, "e"), ("st", "Статус", 100, "w")])
        f.pack(fill="both", expand=True)
        self.tree.tag_configure("overdue", foreground="#b00020")
        self.tree.tag_configure("canceled", foreground="#888888")
        self.tree.bind("<Double-1>", lambda e: self.pdf())
        self.sum = ttk.Label(self, text="")
        self.sum.pack(anchor="e", pady=(6, 0))

    def refresh(self):
        status = {1: "open", 2: "paid", 3: "canceled"}.get(self.filter.current())
        clear(self.tree)
        iso_today = date.today().isoformat()
        open_total = Decimal(0)
        for i in self.app.books.list_invoices(status):
            tag = ""
            label = STATUS_LABELS[i["status"]]
            if i["status"] == "open":
                open_total += i["total"]
                if i["due_date"] < iso_today:
                    tag, label = "overdue", "Задоцнета"
            elif i["status"] == "canceled":
                tag = "canceled"
            self.tree.insert("", "end", iid=str(i["id"]), tags=(tag,), values=(
                i["number"], show_date(i["date"]), show_date(i["due_date"]), i["customer"],
                fmt(i["net"]), fmt(i["vat"]), fmt(i["total"]), label))
        self.sum.config(text=f"Неплатени фактури вкупно: {fmt(open_total)}")

    def selected(self):
        s = self.tree.selection()
        if not s:
            messagebox.showinfo(APP_TITLE, "Изберете фактура од листата.", parent=self)
            return None
        return int(s[0])

    @guard
    def new(self):
        iid = InvoiceDialog(self, self.app.books).show()
        self.app.refresh_all()
        if iid and messagebox.askyesno(APP_TITLE, "Фактурата е издадена. Да се создаде PDF?", parent=self):
            self.make_pdf(iid)

    @guard
    def pdf(self):
        iid = self.selected()
        if iid:
            self.make_pdf(iid)

    def make_pdf(self, iid):
        inv, _ = self.app.books.get_invoice(iid)
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".pdf",
                                            initialfile=f"Faktura-{inv['number']}.pdf",
                                            filetypes=[("PDF", "*.pdf")])
        if path:
            self.app.books.invoice_pdf(iid, path)
            open_file(path)

    @guard
    def pay(self):
        iid = self.selected()
        if iid:
            inv, _ = self.app.books.get_invoice(iid)
            if inv["status"] != "open":
                raise BooksError("Само неплатена фактура може да се означи како платена.")
            if PayDialog(self, self.app.books, inv).show():
                self.app.refresh_all()

    @guard
    def cancel(self):
        iid = self.selected()
        if iid and messagebox.askyesno(
                APP_TITLE, "Фактурата ќе се сторнира со спротивно книжење (не се брише). Продолжи?", parent=self):
            self.app.books.cancel_invoice(iid, date.today().isoformat())
            self.app.refresh_all()


# ------------------------------------------------------------------ трошоци
class ExpenseDialog(Dialog):
    def __init__(self, master, books):
        super().__init__(master, "Нов трошок (влезна фактура)")
        self.b = books
        self.accs = books.list_accounts("expense")
        f = ttk.Frame(self, padding=12)
        f.pack()
        self.v = {k: tk.StringVar() for k in ("date", "supplier", "doc", "desc", "net")}
        self.v["date"].set(today_s())
        self.rate = tk.StringVar(value="18")
        rows = [("Датум", "date"), ("Добавувач", "supplier"), ("Број на документ", "doc"),
                ("Опис *", "desc"), ("Износ без ДДВ *", "net")]
        for i, (label, k) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            ttk.Entry(f, textvariable=self.v[k], width=36).grid(row=i, column=1, padx=(8, 0))
        ttk.Label(f, text="ДДВ %").grid(row=5, column=0, sticky="w", pady=3)
        ttk.Combobox(f, textvariable=self.rate, values=[str(int(x)) for x in VAT_RATES], state="readonly",
                     width=8).grid(row=5, column=1, sticky="w", padx=(8, 0))
        ttk.Label(f, text="Вид на трошок").grid(row=6, column=0, sticky="w", pady=3)
        self.acc = ttk.Combobox(f, state="readonly", width=34,
                                values=[f"{a['code']} - {a['name']}" for a in self.accs])
        self.acc.current(0)
        self.acc.grid(row=6, column=1, padx=(8, 0))
        ttk.Label(f, text="Плаќање").grid(row=7, column=0, sticky="w", pady=3)
        self.pay = ttk.Combobox(f, state="readonly", width=34,
                                values=["100 - Платено преку жиро-сметка", "102 - Платено од благајна",
                                        "220 - Неплатено (обврска кон добавувач)"])
        self.pay.current(0)
        self.pay.grid(row=7, column=1, padx=(8, 0))
        bar = ttk.Frame(f)
        bar.grid(row=8, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Зачувај", command=self.save).pack(side="right")

    @guard
    def save(self):
        v = {k: x.get() for k, x in self.v.items()}
        self.b.add_expense(parse_date(v["date"]), v["supplier"], v["doc"], v["desc"],
                           self.accs[self.acc.current()]["code"], D(v["net"]), self.rate.get(),
                           self.pay.get()[:3])
        self.result = True
        self.destroy()


class ExpensesTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="Нов трошок", command=self.add).pack(side="left")
        ttk.Button(bar, text="Избриши", command=self.delete).pack(side="left", padx=6)
        f, self.tree = make_tree(self, [("date", "Датум", 90, "w"), ("ref", "Документ", 100, "w"),
                                        ("desc", "Опис", 340, "w"), ("net", "Основица", 100, "e"),
                                        ("vat", "ДДВ", 90, "e"), ("total", "Вкупно", 110, "e")])
        f.pack(fill="both", expand=True)

    def refresh(self):
        clear(self.tree)
        for e in self.app.books.list_expenses():
            self.tree.insert("", "end", iid=str(e["id"]), values=(
                show_date(e["date"]), e["ref"], e["description"], fmt(e["net"]), fmt(e["vat"]), fmt(e["total"])))

    @guard
    def add(self):
        if ExpenseDialog(self, self.app.books).show():
            self.app.refresh_all()

    @guard
    def delete(self):
        s = self.tree.selection()
        if not s:
            return
        if messagebox.askyesno(APP_TITLE, "Да се избрише трошокот и неговото книжење?", parent=self):
            self.app.books.delete_expense(int(s[0]))
            self.app.refresh_all()


# ------------------------------------------------------------------ дневник
class EntryDialog(Dialog):
    def __init__(self, master, books):
        super().__init__(master, "Нов налог за книжење")
        self.b = books
        self.accs = books.list_accounts()
        self.names = [f"{a['code']} - {a['name']}" for a in self.accs]
        self.lines = []
        f = ttk.Frame(self, padding=12)
        f.pack()
        ttk.Label(f, text="Датум").grid(row=0, column=0, sticky="w")
        self.date = tk.StringVar(value=today_s())
        ttk.Entry(f, textvariable=self.date, width=14).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Опис *").grid(row=1, column=0, sticky="w", pady=3)
        self.desc = tk.StringVar()
        ttk.Entry(f, textvariable=self.desc, width=56).grid(row=1, column=1, columnspan=3, sticky="w", padx=6)
        add = ttk.Frame(f)
        add.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.acc = ttk.Combobox(add, state="readonly", values=self.names, width=36)
        self.acc.current(0)
        self.acc.pack(side="left")
        self.deb, self.cred = tk.StringVar(), tk.StringVar()
        ttk.Label(add, text="Должи").pack(side="left", padx=(8, 2))
        ttk.Entry(add, textvariable=self.deb, width=11).pack(side="left")
        ttk.Label(add, text="Побарува").pack(side="left", padx=(8, 2))
        ttk.Entry(add, textvariable=self.cred, width=11).pack(side="left")
        ttk.Button(add, text="Додади", command=self.add_line).pack(side="left", padx=8)
        tf, self.tree = make_tree(f, [("a", "Сметка", 280, "w"), ("d", "Должи", 100, "e"),
                                      ("k", "Побарува", 100, "e")], height=6)
        tf.grid(row=3, column=0, columnspan=4, pady=6, sticky="ew")
        ttk.Button(f, text="Отстрани ставка", command=self.remove_line).grid(row=4, column=0, columnspan=2, sticky="w")
        self.sum = ttk.Label(f, text="")
        self.sum.grid(row=4, column=2, columnspan=2, sticky="e")
        bar = ttk.Frame(f)
        bar.grid(row=5, column=0, columnspan=4, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Книжи", command=self.save).pack(side="right")

    @guard
    def add_line(self):
        d, k = D(self.deb.get()), D(self.cred.get())
        if (d > 0) == (k > 0):
            raise BooksError("Внесете износ само во едно поле: Должи ИЛИ Побарува.")
        self.lines.append((self.accs[self.acc.current()]["code"], d, k))
        self.deb.set("")
        self.cred.set("")
        self.redraw()

    def remove_line(self):
        s = self.tree.selection()
        if s:
            del self.lines[int(s[0])]
            self.redraw()

    def redraw(self):
        clear(self.tree)
        td = tk_ = Decimal(0)
        for i, (c, d, k) in enumerate(self.lines):
            name = next(a["name"] for a in self.accs if a["code"] == c)
            self.tree.insert("", "end", iid=str(i), values=(f"{c} - {name}", fmt(d) if d else "", fmt(k) if k else ""))
            td += d
            tk_ += k
        self.sum.config(text=f"Должи {fmt(td)}  Побарува {fmt(tk_)}  " +
                        ("✓ балансирано" if td == tk_ and td > 0 else f"разлика {fmt(td - tk_)}"))

    @guard
    def save(self):
        self.b.post_entry(parse_date(self.date.get()), self.desc.get(), self.lines)
        self.result = True
        self.destroy()


def period_bar(parent, on_change, start=None):
    bar = ttk.Frame(parent)
    ttk.Label(bar, text="Од").pack(side="left")
    d1 = tk.StringVar(value=start or date(date.today().year, 1, 1).strftime("%d.%m.%Y"))
    d2 = tk.StringVar(value=date(date.today().year, 12, 31).strftime("%d.%m.%Y"))
    ttk.Entry(bar, textvariable=d1, width=12).pack(side="left", padx=4)
    ttk.Label(bar, text="до").pack(side="left")
    ttk.Entry(bar, textvariable=d2, width=12).pack(side="left", padx=4)
    ttk.Button(bar, text="Прикажи", command=on_change).pack(side="left", padx=6)
    return bar, d1, d2


class JournalTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="Нов налог", command=self.add).pack(side="left")
        ttk.Button(bar, text="Избриши рачен налог", command=self.delete).pack(side="left", padx=6)
        pb, self.d1, self.d2 = period_bar(bar, self.refresh)
        pb.pack(side="right")
        f, self.tree = make_tree(self, [("date", "Датум", 90, "w"), ("desc", "Опис", 300, "w"),
                                        ("acc", "Сметка", 240, "w"), ("d", "Должи", 100, "e"),
                                        ("k", "Побарува", 100, "e")], height=18)
        f.pack(fill="both", expand=True)

    @guard
    def refresh(self):
        clear(self.tree)
        d1, d2 = parse_date(self.d1.get()), parse_date(self.d2.get())
        last = None
        for r in self.app.books.journal(d1, d2):
            first = r["eid"] != last
            last = r["eid"]
            self.tree.insert("", "end", iid=f"{r['eid']}_{self.tree.get_children().__len__()}", values=(
                show_date(r["date"]) if first else "", r["description"] if first else "",
                f"{r['account_code']} - {r['aname']}",
                fmt(r["debit"]) if r["debit"] else "", fmt(r["credit"]) if r["credit"] else ""),
                tags=(str(r["eid"]),))

    @guard
    def add(self):
        if EntryDialog(self, self.app.books).show():
            self.app.refresh_all()

    @guard
    def delete(self):
        s = self.tree.selection()
        if not s:
            return
        eid = int(s[0].split("_")[0])
        if messagebox.askyesno(APP_TITLE, "Да се избрише налогот?", parent=self):
            self.app.books.delete_manual_entry(eid)
            self.app.refresh_all()


# ------------------------------------------------------------------ конта
class AccountsTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        self.code, self.name = tk.StringVar(), tk.StringVar()
        ttk.Label(bar, text="Шифра").pack(side="left")
        ttk.Entry(bar, textvariable=self.code, width=8).pack(side="left", padx=4)
        ttk.Label(bar, text="Назив").pack(side="left")
        ttk.Entry(bar, textvariable=self.name, width=30).pack(side="left", padx=4)
        self.type = ttk.Combobox(bar, state="readonly", values=list(TYPES.values()), width=11)
        self.type.current(0)
        self.type.pack(side="left", padx=4)
        ttk.Button(bar, text="Додади сметка", command=self.add).pack(side="left", padx=4)
        f, self.tree = make_tree(self, [("code", "Шифра", 80, "w"), ("name", "Назив", 320, "w"),
                                        ("type", "Тип", 110, "w"), ("bal", "Салдо (должи-побарува)", 150, "e")],
                                 height=18)
        f.pack(fill="both", expand=True)

    def refresh(self):
        clear(self.tree)
        bal = self.app.books.account_balances()
        for a in self.app.books.list_accounts():
            b = bal.get(a["code"], Decimal(0))
            self.tree.insert("", "end", values=(a["code"], a["name"], TYPES[a["type"]], fmt(b) if b else ""))

    @guard
    def add(self):
        t = list(TYPES)[self.type.current()]
        self.app.books.add_account(self.code.get(), self.name.get(), t)
        self.code.set("")
        self.name.set("")
        self.app.refresh_all()


# ------------------------------------------------------------------ извештаи
class ReportsTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        self.kind = ttk.Combobox(bar, state="readonly", width=26, values=[
            "Бруто биланс", "Биланс на успех", "Биланс на состојба", "Пресметка на ДДВ", "Главна книга (по сметка)"])
        self.kind.current(0)
        self.kind.pack(side="left")
        self.kind.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        self.acc = ttk.Combobox(bar, state="readonly", width=30)
        pb, self.d1, self.d2 = period_bar(bar, self.refresh)
        pb.pack(side="right")
        ttk.Button(bar, text="Извези CSV", command=self.export).pack(side="right", padx=6)
        self.text = tk.Text(self, font=("Courier New" if sys.platform.startswith("win") else "monospace", 10),
                            wrap="none", state="disabled", height=24)
        sb = ttk.Scrollbar(self, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(fill="both", expand=True)
        self.rows_csv = []

    def refresh(self):
        if self.kind.current() == 4:
            if not self.acc.winfo_ismapped():
                self.acc.pack(side="left", padx=6)
            codes = [f"{a['code']} - {a['name']}" for a in self.app.books.list_accounts()]
            if list(self.acc["values"]) != codes:
                self.acc["values"] = codes
                self.acc.current(0)
            self.acc.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        else:
            self.acc.pack_forget()
        self.render()

    @guard
    def render(self):
        b = self.app.books
        d1, d2 = parse_date(self.d1.get()), parse_date(self.d2.get())
        k = self.kind.current()
        L, csv = [], []

        def line(cols, widths, right=()):
            L.append("  ".join((c.rjust(w) if i in right else c.ljust(w))[:max(w, len(c)) if i in right else w]
                               for i, (c, w) in enumerate(zip(cols, widths))))
            csv.append(cols)

        if k == 0:
            tb = b.trial_balance(d1, d2)
            L.append(f"БРУТО БИЛАНС  {show_date(d1)} - {show_date(d2)}\n")
            w = [6, 36, 14, 14, 14, 14]
            line(["Шифра", "Сметка", "Должи", "Побарува", "Салдо Д", "Салдо П"], w, (2, 3, 4, 5))
            L.append("-" * 104)
            for r in tb["rows"]:
                line([r["code"], r["name"], fmt(r["debit"]), fmt(r["credit"]),
                      fmt(r["bal_debit"]) if r["bal_debit"] else "", fmt(r["bal_credit"]) if r["bal_credit"] else ""],
                     w, (2, 3, 4, 5))
            L.append("-" * 104)
            t = tb["totals"]
            line(["", "ВКУПНО", fmt(t["debit"]), fmt(t["credit"]), fmt(t["bal_debit"]), fmt(t["bal_credit"])],
                 w, (2, 3, 4, 5))
        elif k == 1:
            r = b.income_statement(d1, d2)
            L.append(f"БИЛАНС НА УСПЕХ  {show_date(d1)} - {show_date(d2)}\n")
            w = [6, 46, 16]
            L.append("ПРИХОДИ")
            for c, n, a in r["revenues"]:
                line([c, n, fmt(a)], w, (2,))
            line(["", "Вкупно приходи", fmt(r["total_revenue"])], w, (2,))
            L.append("\nРАСХОДИ")
            for c, n, a in r["expenses"]:
                line([c, n, fmt(a)], w, (2,))
            line(["", "Вкупно расходи", fmt(r["total_expense"])], w, (2,))
            L.append("")
            line(["", "ДОБИВКА / (ЗАГУБА)", fmt(r["profit"])], w, (2,))
        elif k == 2:
            r = b.balance_sheet(d2)
            L.append(f"БИЛАНС НА СОСТОЈБА на {show_date(d2)}\n")
            w = [6, 46, 16]
            L.append("СРЕДСТВА")
            for c, n, a in r["assets"]:
                line([c, n, fmt(a)], w, (2,))
            line(["", "Вкупно средства", fmt(r["total_assets"])], w, (2,))
            L.append("\nОБВРСКИ")
            for c, n, a in r["liabilities"]:
                line([c, n, fmt(a)], w, (2,))
            line(["", "Вкупно обврски", fmt(r["total_liabilities"])], w, (2,))
            L.append("\nКАПИТАЛ")
            for c, n, a in r["equity"]:
                line([c, n, fmt(a)], w, (2,))
            line(["", "Добивка/загуба за периодот", fmt(r["result"])], w, (2,))
            line(["", "Вкупно капитал", fmt(r["total_equity"])], w, (2,))
            L.append("")
            line(["", "Обврски + капитал", fmt(r["total_liabilities"] + r["total_equity"])], w, (2,))
            if r["difference"] != 0:
                L.append(f"\n⚠ Билансот не се балансира, разлика: {fmt(r['difference'])}")
        elif k == 3:
            r = b.vat_report(d1, d2)
            L.append(f"ПРЕСМЕТКА НА ДДВ  {show_date(d1)} - {show_date(d2)}\n")
            w = [28, 16, 16]
            line(["Промет по стапка", "Основица", "ДДВ"], w, (1, 2))
            for rate, n, v in r["sales_by_rate"]:
                line([f"{rate}%", fmt(n), fmt(v)], w, (1, 2))
            L.append("")
            line(["Излезен ДДВ (обврска)", "", fmt(r["output_vat"])], w, (1, 2))
            line(["Влезен ДДВ (претходен данок)", "", fmt(r["input_vat"])], w, (1, 2))
            L.append("-" * 62)
            lbl = "ДДВ за плаќање" if r["payable"] >= 0 else "ДДВ за поврат / пренос"
            line([lbl, "", fmt(abs(r["payable"]))], w, (1, 2))
            L.append("\nНапомена: фактурите се сметаат по датум на издавање.")
        else:
            if not self.acc["values"]:
                return
            code = self.acc.get()[:self.acc.get().index(" ")]
            r = b.ledger(code, d1, d2)
            L.append(f"ГЛАВНА КНИГА  {r['account']['code']} - {r['account']['name']}  "
                     f"{show_date(d1)} - {show_date(d2)}\n")
            w = [10, 44, 12, 14, 14, 14]
            line(["Датум", "Опис", "Документ", "Должи", "Побарува", "Салдо"], w, (3, 4, 5))
            line(["", "Почетна состојба", "", "", "", fmt(r["opening"])], w, (3, 4, 5))
            for x in r["rows"]:
                line([show_date(x["date"]), x["description"], x["ref"],
                      fmt(x["debit"]) if x["debit"] else "", fmt(x["credit"]) if x["credit"] else "",
                      fmt(x["balance"])], w, (3, 4, 5))
            line(["", "Крајна состојба", "", "", "", fmt(r["closing"])], w, (3, 4, 5))
        self.rows_csv = csv
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", "\n".join(L))
        self.text.config(state="disabled")

    @guard
    def export(self):
        import csv as _csv
        if not self.rows_csv:
            self.render()
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile="izveshtaj.csv")
        if path:
            with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                _csv.writer(fh, delimiter=";").writerows(self.rows_csv)
            messagebox.showinfo(APP_TITLE, f"Зачувано: {path}", parent=self)


# ------------------------------------------------------------------ поставки
class SettingsTab(ttk.Frame):
    FIELDS = [("company_name", "Назив на фирма"), ("tax_id", "ЕДБ"), ("address", "Адреса"),
              ("bank_name", "Банка"), ("bank_account", "Жиро-сметка"), ("currency", "Валута (ознака)"),
              ("payment_days", "Рок на плаќање (денови)")]

    def __init__(self, master, app):
        super().__init__(master, padding=16)
        self.app = app
        self.vars = {}
        for i, (k, label) in enumerate(self.FIELDS):
            ttk.Label(self, text=label).grid(row=i, column=0, sticky="w", pady=4)
            v = tk.StringVar()
            ttk.Entry(self, textvariable=v, width=48).grid(row=i, column=1, padx=10)
            self.vars[k] = v
        n = len(self.FIELDS)
        bar = ttk.Frame(self)
        bar.grid(row=n, column=0, columnspan=2, sticky="w", pady=(14, 0))
        ttk.Button(bar, text="Зачувај поставки", command=self.save).pack(side="left")
        ttk.Button(bar, text="Резервна копија на базата", command=self.backup).pack(side="left", padx=8)
        ttk.Label(self, text=f"База на податоци: {DB_PATH}", foreground="#666").grid(
            row=n + 1, column=0, columnspan=2, sticky="w", pady=(16, 0))

    def refresh(self):
        s = self.app.books.get_settings()
        for k, v in self.vars.items():
            v.set(s.get(k, ""))

    @guard
    def save(self):
        days = self.vars["payment_days"].get().strip() or "15"
        if not days.isdigit():
            raise BooksError("Рокот на плаќање мора да биде цел број на денови.")
        self.app.books.set_settings({k: v.get().strip() for k, v in self.vars.items()})
        messagebox.showinfo(APP_TITLE, "Поставките се зачувани.", parent=self)

    @guard
    def backup(self):
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".db",
                                            initialfile=f"smetkovodstvo-{date.today().isoformat()}.db",
                                            filetypes=[("SQLite база", "*.db")])
        if path:
            self.app.books.backup(path)
            messagebox.showinfo(APP_TITLE, f"Резервната копија е зачувана:\n{path}", parent=self)


# ------------------------------------------------------------------ е-Фактура
class EFSettingsDialog(Dialog):
    FIELDS = [("ef_base_url", "Адреса на API (тест-околина)"), ("ef_eujp_id", "EUJP-ID"),
              ("ef_edb", "ЕДБ на фирмата"), ("ef_cert_path", "Сертификат (.p12 / .pfx)"),
              ("ef_cert_serial", "Сериски број на сертификат (празно = автоматски)")]

    def __init__(self, master, books):
        super().__init__(master, "Поставки за е-Фактура")
        self.b = books
        s = books.get_settings()
        f = ttk.Frame(self, padding=12)
        f.pack()
        self.v = {}
        for i, (k, label) in enumerate(self.FIELDS):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=4)
            var = tk.StringVar(value=s.get(k) or (s.get("tax_id", "") if k == "ef_edb" else ""))
            ttk.Entry(f, textvariable=var, width=52).grid(row=i, column=1, padx=8)
            self.v[k] = var
        ttk.Button(f, text="Избери…", command=self.browse).grid(row=3, column=2)
        ttk.Label(f, text="Лозинката на сертификатот не се чува, се бара еднаш по стартување.",
                  foreground="#666").grid(row=len(self.FIELDS), column=0, columnspan=3, sticky="w", pady=(6, 0))
        bar = ttk.Frame(f)
        bar.grid(row=len(self.FIELDS) + 1, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Зачувај", command=self.save).pack(side="right")

    def browse(self):
        p = filedialog.askopenfilename(parent=self, filetypes=[("Сертификат", "*.p12 *.pfx"), ("Сите", "*.*")])
        if p:
            self.v["ef_cert_path"].set(p)

    def save(self):
        self.b.set_settings({k: v.get().strip() for k, v in self.v.items()})
        self.result = True
        self.destroy()


class InboxEditDialog(Dialog):
    def __init__(self, master, books, row):
        super().__init__(master, f"Фактура {row['doc_number']}")
        self.b, self.row = books, row
        self.exp = books.list_accounts("expense")
        f = ttk.Frame(self, padding=12)
        f.pack()
        info = (f"Износ: основица {fmt(row['net'])}, ДДВ {fmt(row['vat'])}, вкупно {fmt(row['gross'])}"
                f"   |   ЕДБ на добавувач: {row['seller_tin']}")
        ttk.Label(f, text=info, foreground="#444").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self.supplier = tk.StringVar(value=row["supplier_name"])
        self.desc = tk.StringVar(value=row["description"])
        ttk.Label(f, text="Добавувач").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.supplier, width=50).grid(row=1, column=1, padx=8)
        ttk.Label(f, text="Опис").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(f, textvariable=self.desc, width=50).grid(row=2, column=1, padx=8)
        ttk.Label(f, text="Вид на трошок").grid(row=3, column=0, sticky="w", pady=3)
        self.acc = ttk.Combobox(f, state="readonly", width=47,
                                values=[f"{a['code']} - {a['name']}" for a in self.exp])
        self.acc.current(next((i for i, a in enumerate(self.exp) if a["code"] == row["expense_account"]), 0))
        self.acc.grid(row=3, column=1, padx=8)
        ttk.Label(f, text="Плаќање").grid(row=4, column=0, sticky="w", pady=3)
        self.pays = ["100 - Платено преку жиро-сметка", "102 - Платено од благајна",
                     "220 - Неплатено (обврска кон добавувач)"]
        self.pay = ttk.Combobox(f, state="readonly", width=47, values=self.pays)
        self.pay.current(next((i for i, p in enumerate(self.pays) if p[:3] == row["pay_account"]), 2))
        self.pay.grid(row=4, column=1, padx=8)
        bar = ttk.Frame(f)
        bar.grid(row=5, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Зачувај и книжи", command=lambda: self.save(True)).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Зачувај", command=lambda: self.save(False)).pack(side="right")

    @guard
    def save(self, book):
        self.b.update_inbox(self.row["euid"], self.supplier.get(), self.desc.get(),
                            self.exp[self.acc.current()]["code"], self.pay.get()[:3])
        if book:
            self.b.book_inbox(self.row["euid"])
        self.result = True
        self.destroy()


class RejectDialog(Dialog):
    def __init__(self, master, reasons):
        super().__init__(master, "Одбиј фактура")
        self.reasons = reasons
        f = ttk.Frame(self, padding=12)
        f.pack()
        ttk.Label(f, text="Причина").grid(row=0, column=0, sticky="w")
        self.box = ttk.Combobox(f, state="readonly", width=70,
                                values=[f"{r['code']} - {r['rejectReason']}" for r in reasons])
        self.box.current(0)
        self.box.grid(row=0, column=1, padx=8, pady=4)
        ttk.Label(f, text="Коментар").grid(row=1, column=0, sticky="w")
        self.comment = tk.StringVar()
        ttk.Entry(f, textvariable=self.comment, width=72).grid(row=1, column=1, padx=8, pady=4)
        bar = ttk.Frame(f)
        bar.grid(row=2, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(bar, text="Откажи", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Одбиј фактура", command=self.ok).pack(side="right")

    def ok(self):
        self.result = (self.reasons[self.box.current()]["code"], self.comment.get().strip())
        self.destroy()


class EFakturaTab(ttk.Frame):
    STATES = {0: "new", 1: "booked", 2: "ignored", 3: None}

    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        self.note = ttk.Label(self, text="", foreground="#a05a00")
        self.note.pack(anchor="w")
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(4, 2))
        ttk.Button(bar, text="Поставки", command=self.settings).pack(side="left")
        ttk.Button(bar, text="Тест на врска", command=self.test).pack(side="left", padx=4)
        ttk.Label(bar, text="  Од").pack(side="left")
        self.d1 = tk.StringVar(value=(date.today() - timedelta(days=60)).strftime("%d.%m.%Y"))
        self.d2 = tk.StringVar(value=today_s())
        ttk.Entry(bar, textvariable=self.d1, width=11).pack(side="left", padx=3)
        ttk.Label(bar, text="до").pack(side="left")
        ttk.Entry(bar, textvariable=self.d2, width=11).pack(side="left", padx=3)
        ttk.Button(bar, text="Освежи од УЈП", command=self.sync).pack(side="left", padx=4)
        self.filter = ttk.Combobox(bar, state="readonly", width=12, values=["Нови", "Книжени", "Игнорирани", "Сите"])
        self.filter.current(0)
        self.filter.pack(side="right")
        self.filter.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        ttk.Label(bar, text="Прикажи:").pack(side="right", padx=4)
        bar2 = ttk.Frame(self)
        bar2.pack(fill="x", pady=(2, 6))
        for text, cmd in [("Уреди", self.edit), ("Книжи", self.book), ("Игнорирај", self.ignore),
                          ("Прифати кај УЈП", self.accept), ("Одбиј кај УЈП", self.reject), ("PDF", self.pdf)]:
            ttk.Button(bar2, text=text, command=cmd).pack(side="left", padx=(0, 4))
        f, self.tree = make_tree(self, [("date", "Датум", 85, "w"), ("num", "Документ", 100, "w"),
                                        ("sup", "Добавувач", 220, "w"), ("net", "Основица", 90, "e"),
                                        ("vat", "ДДВ", 80, "e"), ("gross", "Вкупно", 95, "e"),
                                        ("st", "Статус кај УЈП", 130, "w"), ("loc", "Кај нас", 80, "w")], height=16)
        f.pack(fill="both", expand=True)
        self.tree.tag_configure("storno", foreground="#b00020")
        self.tree.tag_configure("done", foreground="#666666")
        self.tree.bind("<Double-1>", lambda e: self.edit())
        self.info = ttk.Label(self, text="")
        self.info.pack(anchor="e", pady=(6, 0))

    LOC = {"new": "Нова", "booked": "Книжена", "ignored": "Игнорирана"}

    def refresh(self):
        s = self.app.books.get_settings()
        url = s.get("ef_base_url", "")
        self.note.config(text="Тест-околина на УЈП: фактурите немаат правна важност." if "test" in url else "")
        clear(self.tree)
        total = Decimal(0)
        for r in self.app.books.list_inbox(self.STATES[self.filter.current()]):
            tag = "storno" if r["status_code"] == "07" else ("done" if r["local_state"] != "new" else "")
            if r["local_state"] == "new" and r["status_code"] != "07":
                total += r["gross"]
            self.tree.insert("", "end", iid=r["euid"], tags=(tag,), values=(
                show_date(r["doc_date"]), r["doc_number"], r["supplier_name"] or r["seller_tin"],
                fmt(r["net"]), fmt(r["vat"]), fmt(r["gross"]), r["status_name"], self.LOC[r["local_state"]]))
        self.info.config(text=f"Нови (некнижени) фактури вкупно: {fmt(total)}")

    def selected(self):
        s = self.tree.selection()
        if not s:
            messagebox.showinfo(APP_TITLE, "Изберете фактура од листата.", parent=self)
            return None
        return s[0]

    def _busy(self, on):
        self.winfo_toplevel().config(cursor="watch" if on else "")
        self.update_idletasks()

    @guard
    def settings(self):
        if EFSettingsDialog(self, self.app.books).show():
            self.app.ef_password = None
            self.refresh()

    @guard
    def test(self):
        self._busy(True)
        try:
            c = self.app.ef_client(signed=False)
            t = c.server_time()
            n = len(c.currencies())
        finally:
            self._busy(False)
        messagebox.showinfo(APP_TITLE, f"Врската работи.\nСерверско време: {t}\nПоддржани валути: {n}\n\n"
                            "Ова ги проверува адресата, EUJP-ID и ЕДБ. Потписот на сертификатот се "
                            "проверува при „Освежи од УЈП“.", parent=self)

    @guard
    def sync(self):
        d1, d2 = parse_date(self.d1.get()), parse_date(self.d2.get())
        self._busy(True)
        try:
            c = self.app.ef_client(signed=True)
            r = sync_incoming(self.app.books, c, d1, d2)
        finally:
            self._busy(False)
        self.app.refresh_all()
        msg = f"Пронајдени фактури: {r['total']} (нови: {r['new']}, освежени: {r['updated']})."
        if r["unknown_suppliers"]:
            msg += f"\nИме не е пронајдено за {r['unknown_suppliers']} добавувач(и). Внесете го рачно со „Уреди“."
        messagebox.showinfo(APP_TITLE, msg, parent=self)

    @guard
    def edit(self):
        euid = self.selected()
        if euid and InboxEditDialog(self, self.app.books, self.app.books.get_inbox(euid)).show():
            self.app.refresh_all()

    @guard
    def book(self):
        euid = self.selected()
        if not euid:
            return
        r = self.app.books.get_inbox(euid)
        if not r["supplier_name"]:
            raise BooksError("Прво внесете добавувач со „Уреди“.")
        if messagebox.askyesno(APP_TITLE, f"Да се книжи фактура {r['doc_number']} од {r['supplier_name']} "
                               f"на износ {fmt(r['gross'])}?\nВид: {r['expense_account']}, плаќање: {r['pay_account']}.",
                               parent=self):
            self.app.books.book_inbox(euid)
            self.app.refresh_all()

    @guard
    def ignore(self):
        euid = self.selected()
        if euid:
            self.app.books.ignore_inbox(euid, self.app.books.get_inbox(euid)["local_state"] != "ignored")
            self.app.refresh_all()

    @guard
    def accept(self):
        euid = self.selected()
        if euid and messagebox.askyesno(APP_TITLE, "Да се прифати фактурата кај УЈП? Ова се праќа до УЈП и "
                                        "до издавачот.", parent=self):
            self._busy(True)
            try:
                self.app.ef_client(signed=True).accept_reject(euid, True)
            finally:
                self._busy(False)
            messagebox.showinfo(APP_TITLE, "Фактурата е прифатена.", parent=self)

    @guard
    def reject(self):
        euid = self.selected()
        if not euid:
            return
        self._busy(True)
        try:
            c = self.app.ef_client(signed=True)
            reasons = c.reject_reasons()
        finally:
            self._busy(False)
        if not reasons:
            raise BooksError("Не се добиени причини за одбивање од УЈП.")
        res = RejectDialog(self, reasons).show()
        if res and messagebox.askyesno(APP_TITLE, "Да се одбие фактурата кај УЈП? Ова се праќа до издавачот.",
                                       parent=self):
            c.accept_reject(euid, False, res[0], res[1])
            messagebox.showinfo(APP_TITLE, "Фактурата е одбиена.", parent=self)

    @guard
    def pdf(self):
        euid = self.selected()
        if not euid:
            return
        r = self.app.books.get_inbox(euid)
        self._busy(True)
        try:
            data = self.app.ef_client(signed=True).purchase_invoice_pdf(euid)
        finally:
            self._busy(False)
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".pdf",
                                            initialfile=f"e-faktura-{r['doc_number'] or euid[:8]}.pdf",
                                            filetypes=[("PDF", "*.pdf")])
        if path:
            with open(path, "wb") as fh:
                fh.write(data)
            open_file(path)


# ------------------------------------------------------------------ главен прозорец
class App(tk.Tk):
    def __init__(self, db_path=DB_PATH):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1040x640")
        self.minsize(900, 520)
        self.books = Books(db_path)
        self.ef_password = None
        style = ttk.Style(self)
        if "clam" in style.theme_names() and sys.platform.startswith("linux"):
            style.theme_use("clam")
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.tabs = {}
        for key, label, cls in [("inv", "Фактури", InvoicesTab), ("cust", "Клиенти", CustomersTab),
                                ("exp", "Трошоци", ExpensesTab), ("ef", "е-Фактура", EFakturaTab),
                                ("jr", "Дневник", JournalTab),
                                ("acc", "Конта", AccountsTab), ("rep", "Извештаи", ReportsTab),
                                ("set", "Поставки", SettingsTab)]:
            t = cls(nb, self)
            nb.add(t, text=label)
            self.tabs[key] = t
        nb.bind("<<NotebookTabChanged>>", lambda e: self.refresh_all())
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh_all()
        if not self.books.get_settings().get("company_name"):
            nb.select(self.tabs["set"])

    def ef_client(self, signed=False):
        s = self.books.get_settings()
        eujp, edb = s.get("ef_eujp_id", "").strip(), (s.get("ef_edb") or s.get("tax_id", "")).strip()
        if not eujp or not edb:
            raise BooksError("Прво внесете EUJP-ID и ЕДБ во „Поставки“ на табот е-Фактура.")
        signer = None
        if signed:
            path = s.get("ef_cert_path", "").strip()
            if not path:
                raise BooksError("Прво изберете сертификат (.p12/.pfx) во „Поставки“ на табот е-Фактура.")
            pw = self.ef_password
            if pw is None:
                pw = simpledialog.askstring(APP_TITLE, "Лозинка на сертификатот:", show="*", parent=self)
                if pw is None:
                    raise BooksError("Откажано.")
            try:
                signer = Signer.from_p12(path, pw)
            except EFakturaError:
                self.ef_password = None
                raise
            self.ef_password = pw
        return Client(s.get("ef_base_url") or DEFAULT_BASE_URL, eujp, edb, signer,
                      s.get("ef_cert_serial", "").strip() or None)

    def refresh_all(self):
        for t in self.tabs.values():
            t.refresh()

    def on_close(self):
        self.books.close()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
