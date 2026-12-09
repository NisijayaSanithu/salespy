from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
import os
from pathlib import Path
import re
import secrets
import smtplib
import sys
import time
import traceback
from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, request, send_from_directory, session
import pymysql
from pymysql.cursors import DictCursor
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dashboard_routes import dashboard_bp, ensure_dashboard_tables

BASE_DIR = BACKEND_DIR.parent
PROJECT_ROOT = BASE_DIR.parent
FRONTEND_DIR = BASE_DIR / "frontend"

if (BASE_DIR / ".env").is_file():
    load_dotenv(BASE_DIR / ".env")
else:
    load_dotenv(PROJECT_ROOT / ".env")

app = Flask(__name__, static_folder=str(FRONTEND_DIR), static_url_path="/static")

IS_PRODUCTION = (
    os.getenv("APP_ENV", "development").lower() == "production"
    or os.getenv("VERCEL") == "1"  # Vercel sets this automatically
)

app.secret_key = os.getenv("FLASK_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("FLASK_SECRET_KEY is not set. Add it to your .env file.")

app.config.update(
    SESSION_COOKIE_NAME="salespilot_customer_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
)

if IS_PRODUCTION:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address

    limiter = Limiter(get_remote_address, app=app, storage_uri="memory://")
except ImportError:
    class _NoLimiter:
        def limit(self, *args, **kwargs):
            return lambda fn: fn

    limiter = _NoLimiter()

app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024  # Vercel rejects bodies above ~4.5 MB anyway
app.register_blueprint(dashboard_bp)

_schema_ready = False


@app.before_request
def _ensure_schema_once():
    """init_db() used to run only with `python app.py`; on Vercel/gunicorn it never ran."""
    global _schema_ready
    if _schema_ready or request.path.startswith("/static"):
        return None
    try:
        init_db()
        _schema_ready = True
    except Exception:
        app.logger.exception("Database setup failed")
    return None

MYSQL_HOST = os.getenv("AIVEN_MYSQL_HOST", "YOUR_AIVEN_HOST")
MYSQL_PORT = int(os.getenv("AIVEN_MYSQL_PORT", "24347"))
MYSQL_USER = os.getenv("AIVEN_MYSQL_USER", "avnadmin")
MYSQL_PASSWORD = os.getenv("AIVEN_MYSQL_PASSWORD", "YOUR_AIVEN_PASSWORD")
MYSQL_DB = os.getenv("AIVEN_MYSQL_DB", "defaultdb")
MYSQL_CA_PATH = os.getenv("AIVEN_MYSQL_CA", "")

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM = (os.getenv("SMTP_FROM", "") or SMTP_USER).strip()
OTP_DEV_MODE = os.getenv("OTP_DEV_MODE", "0").strip() == "1"
OTP_TTL_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_SECONDS = 60


@app.errorhandler(429)
def too_many_requests(_exc):
    return jsonify({
        "ok": False,
        "retry_after": 60,
        "message": "Too many attempts. Please wait 60 seconds and try again.",
    }), 429


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if isinstance(exc, HTTPException):
        return exc

    print("\n" + "=" * 60, flush=True)
    print(f"[500 ERROR] {request.method} {request.path}", flush=True)
    traceback.print_exc()
    print("=" * 60 + "\n", flush=True)

    if request.path.startswith("/api/"):
        return jsonify({
            "ok": False,
            "message": "Something went wrong on the server. Please try again.",
        }), 500

    return f"Internal Server Error ({type(exc).__name__}): {exc}", 500


def _resolve_ca_path() -> str:
    if not MYSQL_CA_PATH:
        return ""
    # The .env path may be a Windows path (C:\\...\\ca.pem). On a server only the file name matters.
    name = re.split(r"[\\/]", MYSQL_CA_PATH)[-1]
    for candidate in (
        Path(MYSQL_CA_PATH),
        BASE_DIR / MYSQL_CA_PATH,
        PROJECT_ROOT / MYSQL_CA_PATH,
        BACKEND_DIR / MYSQL_CA_PATH,
        BASE_DIR / name,
        BACKEND_DIR / name,
        PROJECT_ROOT / name,
    ):
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def get_db():
    ca_file = _resolve_ca_path()
    # Aiven requires TLS. Without a CA file we still encrypt (no certificate check) instead of failing.
    ssl_config = {"ca": ca_file} if ca_file else {"fake_flag_to_enable_tls": True}
    return pymysql.connect(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DB,
        charset="utf8mb4",
        cursorclass=DictCursor,
        ssl=ssl_config,
        autocommit=False,
    )


def init_db():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS businesses (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    business_name VARCHAR(120) NOT NULL,
                    owner_name VARCHAR(120) NOT NULL,
                    gender VARCHAR(24) NOT NULL DEFAULT 'Prefer not to say',
                    category VARCHAR(80) NOT NULL,
                    phone VARCHAR(20) NOT NULL UNIQUE,
                    store_address VARCHAR(255) NOT NULL UNIQUE,
                    email VARCHAR(160) NULL UNIQUE,
                    avatar_style VARCHAR(32) NOT NULL DEFAULT 'cartoon_1',
                    password_hash VARCHAR(255) NOT NULL,
                    last_login_at DATETIME NULL,
                    account_status VARCHAR(20) NOT NULL DEFAULT 'Active',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )
            cur.execute("SHOW COLUMNS FROM businesses LIKE 'gender'")
            if not cur.fetchone():
                cur.execute(
                    "ALTER TABLE businesses "
                    "ADD COLUMN gender VARCHAR(24) NOT NULL DEFAULT 'Prefer not to say' AFTER owner_name"
                )

            cur.execute("SHOW COLUMNS FROM businesses LIKE 'account_status'")
            if not cur.fetchone():
                cur.execute(
                    "ALTER TABLE businesses "
                    "ADD COLUMN account_status VARCHAR(20) NOT NULL DEFAULT 'Active' AFTER last_login_at"
                )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS rate_limits (
                    rl_key VARCHAR(120) PRIMARY KEY,
                    hits INT NOT NULL DEFAULT 0,
                    window_start DOUBLE NOT NULL DEFAULT 0
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS password_resets (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    business_id INT NOT NULL,
                    otp_hash VARCHAR(255) NOT NULL,
                    expires_at DATETIME NOT NULL,
                    attempts INT NOT NULL DEFAULT 0,
                    used TINYINT(1) NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL,
                    INDEX idx_reset_business (business_id),
                    CONSTRAINT fk_reset_business
                        FOREIGN KEY (business_id) REFERENCES businesses(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )
        conn.commit()
    finally:
        conn.close()

    ensure_dashboard_tables()


def rate_limited(bucket: str, limit: int, window_seconds: int):
    """Database-backed rate limit (works across Vercel instances, unlike in-memory limits).

    Returns None when the request may continue, or a ready 429 response when the limit is hit.
    If the database is unreachable it lets the request through (the DB error will surface later).
    """
    key = f"{bucket}:{request.remote_addr or 'unknown'}"[:120]
    now = time.time()
    try:
        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO rate_limits (rl_key, hits, window_start) VALUES (%s, 1, %s)
                    ON DUPLICATE KEY UPDATE
                        hits = IF(%s - window_start >= %s, 1, hits + 1),
                        window_start = IF(%s - window_start >= %s, %s, window_start)
                    """,
                    (key, now, now, window_seconds, now, window_seconds, now),
                )
                cur.execute("SELECT hits, window_start FROM rate_limits WHERE rl_key = %s", (key,))
                row = cur.fetchone() or {"hits": 1, "window_start": now}
            conn.commit()
        finally:
            conn.close()
    except Exception:
        app.logger.warning("rate_limited(): database unavailable, skipping limit")
        return None

    if int(row["hits"]) > limit:
        wait = max(1, int(window_seconds - (now - float(row["window_start"]))) + 1)
        return jsonify({
            "ok": False,
            "retry_after": wait,
            "message": f"Too many attempts. Please wait {wait} seconds and try again.",
        }), 429
    return None


def normalize_phone(raw_phone: str) -> str | None:
    digits = re.sub(r"\D", "", raw_phone or "")
    if digits.startswith("0094"):
        digits = digits[4:]
    elif digits.startswith("94"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 9 and digits.startswith("7"):
        return "+94" + digits
    return None


def normalize_email(raw_email: str | None) -> str | None:
    cleaned = (raw_email or "").strip().lower()
    if not cleaned:
        return None
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cleaned):
        return "__INVALID__"
    return cleaned


def resolve_category(raw_category: str, raw_other_category: str | None) -> str | None:
    category = (raw_category or "").strip()
    other_category = (raw_other_category or "").strip()
    if not category:
        return None
    if category == "Other Retail":
        return other_category or None
    return category


def wants_json_response() -> bool:
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return (
        best == "application/json"
        and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]
    ) or request.headers.get("X-Requested-With") == "XMLHttpRequest"


def get_current_business() -> dict | None:
    business_id = session.get("business_id")
    if not business_id:
        return None

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, business_name, owner_name, gender, category, phone,
                       store_address, email, avatar_style, last_login_at, account_status
                FROM businesses
                WHERE id = %s
                """,
                (business_id,),
            )
            business = cur.fetchone()
    finally:
        conn.close()

    if not business or (business.get("account_status") or "Active").strip().lower() == "suspended":
        session.clear()
        return None

    return business


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        business = get_current_business()
        if not business:
            if wants_json_response():
                return jsonify({"ok": False, "message": "Authentication required."}), 401
            return redirect("/#login")
        return fn(business, *args, **kwargs)

    return wrapper


def smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM)


def _send_email_message(msg: EmailMessage) -> None:
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)


