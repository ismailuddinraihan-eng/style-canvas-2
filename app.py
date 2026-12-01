import csv
import hmac
import io
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps

from flask import (Flask, Response, flash, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "style_canvas.db"))
ON_RENDER = bool(os.environ.get("RENDER"))  # Render sets RENDER=true on its services

# Templates live next to app.py (flat project layout). The static folder is
# disabled on purpose: serving "." publicly would expose app.py and the
# database. Only style.css and script.js are served, via explicit routes.
app = Flask(__name__, template_folder=BASE_DIR, static_folder=None)

if ON_RENDER or os.environ.get("TRUST_PROXY") == "1":
    # Behind Render's proxy: real client IP and https scheme.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def _load_secret_key():
    """SECRET_KEY env var wins. Otherwise a key file is created atomically so
    that several gunicorn workers starting together all end up with the same
    key (otherwise logins would randomly fail between workers)."""
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    path = os.path.join(BASE_DIR, ".secret_key")
    new_key = os.urandom(32).hex()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(new_key)
        return new_key
    except FileExistsError:
        for _ in range(30):  # another worker may still be writing it
            with open(path) as f:
                existing = f.read().strip()
            if existing:
                return existing
            time.sleep(0.1)
    except OSError:
        pass
    app.logger.warning("Could not persist a secret key; using a per-process key. "
                       "Set the SECRET_KEY environment variable.")
    return new_key


app.secret_key = _load_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=ON_RENDER,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
    MAX_CONTENT_LENGTH=64 * 1024,  # all request bodies here are tiny JSON/forms
)

# ---------------------------------------------------------------- settings
DELIVERY_FEE = 80            # BDT
FREE_DELIVERY_OVER = 3000    # BDT subtotal at/above which delivery is free
MAX_QTY = 10
MERCHANT_BKASH = os.environ.get("MERCHANT_BKASH", "01XXX-XXXXXX")
MERCHANT_NAGAD = os.environ.get("MERCHANT_NAGAD", "01XXX-XXXXXX")

ORDER_STATUSES = ("Pending", "Processing", "Delivered", "Cancelled")
PAYMENT_METHODS = {"cod": "COD", "bkash": "bKash", "nagad": "Nagad", "card": "Card"}
ORDER_CODE_START = 1000      # first order becomes SC-1001
ADMIN_LIST_LIMIT = 500       # rows shown in the dashboard tables (CSV has everything)

# Admin credentials. The fallbacks exist for local testing only.
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME") or "admin"
_admin_pw_env = os.environ.get("ADMIN_PASSWORD")
ADMIN_PASSWORD = _admin_pw_env or "admin123"
ADMIN_DEFAULTS_IN_USE = not _admin_pw_env
# On Render the default password would be public knowledge, so admin login is
# refused until ADMIN_PASSWORD is set.
ADMIN_LOCKED = ADMIN_DEFAULTS_IN_USE and ON_RENDER
ADMIN_SESSION_SECONDS = 12 * 60 * 60

if ADMIN_LOCKED:
    app.logger.error("ADMIN_PASSWORD is not set: admin login is DISABLED on this server.")
elif ADMIN_DEFAULTS_IN_USE:
    app.logger.warning("Using the default admin login (admin / admin123). "
                       "Set ADMIN_USERNAME and ADMIN_PASSWORD before deploying.")

# Placeholder catalogue, seeded only when the products table is empty.
SEED_PRODUCTS = [
    ("Classic Cotton Polo", 899, "fa-shirt", "Bestseller"),
    ("Slim Fit Formal Shirt", 1290, "fa-user-tie", "Office"),
    ("Everyday Denim Jeans", 1850, "fa-shirt", "New"),
    ("Leather Derby Shoes", 2990, "fa-shoe-prints", "Premium"),
    ("Aviator Sunglasses", 750, "fa-glasses", "Trending"),
    ("Minimal Analog Watch", 1990, "fa-clock", "Hot"),
    ("Slim Leather Wallet", 650, "fa-bag-shopping", "Gift"),
    ("Street Cap", 450, "fa-hat-cowboy", "New"),
]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- database
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def users_ddl(name="users"):
    return f"""
    CREATE TABLE {name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email_or_phone TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )"""