def _get_current_commission_rate_pct() -> str:
    try:
        default_rate = max(0.0, min(float(os.getenv("ADMIN_COMMISSION_RATE", "0.02")), 1.0))
    except ValueError:
        default_rate = 0.02

    rate = default_rate
    conn = None
    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute("SELECT setting_value FROM platform_settings WHERE setting_key = 'commission_rate' LIMIT 1")
            row = cur.fetchone()
            if row and row.get("setting_value") is not None:
                rate = max(0.0, min(float(row["setting_value"]), 1.0))
    except Exception:
        pass
    finally:
        if conn:
            conn.close()

    return f"{round(rate * 100, 2):g}"


def send_welcome_email(to_email: str, business_name: str, owner_name: str, rate_pct: str) -> None:
    if not smtp_configured():
        return
    msg = EmailMessage()
    msg["Subject"] = f"Thank you for registering with SalesPilot — {business_name}"
    msg["From"] = SMTP_FROM
    msg["To"] = to_email
    msg.set_content(
        f"Hello {owner_name},\n\n"
        f"Thank you for registering {business_name} with SalesPilot!\n\n"
        f"Your registration fee is free. Your isolated business workspace is ready for tracking "
        f"daily sales, purchases, and analytics.\n\n"
        f"Please note that a {rate_pct}% monthly platform commission applies on recorded monthly sales "
        f"and can be settled via Online Card Payment or Bank Slip upload inside the Payments tab of your portal.\n\n"
        f"Thank you for registering with us.\n\n"
        f"Regards,\n"
        f"SalesPilot Team"
    )
    _send_email_message(msg)