def orders_ddl(name="orders"):
    return f"""
    CREATE TABLE {name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_code TEXT NOT NULL UNIQUE,
        user_id INTEGER NOT NULL REFERENCES users(id),
        customer_name TEXT NOT NULL,
        phone TEXT NOT NULL,
        shipping_address TEXT NOT NULL,
        items_json TEXT NOT NULL,
        subtotal INTEGER NOT NULL,
        delivery_charge INTEGER NOT NULL,
        total_amount INTEGER NOT NULL,
        payment_method TEXT NOT NULL CHECK (payment_method IN ('COD','bKash','Nagad','Card')),
        transaction_id TEXT,
        status TEXT NOT NULL DEFAULT 'Pending'
            CHECK (status IN ('Pending','Processing','Delivered','Cancelled')),
        created_at TEXT NOT NULL
    )"""


SCHEMA = [
    "CREATE TABLE IF NOT EXISTS products ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, price INTEGER NOT NULL,"
    " icon TEXT NOT NULL DEFAULT 'fa-shirt', tag TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)",
    "CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at)",
]


def _columns(conn, table):
    return {r["name"]: r for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _is_hash(value):
    return value.startswith(("scrypt:", "pbkdf2:"))


def _to_iso(value):
    """SQLite's CURRENT_TIMESTAMP ('YYYY-MM-DD HH:MM:SS', UTC) -> ISO-8601 with offset."""
    value = (value or "").strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", value):
        return value.replace(" ", "T") + "+00:00"
    return value or now_iso()


_backup_done = False


def _backup_before_migration():
    """One-time copy of the database file before any destructive schema change."""
    global _backup_done
    if _backup_done or not os.path.exists(DB_PATH):
        return
    _backup_done = True
    target = DB_PATH + ".pre-admin-upgrade.bak"
    try:
        if not os.path.exists(target):
            shutil.copy2(DB_PATH, target)
            app.logger.warning("Database schema upgrade: backup written to %s", target)
    except OSError as exc:
        app.logger.warning("Could not write database backup: %s", exc)


def _migrate_users(conn):
    """Old shapes -> users(id, name, email_or_phone UNIQUE, password_hash, created_at).
    Handles both the very first schema (email, password) and the previous one
    (name, email, phone, password). Duplicates are merged, plain-text passwords hashed."""
    cols = _columns(conn, "users")
    if not cols or "email_or_phone" in cols:
        return
    _backup_before_migration()
    rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
    conn.execute("DROP TABLE IF EXISTS users_new")
    conn.execute(users_ddl("users_new"))
    seen = set()
    for r in rows:
        keys = r.keys()
        ident = ((r["email"] if "email" in keys else None)
                 or (r["phone"] if "phone" in keys else None) or "").strip()
        ident = ident.lower() if "@" in ident else (normalize_phone(ident) or ident)
        if not ident or ident in seen:
            continue
        seen.add(ident)
        pw = (r["password"] if "password" in keys else "") or ""
        pw = pw if _is_hash(pw) else generate_password_hash(pw)
        name = ((r["name"] if "name" in keys else "") or "").strip() or ident.split("@")[0]
        created = _to_iso(r["created_at"] if "created_at" in keys else None)
        conn.execute("INSERT INTO users_new (id, name, email_or_phone, password_hash, created_at)"
                     " VALUES (?, ?, ?, ?, ?)", (r["id"], name, ident, pw, created))
    conn.execute("DROP TABLE users")
    conn.execute("ALTER TABLE users_new RENAME TO users")


def _migrate_orders(conn):
    """Previous shape (orders + order_items rows) -> orders with items_json snapshot."""
    cols = _columns(conn, "orders")
    if not cols or "order_code" in cols:
        return
    _backup_before_migration()
    rows = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
    items_by_order = defaultdict(list)
    if _columns(conn, "order_items"):
        for it in conn.execute("SELECT * FROM order_items ORDER BY id").fetchall():
            items_by_order[it["order_id"]].append(
                {"id": it["product_id"], "name": it["name"],
                 "qty": it["quantity"], "unit_price": it["unit_price"]})
    method_map = {"cod": "COD", "bkash": "bKash", "nagad": "Nagad", "card": "Card"}
    conn.execute("DROP TABLE IF EXISTS orders_new")
    conn.execute(orders_ddl("orders_new"))
    for r in rows:
        method = method_map.get(str(r["payment_method"]).lower(), "COD")
        ref = r["payment_ref"] or ""
        trx = ref.split(" / ", 1)[1] if method in ("bKash", "Nagad") and " / " in ref else None
        status = r["status"] if r["status"] in ORDER_STATUSES else "Pending"
        conn.execute(
            """INSERT INTO orders_new (id, order_code, user_id, customer_name, phone, shipping_address,
               items_json, subtotal, delivery_charge, total_amount, payment_method, transaction_id,
               status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (r["id"], "SC-%d" % (ORDER_CODE_START + r["id"]), r["user_id"], r["customer_name"],
             r["phone"], r["address"], json.dumps(items_by_order.get(r["id"], []), ensure_ascii=False),
             r["subtotal"], r["delivery_fee"], r["total"], method, trx, status,
             _to_iso(r["created_at"])))
    conn.execute("DROP TABLE orders")
    conn.execute("DROP TABLE IF EXISTS order_items")
    conn.execute("ALTER TABLE orders_new RENAME TO orders")


def init_db():
    """Create/upgrade all tables. Safe to run on every start and from several
    gunicorn workers at once: the whole thing runs inside one BEGIN IMMEDIATE
    transaction, so a second worker waits and then finds nothing left to do."""
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = OFF")   # required for table rebuilds
        conn.execute("BEGIN IMMEDIATE")
        try:
            _migrate_users(conn)
            _migrate_orders(conn)
            if not _columns(conn, "users"):
                conn.execute(users_ddl())
            if not _columns(conn, "orders"):
                conn.execute(orders_ddl())
            for stmt in SCHEMA:
                conn.execute(stmt)
            if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
                conn.executemany(
                    "INSERT INTO products (name, price, icon, tag) VALUES (?, ?, ?, ?)",
                    SEED_PRODUCTS)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


# ---------------------------------------------------------------- notifications
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")


def _send_telegram(text):
    url = f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps({"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000],
                          "disable_web_page_preview": True}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8):
            pass
    except urllib.error.HTTPError as exc:
        app.logger.warning("Telegram notification failed: HTTP %s", exc.code)
    except Exception as exc:  # never include the URL: it contains the bot token
        app.logger.warning("Telegram notification failed: %s", type(exc).__name__)


# Add more channels (e.g. an SMTP email sender) here; each takes the message text.
NOTIFIERS = [(lambda: bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID), _send_telegram)]


def notify_admin(text):
    """Fire-and-forget: runs in a background thread so signup/checkout never wait
    on the network, and any failure is logged and swallowed."""
    for enabled, sender in NOTIFIERS:
        if enabled():
            threading.Thread(target=sender, args=(text,), daemon=True).start()


# ---------------------------------------------------------------- helpers
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_phone(raw):
    s = re.sub(r"[\s\-()]", "", raw or "")
    s = s[1:] if s.startswith("+") else s
    if not s.isdigit():
        return None
    if s.startswith("880") and len(s) == 13:
        s = "0" + s[3:]
    return s if 7 <= len(s) <= 15 else None


def parse_identifier(raw):
    raw = (raw or "").strip()
    if "@" in raw:
        email = raw.lower()
        return ("email", email) if EMAIL_RE.match(email) else (None, None)
    phone = normalize_phone(raw)
    return ("phone", phone) if phone else (None, None)


def money(n):
    return "৳{:,}".format(int(n))


def user_public(row):
    ident = row["email_or_phone"]
    is_email = "@" in ident
    return {"id": row["id"], "name": row["name"], "email_or_phone": ident,
            "email": ident if is_email else None, "phone": None if is_email else ident}


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return user_public(row) if row else None


def error(message, status=400):
    return jsonify({"status": "error", "message": message}), status


def page_login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            session.pop("user_id", None)
            return redirect(url_for("entry"))
        return view(user, *a, **kw)
    return wrapper


def api_login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            return error("Please log in first.", 401)
        return view(user, *a, **kw)
    return wrapper


def price_cart(items):
    """Server-side pricing: never trust prices sent by the browser."""
    wanted = {}
    for it in items if isinstance(items, list) else []:
        try:
            pid, qty = int(it.get("id")), int(it.get("qty"))
        except (TypeError, ValueError, AttributeError):
            continue
        if qty > 0:
            wanted[pid] = min(wanted.get(pid, 0) + qty, MAX_QTY)
    lines = []
    if wanted:
        marks = ",".join("?" * len(wanted))
        with db() as conn:
            rows = conn.execute(f"SELECT * FROM products WHERE id IN ({marks}) ORDER BY id",
                                list(wanted)).fetchall()
        for r in rows:
            q = wanted[r["id"]]
            lines.append({"id": r["id"], "name": r["name"], "icon": r["icon"],
                          "price": r["price"], "qty": q, "line_total": r["price"] * q})
    subtotal = sum(l["line_total"] for l in lines)
    delivery = 0 if (not lines or subtotal >= FREE_DELIVERY_OVER) else DELIVERY_FEE
    return {"lines": lines, "subtotal": subtotal, "delivery": delivery,
            "total": subtotal + delivery, "free_delivery_over": FREE_DELIVERY_OVER}


def luhn_ok(number):
    total, flip = 0, False
    for ch in reversed(number):
        d = int(ch)
        if flip:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        flip = not flip
    return total % 10 == 0


def validate_payment(method, data):
    """Returns (transaction_id, sender_number, error_message).
    transaction_id is only set for bKash/Nagad. Card details are validated for
    format and then discarded; nothing about the card is stored."""
    data = data if isinstance(data, dict) else {}
    if method == "cod":
        return None, None, None
    if method in ("bkash", "nagad"):
        sender = normalize_phone(data.get("sender"))
        trx = (data.get("trx_id") or "").strip()
        if not sender:
            return None, None, "Enter the %s number you paid from." % PAYMENT_METHODS[method]
        if not re.fullmatch(r"[A-Za-z0-9]{6,20}", trx):
            return None, None, "Enter a valid transaction ID (6-20 letters/digits)."
        return trx.upper(), sender, None
    if method == "card":
        number = re.sub(r"\D", "", data.get("number") or "")
        m = re.fullmatch(r"(0[1-9]|1[0-2])\s*/\s*(\d{2})", (data.get("expiry") or "").strip())
        cvc = (data.get("cvc") or "").strip()
        if not (13 <= len(number) <= 19 and luhn_ok(number)):
            return None, None, "Card number looks invalid."
        now = datetime.now()
        if not m or (2000 + int(m.group(2)), int(m.group(1))) < (now.year, now.month):
            return None, None, "Card expiry is invalid or in the past."
        if not re.fullmatch(r"\d{3,4}", cvc):
            return None, None, "Enter a 3 or 4 digit CVC."
        return None, None, None
    return None, None, "Choose a payment method."


# Runs on import (after every helper it relies on exists), so it also works under
# `gunicorn app:app`, not only `python app.py`.
init_db()


# ---------------------------------------------------------------- security headers / errors
@app.after_request
def add_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/admin") or request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _wants_json():
    return request.path.startswith(("/api/", "/admin/api/"))


@app.errorhandler(HTTPException)
def handle_http_error(exc):
    if _wants_json():
        return error(exc.description or exc.name, exc.code)
    return render_template("error.html", code=exc.code, title=exc.name,
                           message=exc.description), exc.code


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if app.debug:
        raise exc
    app.logger.exception("Unhandled error on %s %s", request.method, request.path)
    if _wants_json():
        return error("Something went wrong on our side. Please try again.", 500)
    return render_template("error.html", code=500, title="Something went wrong",
                           message="Please try again in a moment."), 500


# ---------------------------------------------------------------- user pages
@app.route("/")
@app.route("/login")
def entry():
    if current_user():
        return redirect(url_for("store"))
    session.pop("user_id", None)
    return render_template("login.html")


@app.route("/store")
@page_login_required
def store(user):
    with db() as conn:
        products = conn.execute("SELECT * FROM products ORDER BY id").fetchall()
    return render_template("index.html", user=user, products=products,
                           free_over=FREE_DELIVERY_OVER)


@app.route("/cart")
@page_login_required
def cart_page(user):
    return render_template("cart.html", user=user, merchant_bkash=MERCHANT_BKASH,
                           merchant_nagad=MERCHANT_NAGAD, free_over=FREE_DELIVERY_OVER)


@app.route("/style.css")
def css():
    return send_from_directory(BASE_DIR, "style.css")


@app.route("/script.js")
def js():
    return send_from_directory(BASE_DIR, "script.js")


# ---------------------------------------------------------------- auth API
@app.route("/api/signup", methods=["POST"])
def api_signup():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    password = data.get("password") or ""
    kind, value = parse_identifier(data.get("identifier"))
    if not 2 <= len(name) <= 60:
        return error("Please enter your name (2-60 characters).")
    if not kind:
        return error("Enter a valid email address or phone number.")
    if not 6 <= len(password) <= 128:
        return error("Password must be at least 6 characters.")
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO users (name, email_or_phone, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (name, value, generate_password_hash(password), now_iso()))
            uid = cur.lastrowid
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    except sqlite3.IntegrityError:
        return error("An account with this %s already exists. Please log in." % kind, 409)
    session.pop("user_id", None)
    session.permanent = True
    session["user_id"] = uid
    notify_admin("🆕 New sign-up on Style Canvas\n"
                 f"Name: {name}\n{'Email' if kind == 'email' else 'Phone'}: {value}\n"
                 f"Total users: {total_users}")
    return jsonify({"status": "success", "message": "Account created.", "user": user_public(row)})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    kind, value = parse_identifier(data.get("identifier") or data.get("email"))
    password = data.get("password") or ""
    bad = "Incorrect email/phone or password."
    if not kind or not password:
        return error(bad, 401)
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE email_or_phone = ?", (value,)).fetchone()
    if not row or not check_password_hash(row["password_hash"], password):
        return error(bad, 401)
    session.pop("user_id", None)
    session.permanent = True
    session["user_id"] = row["id"]
    return jsonify({"status": "success", "message": "Logged in.", "user": user_public(row)})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.pop("user_id", None)
    return jsonify({"status": "success"})


@app.route("/api/me")
@api_login_required
def api_me(user):
    return jsonify({"status": "success", "user": user})


# ---------------------------------------------------------------- shop API
@app.route("/api/products")
def api_products():
    with db() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY id").fetchall()
    return jsonify({"status": "success", "products": [dict(r) for r in rows]})


@app.route("/api/cart/validate", methods=["POST"])
def api_cart_validate():
    data = request.get_json(silent=True) or {}
    return jsonify({"status": "success", **price_cart(data.get("items"))})


@app.route("/api/orders", methods=["POST"])
@api_login_required
def api_place_order(user):
    data = request.get_json(silent=True) or {}
    priced = price_cart(data.get("items"))
    if not priced["lines"]:
        return error("Your cart is empty.")
    name = (data.get("name") or "").strip()
    phone = normalize_phone(data.get("phone"))
    address = (data.get("address") or "").strip()
    method_key = data.get("payment_method")
    if not 2 <= len(name) <= 60:
        return error("Please enter the customer name.")
    if not phone:
        return error("Please enter a valid phone number.")
    if not 8 <= len(address) <= 300:
        return error("Please enter a full shipping address (8-300 characters).")
    if method_key not in PAYMENT_METHODS:
        return error("Choose a payment method.")
    trx_id, sender, pay_err = validate_payment(method_key, data.get("payment"))
    if pay_err:
        return error(pay_err)

    method = PAYMENT_METHODS[method_key]
    created = now_iso()
    items = [{"id": l["id"], "name": l["name"], "qty": l["qty"], "unit_price": l["price"]}
             for l in priced["lines"]]
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO orders (order_code, user_id, customer_name, phone, shipping_address,
               items_json, subtotal, delivery_charge, total_amount, payment_method,
               transaction_id, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)""",
            ("TMP-" + uuid.uuid4().hex, user["id"], name, phone, address,
             json.dumps(items, ensure_ascii=False), priced["subtotal"], priced["delivery"],
             priced["total"], method, trx_id, created))
        oid = cur.lastrowid
        code = "SC-%d" % (ORDER_CODE_START + oid)
        conn.execute("UPDATE orders SET order_code = ? WHERE id = ?", (code, oid))

    # Notify only after the order is safely committed. Never blocks the response.
    lines_txt = "\n".join(f"  • {i['name']} × {i['qty']} @ {money(i['unit_price'])}" for i in items)
    pay_txt = method
    if trx_id:
        pay_txt += f" · TrxID {trx_id} (paid from {sender})"
    notify_admin(f"🛒 New order {code}\n"
                 f"Customer: {name} · {phone}\nAddress: {address}\n{lines_txt}\n"
                 f"Total: {money(priced['total'])} (items {money(priced['subtotal'])} + "
                 f"delivery {money(priced['delivery'])})\nPayment: {pay_txt}")

    return jsonify({"status": "success", "order": {
        "id": oid, "order_code": code, "created_at": created, "status": "Pending",
        "customer": {"name": name, "phone": phone, "address": address},
        "payment": {"method": method, "transaction_id": trx_id,
                    "note": "Pay on delivery" if method == "COD" else "We will verify your payment shortly"},
        **priced}})


@app.route("/api/orders", methods=["GET"])
@api_login_required
def api_my_orders(user):
    with db() as conn:
        rows = conn.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC",
                            (user["id"],)).fetchall()
    return jsonify({"status": "success", "orders": [
        {"id": r["id"], "order_code": r["order_code"], "total_amount": r["total_amount"],
         "status": r["status"], "payment_method": r["payment_method"],
         "created_at": r["created_at"]} for r in rows]})


# ---------------------------------------------------------------- admin
_admin_failures = defaultdict(deque)
_admin_lock = threading.Lock()
ADMIN_MAX_FAILS, ADMIN_FAIL_WINDOW = 5, 300


def is_admin():
    return bool(session.get("is_admin")) and \
        time.time() - session.get("admin_ts", 0) < ADMIN_SESSION_SECONDS


def _throttled(ip):
    with _admin_lock:
        q = _admin_failures[ip]
        while q and time.time() - q[0] > ADMIN_FAIL_WINDOW:
            q.popleft()
        return len(q) >= ADMIN_MAX_FAILS


def _record_failure(ip):
    with _admin_lock:
        _admin_failures[ip].append(time.time())


def admin_page_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if not is_admin():
            return redirect(url_for("admin_login"))
        return view(*a, **kw)
    return wrapper


def admin_api_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if not is_admin():
            return error("Admin login required.", 401)
        return view(*a, **kw)
    return wrapper


def _same(a, b):
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if is_admin():
        return redirect(url_for("admin_dashboard"))
    status = 200
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if ADMIN_LOCKED:
            flash("Admin login is disabled until ADMIN_PASSWORD is set on the server.", "error")
            status = 403
        elif _throttled(ip):
            flash("Too many failed attempts. Please wait a few minutes and try again.", "error")
            status = 429
        else:
            user_ok = _same(request.form.get("username", ""), ADMIN_USERNAME)
            pass_ok = _same(request.form.get("password", ""), ADMIN_PASSWORD)
            if user_ok and pass_ok:
                session["is_admin"] = True
                session["admin_ts"] = time.time()
                return redirect(url_for("admin_dashboard"))
            _record_failure(ip)
            flash("Incorrect username or password.", "error")
            status = 401
    return render_template("admin_login.html", using_defaults=ADMIN_DEFAULTS_IN_USE,
                           locked=ADMIN_LOCKED), status


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    session.pop("admin_ts", None)
    return redirect(url_for("admin_login"))