@app.get("/")
def index():
    return send_from_directory(FRONTEND_DIR, "SalesPilot.html")


@app.get("/api/public/commission-rate")
def public_commission_rate():
    return jsonify({
        "ok": True,
        "commission_rate_pct": _get_current_commission_rate_pct(),
    }), 200


@app.get("/<path:filename>")
def frontend_assets(filename: str):
    file_path = FRONTEND_DIR / filename
    if file_path.is_file():
        return send_from_directory(FRONTEND_DIR, filename)
    if "." in filename:
        return jsonify({"ok": False, "message": f"File not found: {filename}"}), 404
    return send_from_directory(FRONTEND_DIR, "SalesPilot.html")


@app.post("/api/register")
@limiter.limit("5 per minute")
def register():
    blocked = rate_limited("register", 5, 60)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}

    business_name = (data.get("business_name") or "").strip()
    owner_name = (data.get("owner_name") or "").strip()
    gender = (data.get("gender") or "Prefer not to say").strip()[:24]
    category = resolve_category(data.get("category") or "", data.get("other_category"))
    phone = normalize_phone(data.get("phone") or "")
    store_address = (data.get("store_address") or "").strip()
    email = normalize_email(data.get("email"))
    password = data.get("password") or ""
    avatar_style = (data.get("avatar_style") or "cartoon_1").strip()

    if not business_name or not owner_name or not category or not store_address:
        return jsonify({"ok": False, "message": "Please complete all required business fields."}), 400

    if not phone:
        return jsonify({"ok": False, "message": "Enter a valid Sri Lankan mobile number starting with +94 (e.g. +94712345678)."}), 400

    if not email:
        return jsonify({"ok": False, "message": "A business email is required so you can recover your password."}), 400

    if email == "__INVALID__":
        return jsonify({"ok": False, "message": "Please enter a valid email address."}), 400

    if len(password) < 8:
        return jsonify({"ok": False, "message": "Password must be at least 8 digits/characters."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM businesses WHERE phone = %s LIMIT 1", (phone,))
            if cur.fetchone():
                return jsonify({"ok": False, "message": "This phone number already exists in another registered business."}), 409

            if email:
                cur.execute("SELECT id FROM businesses WHERE LOWER(email) = %s LIMIT 1", (email,))
                if cur.fetchone():
                    return jsonify({"ok": False, "message": "This email address already exists in another registered business."}), 409

            cur.execute("SELECT id FROM businesses WHERE LOWER(TRIM(store_address)) = LOWER(TRIM(%s)) LIMIT 1", (store_address,))
            if cur.fetchone():
                return jsonify({"ok": False, "message": "This store address already exists in another registered business."}), 409

            password_hash = generate_password_hash(password)
            cur.execute(
                """
                INSERT INTO businesses (
                    business_name, owner_name, gender, category, phone, store_address, email, avatar_style, password_hash
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (business_name, owner_name, gender, category, phone, store_address, email, avatar_style, password_hash),
            )
            business_id = cur.lastrowid
        conn.commit()
    except pymysql.err.IntegrityError as exc:
        conn.rollback()
        err_text = str(exc).lower()
        if "email" in err_text:
            msg = "This email address already exists."
        elif "phone" in err_text:
            msg = "This phone number already exists."
        elif "store_address" in err_text or "address" in err_text:
            msg = "This store address already exists."
        else:
            msg = "A business account with these unique details already exists."
        return jsonify({"ok": False, "message": msg}), 409
    finally:
        conn.close()

    if email:
        try:
            rate_pct = _get_current_commission_rate_pct()
            send_welcome_email(email, business_name, owner_name, rate_pct)
        except Exception as exc:
            app.logger.error("Welcome email failed: %s", exc)

    return jsonify({
        "ok": True,
        "message": f"Account created for {business_name}. Thank you for registering with us! You can now sign in.",
        "business": {
            "id": business_id,
            "business_name": business_name,
            "owner_name": owner_name,
            "gender": gender,
            "category": category,
            "phone": phone,
            "store_address": store_address,
            "email": email,
            "avatar_style": avatar_style,
        },
    }), 201


@app.post("/api/login")
@limiter.limit("5 per minute; 30 per hour")
def login():
    blocked = rate_limited("login", 5, 60) or rate_limited("login-hour", 30, 3600)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    identifier = (data.get("identifier") or "").strip()
    password = data.get("password") or ""

    if not identifier or not password:
        return jsonify({"ok": False, "message": "Please enter your email/phone number and password."}), 400

    if len(password) < 8:
        return jsonify({"ok": False, "message": "Password must be at least 8 digits/characters."}), 400

    normalized_phone = normalize_phone(identifier)
    normalized_email = identifier.lower()

    conn = get_db()
    try:
        with conn.cursor() as cur:
            if normalized_phone:
                cur.execute(
                    """
                    SELECT id, business_name, owner_name, gender, category, phone,
                           store_address, email, avatar_style, password_hash, account_status
                    FROM businesses
                    WHERE phone = %s OR LOWER(email) = %s
                    LIMIT 1
                    """,
                    (normalized_phone, normalized_email),
                )
            else:
                cur.execute(
                    """
                    SELECT id, business_name, owner_name, gender, category, phone,
                           store_address, email, avatar_style, password_hash, account_status
                    FROM businesses
                    WHERE LOWER(email) = %s
                    LIMIT 1
                    """,
                    (normalized_email,),
                )
            user = cur.fetchone()

            if user and check_password_hash(user["password_hash"], password):
                if (user.get("account_status") or "Active").strip().lower() == "suspended":
                    return jsonify({
                        "ok": False,
                        "message": "Your account has been suspended due to strategic/administrative situations. Please contact SalesPilot Admin at +94750222387.",
                    }), 403

                cur.execute(
                    "UPDATE businesses SET last_login_at = %s WHERE id = %s",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user["id"]),
                )
                conn.commit()
    finally:
        conn.close()

    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"ok": False, "message": "Invalid email/phone number or password."}), 401

    session.clear()
    session["business_id"] = user["id"]
    session["business_name"] = user["business_name"]

    return jsonify({
        "ok": True,
        "redirect_url": "/dashboard",
        "message": f"Welcome back, {user['business_name']}.",
        "business": {
            "id": user["id"],
            "business_name": user["business_name"],
            "owner_name": user["owner_name"],
            "gender": user.get("gender") or "Prefer not to say",
            "category": user["category"],
            "phone": user["phone"],
            "store_address": user["store_address"],
            "email": user["email"],
            "avatar_style": user.get("avatar_style") or "cartoon_1",
        },
    }), 200


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def find_business_by_identifier(cur, identifier: str) -> dict | None:
    normalized_phone = normalize_phone(identifier)
    normalized_email = identifier.strip().lower()
    if normalized_phone:
        cur.execute(
            "SELECT id, business_name, email, phone FROM businesses WHERE phone = %s OR LOWER(email) = %s LIMIT 1",
            (normalized_phone, normalized_email),
        )
    else:
        cur.execute(
            "SELECT id, business_name, email, phone FROM businesses WHERE LOWER(email) = %s LIMIT 1",
            (normalized_email,),
        )
    return cur.fetchone()


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:2]}***@{domain}"


def send_otp_email(to_email: str, otp: str, business_name: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = "SalesPilot password reset code"
    msg["From"] = SMTP_FROM
    msg["To"] = to_email
    msg.set_content(
        f"Hello {business_name},\n\n"
        f"Your SalesPilot verification code is: {otp}\n\n"
        f"It expires in {OTP_TTL_MINUTES} minutes. If you did not request a password reset, ignore this email.\n"
    )
    _send_email_message(msg)


def deliver_otp(account: dict, otp: str) -> tuple[bool, str]:
    email = account.get("email")
    if email and smtp_configured():
        try:
            send_otp_email(email, otp, account["business_name"])
            return True, f"A 6-digit verification code was sent to {mask_email(email)}."
        except Exception as exc:
            app.logger.error("OTP email failed: %s", exc)
            if not OTP_DEV_MODE:
                return False, "Could not send the verification email. Please try again later."
    if OTP_DEV_MODE:
        print(f"[DEV OTP] {account['business_name']} ({account.get('phone')}): {otp}", flush=True)
        return True, "Demo mode: the verification code was printed in the server console."
    if not email:
        return False, "This account has no email address, so a code cannot be sent. Please contact support."
    return False, "Email service is not configured on the server."


@app.post("/api/recover/request")
@limiter.limit("3 per minute")
def recover_request():
    blocked = rate_limited("recover", 3, 60)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    identifier = (data.get("identifier") or "").strip()
    if not identifier:
        return jsonify({"ok": False, "message": "Please enter your registered phone number or email."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            account = find_business_by_identifier(cur, identifier)
            if not account:
                # Same answer as success so attackers cannot discover which numbers/emails are registered.
                return jsonify({
                    "ok": True,
                    "message": "If an account exists, a 6-digit verification code has been sent to its email.",
                    "expires_in_minutes": OTP_TTL_MINUTES,
                }), 200

            cur.execute(
                "SELECT created_at FROM password_resets WHERE business_id = %s ORDER BY id DESC LIMIT 1",
                (account["id"],),
            )
            last = cur.fetchone()
            if last:
                wait = OTP_RESEND_SECONDS - int((utc_now() - last["created_at"]).total_seconds())
                if wait > 0:
                    return jsonify({
                        "ok": False,
                        "retry_after": wait,
                        "message": f"Please wait {wait} seconds before requesting another code.",
                    }), 429

            otp = f"{secrets.randbelow(10 ** 6):06d}"
            now = utc_now()
            cur.execute("UPDATE password_resets SET used = 1 WHERE business_id = %s AND used = 0", (account["id"],))
            cur.execute(
                "INSERT INTO password_resets (business_id, otp_hash, expires_at, created_at) VALUES (%s, %s, %s, %s)",
                (account["id"], generate_password_hash(otp), now + timedelta(minutes=OTP_TTL_MINUTES), now),
            )
            reset_id = cur.lastrowid
        conn.commit()

        sent, message = deliver_otp(account, otp)
        if not sent:
            with conn.cursor() as cur:
                cur.execute("UPDATE password_resets SET used = 1 WHERE id = %s", (reset_id,))
            conn.commit()
            return jsonify({"ok": False, "message": message}), 503
    finally:
        conn.close()

    return jsonify({"ok": True, "message": message, "expires_in_minutes": OTP_TTL_MINUTES}), 200


@app.post("/api/recover/reset")
def recover_reset():
    blocked = rate_limited("recover-reset", 10, 60)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    identifier = (data.get("identifier") or "").strip()
    otp = (data.get("otp") or "").strip()
    new_password = data.get("new_password") or ""
    confirm_password = data.get("confirm_password") or ""

    if not identifier:
        return jsonify({"ok": False, "message": "Please enter your registered phone number or email."}), 400
    if not re.fullmatch(r"\d{6}", otp):
        return jsonify({"ok": False, "message": "Enter the 6-digit verification code."}), 400
    if len(new_password) < 8:
        return jsonify({"ok": False, "message": "New password must be at least 8 digits/characters."}), 400
    if new_password != confirm_password:
        return jsonify({"ok": False, "message": "New password and confirm password do not match."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            account = find_business_by_identifier(cur, identifier)
            if not account:
                return jsonify({"ok": False, "message": "This code has expired or was not requested. Please request a new code."}), 400

            cur.execute(
                """
                SELECT id, otp_hash, expires_at, attempts
                FROM password_resets
                WHERE business_id = %s AND used = 0
                ORDER BY id DESC LIMIT 1
                """,
                (account["id"],),
            )
            reset = cur.fetchone()
            if not reset or reset["expires_at"] < utc_now():
                return jsonify({"ok": False, "message": "This code has expired or was not requested. Please request a new code."}), 400

            if reset["attempts"] >= OTP_MAX_ATTEMPTS:
                cur.execute("UPDATE password_resets SET used = 1 WHERE id = %s", (reset["id"],))
                conn.commit()
                return jsonify({"ok": False, "message": "Too many wrong attempts. Please request a new code."}), 429

            if not check_password_hash(reset["otp_hash"], otp):
                cur.execute("UPDATE password_resets SET attempts = attempts + 1 WHERE id = %s", (reset["id"],))
                conn.commit()
                left = OTP_MAX_ATTEMPTS - reset["attempts"] - 1
                return jsonify({"ok": False, "message": f"Incorrect verification code. {max(left, 0)} attempt(s) left."}), 400

            cur.execute(
                "UPDATE businesses SET password_hash = %s WHERE id = %s",
                (generate_password_hash(new_password), account["id"]),
            )
            cur.execute("UPDATE password_resets SET used = 1 WHERE business_id = %s", (account["id"],))
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True, "message": "Password updated. Please sign in with your new password."}), 200


@app.post("/api/logout")
def logout():
    session.clear()
    if wants_json_response():
        return jsonify({"ok": True, "message": "Logged out successfully."}), 200
    return redirect("/#login")


if __name__ == "__main__":
    init_db()
    app.run(host="127.0.0.1", port=5000, debug=os.getenv("FLASK_DEBUG", "0") == "1")