@app.route("/admin")
@admin_page_required
def admin_dashboard():
    return render_template("admin.html", admin_name=ADMIN_USERNAME,
                           statuses=ORDER_STATUSES, using_defaults=ADMIN_DEFAULTS_IN_USE)


def _order_dict(r):
    try:
        items = json.loads(r["items_json"])
    except (TypeError, ValueError):
        items = []
    return {"id": r["id"], "order_code": r["order_code"], "user_id": r["user_id"],
            "created_at": r["created_at"], "customer_name": r["customer_name"], "phone": r["phone"],
            "shipping_address": r["shipping_address"], "items": items, "subtotal": r["subtotal"],
            "delivery_charge": r["delivery_charge"], "total_amount": r["total_amount"],
            "payment_method": r["payment_method"], "transaction_id": r["transaction_id"],
            "status": r["status"]}


def _summary(conn):
    return {
        "total_users": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "total_orders": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "pending_orders": conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'Pending'").fetchone()[0],
        # Revenue counts every order that has not been cancelled.
        "total_revenue": conn.execute(
            "SELECT COALESCE(SUM(total_amount), 0) FROM orders WHERE status != 'Cancelled'").fetchone()[0],
    }


@app.route("/admin/api/data")
@admin_api_required
def admin_data():
    with db() as conn:
        summary = _summary(conn)
        orders = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ?",
                              (ADMIN_LIST_LIMIT,)).fetchall()
        users = conn.execute("SELECT id, name, email_or_phone, created_at FROM users "
                             "ORDER BY id DESC LIMIT ?", (ADMIN_LIST_LIMIT,)).fetchall()
    return jsonify({"status": "success", "summary": summary, "limit": ADMIN_LIST_LIMIT,
                    "orders": [_order_dict(r) for r in orders],
                    "users": [dict(u) for u in users]})


@app.route("/admin/api/orders/<int:order_id>/status", methods=["POST"])
@admin_api_required
def admin_update_status(order_id):
    data = request.get_json(silent=True) or {}
    new_status = data.get("status")
    if new_status not in ORDER_STATUSES:
        return error("Status must be one of: " + ", ".join(ORDER_STATUSES) + ".")
    with db() as conn:
        cur = conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
        if cur.rowcount == 0:
            return error("Order not found.", 404)
        row = conn.execute("SELECT id, order_code, status FROM orders WHERE id = ?", (order_id,)).fetchone()
        summary = _summary(conn)
    return jsonify({"status": "success", "order": dict(row), "summary": summary})


def _csv_safe(value):
    """Neutralise spreadsheet formula injection: customer-supplied text such as
    '=HYPERLINK(...)' must not run when the admin opens the file in Excel."""
    if isinstance(value, str) and value and value[0] in "=+-@\t\r":
        return "'" + value
    return value


@app.route("/admin/export.csv")
@admin_page_required
def admin_export():
    with db() as conn:
        orders = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
        users = conn.execute("SELECT id, name, email_or_phone, created_at FROM users ORDER BY id").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ORDERS"])
    w.writerow(["order_code", "created_at_utc", "status", "customer_name", "phone", "shipping_address",
                "items", "subtotal", "delivery_charge", "total_amount", "payment_method",
                "transaction_id", "user_id", "items_json"])
    for r in orders:
        o = _order_dict(r)
        items_txt = "; ".join(f"{i.get('name')} x{i.get('qty')} @{i.get('unit_price')}" for i in o["items"])
        w.writerow([_csv_safe(v) for v in (
            o["order_code"], o["created_at"], o["status"], o["customer_name"], o["phone"],
            o["shipping_address"], items_txt, o["subtotal"], o["delivery_charge"], o["total_amount"],
            o["payment_method"], o["transaction_id"] or "", o["user_id"], r["items_json"])])
    w.writerow([])
    w.writerow(["USERS"])
    w.writerow(["id", "name", "email_or_phone", "created_at_utc"])
    for u in users:
        w.writerow([_csv_safe(v) for v in (u["id"], u["name"], u["email_or_phone"], u["created_at"])])
    filename = "style_canvas_export_%s.csv" % datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    # BOM so Excel opens ৳ and Bengali names correctly.
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
