from datetime import datetime, timedelta
from email.message import EmailMessage
import hmac
import os
from pathlib import Path
import re
import secrets
import smtplib
import sys
import threading
import time
from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
import pymysql
from pymysql.cursors import DictCursor

BACKEND_DIR = Path(__file__).resolve().parent
ADMIN_ROOT = BACKEND_DIR.parent
PROJECT_ROOT = ADMIN_ROOT.parent
FRONTEND_DIR = ADMIN_ROOT / "frontend"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

for env_candidate in (ADMIN_ROOT / ".env", PROJECT_ROOT / ".env", PROJECT_ROOT / "Customer UI" / ".env"):
    if env_candidate.is_file():
        load_dotenv(env_candidate)
        break

app = Flask(__name__, static_folder=str(FRONTEND_DIR), static_url_path="/admin-static")

IS_PRODUCTION = (
    os.getenv("APP_ENV", "development").lower() == "production"
    or os.getenv("VERCEL") == "1"  # Vercel sets this automatically
)

app.secret_key = os.getenv("ADMIN_SECRET_KEY") or os.getenv("FLASK_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("ADMIN_SECRET_KEY is not set. Add it to your .env / Vercel environment variables.")
app.config.update(
    SESSION_COOKIE_NAME="salespilot_admin_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),  # signed out after 30 idle minutes
)

# New value each time the app starts on your PC, so an old browser cookie no longer counts.
# Fixed when hosted, because Vercel runs several copies of the app.
BOOT_ID = "hosted" if IS_PRODUCTION else secrets.token_hex(8)

if IS_PRODUCTION:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

MYSQL_HOST = os.getenv("AIVEN_MYSQL_HOST", "YOUR_AIVEN_HOST")
MYSQL_PORT = int(os.getenv("AIVEN_MYSQL_PORT", "24347"))
MYSQL_USER = os.getenv("AIVEN_MYSQL_USER", "avnadmin")
MYSQL_PASSWORD = os.getenv("AIVEN_MYSQL_PASSWORD", "YOUR_AIVEN_PASSWORD")
MYSQL_DB = os.getenv("AIVEN_MYSQL_DB", "defaultdb")
MYSQL_CA_PATH = os.getenv("AIVEN_MYSQL_CA", "")

ADMIN_EMAIL = (os.getenv("ADMIN_EMAIL") or "admin@salespilot.lk").strip().lower()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD") or ""
ADMIN_PASSWORD_HASH = (os.getenv("ADMIN_PASSWORD_HASH") or "").strip()
if not ADMIN_PASSWORD and not ADMIN_PASSWORD_HASH:
    raise RuntimeError("Set ADMIN_PASSWORD_HASH (recommended) or ADMIN_PASSWORD in your environment.")

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM = (os.getenv("SMTP_FROM", "") or SMTP_USER).strip()

# Power BI admin report (filter pane & nav bar hidden)
POWERBI_ADMIN_URL = os.getenv("POWERBI_ADMIN_URL") or (
    "https://app.powerbi.com/reportEmbed?reportId=6213634d-0851-4a4a-b105-763465361f00&autoAuth=true&ctid=44e3cf94-19c9-4e32-96c3-14f5bf01391a&actionBarEnabled=true&filterPaneEnabled=false&navContentPaneEnabled=false"
)


def _resolve_ca_path() -> str:
    if not MYSQL_CA_PATH:
        return ""
    # The .env path may be a Windows path; on a server only the file name matters.
    name = re.split(r"[\\/]", MYSQL_CA_PATH)[-1]
    for p in (
        Path(MYSQL_CA_PATH),
        ADMIN_ROOT / MYSQL_CA_PATH,
        PROJECT_ROOT / MYSQL_CA_PATH,
        BACKEND_DIR / MYSQL_CA_PATH,
        ADMIN_ROOT / name,
        BACKEND_DIR / name,
        PROJECT_ROOT / name,
    ):
        try:
            if p.is_file():
                return str(p)
        except OSError:
            continue
    return ""


def get_db():
    ca = _resolve_ca_path()
    # Aiven requires TLS. Without a CA file we still encrypt instead of failing.
    ssl_cfg = {"ca": ca} if ca else {"fake_flag_to_enable_tls": True}
    return pymysql.connect(
        host=MYSQL_HOST,
        port=MYSQL_PORT,
        user=MYSQL_USER,
        password=MYSQL_PASSWORD,
        database=MYSQL_DB,
        charset="utf8mb4",
        cursorclass=DictCursor,
        ssl=ssl_cfg,
        autocommit=False,
    )


def _default_rate() -> float:
    try:
        return max(0.0, min(float(os.getenv("ADMIN_COMMISSION_RATE", "0.02")), 1.0))
    except ValueError:
        return 0.02


def _get_commission_rate(cur) -> float:
    try:
        cur.execute("SELECT setting_value FROM platform_settings WHERE setting_key = 'commission_rate' LIMIT 1")
        row = cur.fetchone()
        if row and row.get("setting_value") is not None:
            return max(0.0, min(float(row["setting_value"]), 1.0))
    except Exception:
        pass
    return _default_rate()


def ensure_admin_schema():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW COLUMNS FROM businesses LIKE 'account_status'")
            if not cur.fetchone():
                cur.execute(
                    "ALTER TABLE businesses ADD COLUMN account_status VARCHAR(20) NOT NULL DEFAULT 'Active' AFTER last_login_at"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_settings (
                    setting_key VARCHAR(64) PRIMARY KEY,
                    setting_value VARCHAR(128) NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )
            cur.execute(
                "INSERT IGNORE INTO platform_settings (setting_key, setting_value) VALUES ('commission_rate', %s)",
                (str(_default_rate()),),
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS payments (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    business_id INT NOT NULL,
                    payment_month CHAR(7) NOT NULL,
                    amount DECIMAL(14, 2) NOT NULL,
                    payment_type ENUM('Card', 'Bank Slip') NOT NULL,
                    card_last4 VARCHAR(4) NULL,
                    slip_filename VARCHAR(255) NULL,
                    slip_mime VARCHAR(80) NULL,
                    slip_url TEXT NULL,
                    status ENUM('Pending', 'Verified', 'Rejected') NOT NULL DEFAULT 'Pending',
                    admin_note VARCHAR(255) NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_pay_biz (business_id),
                    INDEX idx_pay_status (status),
                    CONSTRAINT fk_pay_business
                        FOREIGN KEY (business_id) REFERENCES businesses(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )
            cur.execute("SHOW COLUMNS FROM payments LIKE 'slip_url'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE payments ADD COLUMN slip_url TEXT NULL AFTER slip_mime")
        conn.commit()
    finally:
        conn.close()


def send_mail_message(to_email: str, subject: str, body: str, attachment=None) -> tuple[bool, str]:
    if not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM):
        return False, "SMTP email settings are not configured in .env."
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM
    msg["To"] = to_email
    msg.set_content(body)
    if attachment:
        filename, data, mime = attachment
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as s:
                s.login(SMTP_USER, SMTP_PASSWORD)
                s.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
                s.starttls()
                s.login(SMTP_USER, SMTP_PASSWORD)
                s.send_message(msg)
        return True, "Email sent successfully."
    except Exception as exc:
        return False, f"Failed to send email: {exc}"


def send_bulk_mail(messages: list[tuple[str, str, str]]) -> int:
    """Send many emails over ONE SMTP connection (much faster than one login per email)."""
    if not messages or not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM):
        return 0
    sent = 0
    try:
        smtp_cls = smtplib.SMTP_SSL if SMTP_PORT == 465 else smtplib.SMTP
        with smtp_cls(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            if SMTP_PORT != 465:
                server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            for to_email, subject, body in messages:
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = SMTP_FROM
                msg["To"] = to_email
                msg.set_content(body)
                try:
                    server.send_message(msg)
                    sent += 1
                except Exception:
                    app.logger.warning("Could not email %s", to_email)
    except Exception as exc:
        app.logger.warning("Bulk email failed: %s", exc)
    return sent


def _verify_admin_password(raw_pw: str) -> bool:
    if ADMIN_PASSWORD_HASH:
        try:
            return check_password_hash(ADMIN_PASSWORD_HASH, raw_pw)
        except Exception:
            return False
    return hmac.compare_digest(raw_pw.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))


_schema_ready = False


@app.before_request
def _ensure_schema_once():
    """ensure_admin_schema() used to run only with `python admin_app.py`; on Vercel it never ran."""
    global _schema_ready
    if _schema_ready or request.path.startswith("/admin-static"):
        return None
    try:
        ensure_admin_schema()
        _schema_ready = True
    except Exception:
        app.logger.exception("Database setup failed")
    return None


def _is_admin_logged_in() -> bool:
    return bool(session.get("admin_logged_in")) and session.get("boot_id") == BOOT_ID


@app.get("/")
@app.get("/admin")
def admin_home():
    if _is_admin_logged_in():
        return send_from_directory(FRONTEND_DIR, "admindashboard.html")
    return send_from_directory(FRONTEND_DIR, "adminlogin.html")


@app.get("/admin/dashboard")
def admin_dashboard_page():
    if not _is_admin_logged_in():
        return redirect("/admin")
    return send_from_directory(FRONTEND_DIR, "admindashboard.html")


@app.get("/<path:filename>")
def admin_assets(filename: str):
    fpath = FRONTEND_DIR / filename
    if fpath.is_file():
        return send_from_directory(FRONTEND_DIR, filename)
    if "." in filename:
        return jsonify({"ok": False, "message": f"File not found: {filename}"}), 404
    return redirect("/admin")


# ---------- Login attempt limit ----------
MAX_LOGIN_ATTEMPTS = int(os.getenv("ADMIN_MAX_ATTEMPTS", "5"))
LOCK_SECONDS = int(os.getenv("ADMIN_LOCK_SECONDS", "300"))
_memory_attempts = {}  # used only if the database cannot be reached
_memory_lock = threading.Lock()


def _next_state(attempts: int, locked_until: float, now: float):
    """Return (attempts, locked_until, seconds_still_locked) after one more try."""
    if locked_until > now:
        return attempts, locked_until, int(locked_until - now) + 1
    if locked_until:  # an old lock has ended, start counting again
        attempts = 0
    attempts += 1
    return attempts, (now + LOCK_SECONDS if attempts >= MAX_LOGIN_ATTEMPTS else 0), 0


def _attempts_db(key: str, action: str):
    """action: 'use' counts one try, 'peek' only reads, 'clear' resets."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS admin_login_attempts ("
                "ip VARCHAR(64) PRIMARY KEY, attempts INT NOT NULL DEFAULT 0, "
                "locked_until DOUBLE NOT NULL DEFAULT 0)"
            )
            if action == "clear":
                cur.execute("DELETE FROM admin_login_attempts WHERE ip=%s", (key,))
                conn.commit()
                return 0, 0
            if action == "use":
                cur.execute("INSERT INTO admin_login_attempts (ip) VALUES (%s) ON DUPLICATE KEY UPDATE ip=ip", (key,))
            cur.execute("SELECT attempts, locked_until FROM admin_login_attempts WHERE ip=%s FOR UPDATE", (key,))
            row = cur.fetchone() or {"attempts": 0, "locked_until": 0}
            now = time.time()
            if action == "peek":
                conn.commit()
                return row["attempts"], max(0, int(row["locked_until"] - now) + 1) if row["locked_until"] > now else 0
            attempts, until, wait = _next_state(row["attempts"], row["locked_until"], now)
            cur.execute("UPDATE admin_login_attempts SET attempts=%s, locked_until=%s WHERE ip=%s", (attempts, until, key))
        conn.commit()
        return attempts, wait
    finally:
        conn.close()


def _login_attempts(action: str):
    key = (request.remote_addr or "unknown")[:64]
    try:
        return _attempts_db(key, action)
    except Exception as exc:
        app.logger.warning("Login limit is using memory, database not available: %s", exc)
    with _memory_lock:
        now = time.time()
        attempts, until = _memory_attempts.get(key, (0, 0))
        if action == "clear":
            _memory_attempts.pop(key, None)
            return 0, 0
        if action == "peek":
            return attempts, int(until - now) + 1 if until > now else 0
        attempts, until, wait = _next_state(attempts, until, now)
        _memory_attempts[key] = (attempts, until)
        return attempts, wait


def _locked_response(seconds: int):
    return jsonify({"ok": False, "retry_after": seconds, "message": "Too many wrong attempts. Sign-in is locked."}), 429


@app.get("/api/admin/login-status")
def admin_login_status():
    _, wait = _login_attempts("peek")
    return jsonify({"ok": True, "retry_after": wait}), 200


@app.post("/api/admin/login")
def admin_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    attempts, wait = _login_attempts("use")
    if wait:
        return _locked_response(wait)

    if email != ADMIN_EMAIL or not _verify_admin_password(password):
        left = MAX_LOGIN_ATTEMPTS - attempts
        if left <= 0:
            return _locked_response(LOCK_SECONDS)
        return jsonify({"ok": False, "message": f"Invalid administrator email or password. Attempts left: {left}."}), 401

    _login_attempts("clear")
    session.clear()
    session.permanent = True
    session["admin_logged_in"] = True
    session["boot_id"] = BOOT_ID
    session["admin_email"] = email
    return jsonify({"ok": True, "redirect_url": "/admin/dashboard", "message": "Signed in to Admin Console."}), 200


@app.post("/api/admin/logout")
def admin_logout():
    session.clear()
    return jsonify({"ok": True, "message": "Signed out."}), 200


@app.get("/api/admin/session")
def admin_session_info():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401
    return jsonify({"ok": True, "admin_email": session.get("admin_email") or ADMIN_EMAIL,
                    "powerbi_url": POWERBI_ADMIN_URL}), 200


@app.get("/api/admin/settings")
def admin_settings_get():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    conn = get_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "admin_email": session.get("admin_email") or ADMIN_EMAIL,
        "commission_rate": rate,
        "commission_rate_pct": round(rate * 100, 2),
        "database": f"Aiven MySQL ({MYSQL_DB})",
        "slip_storage": "Cloudinary",
        "smtp_configured": bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM),
    }), 200


@app.put("/api/admin/settings/commission")
def admin_settings_update_commission():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    try:
        rate_pct = float(data.get("commission_rate_pct"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Enter a valid commission percentage (0 to 100)."}), 400

    if rate_pct < 0 or rate_pct > 100:
        return jsonify({"ok": False, "message": "Commission percentage must be between 0% and 100%."}), 400

    notify_customers = bool(data.get("notify_customers", True))
    new_rate = round(rate_pct / 100.0, 6)

    conn = get_db()
    try:
        with conn.cursor() as cur:
            old_rate = _get_commission_rate(cur)
            cur.execute(
                """
                INSERT INTO platform_settings (setting_key, setting_value)
                VALUES ('commission_rate', %s)
                ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
                """,
                (str(new_rate),),
            )
            cur.execute("SELECT business_name, owner_name, email FROM businesses WHERE email IS NOT NULL AND TRIM(email) != ''")
            recipients = cur.fetchall() if notify_customers else []
        conn.commit()
    finally:
        conn.close()

    sent_count = 0
    if notify_customers and recipients:
        sent_count = send_bulk_mail([
            (
                r["email"].strip(),
                f"SalesPilot Platform Commission Rate Updated ({rate_pct:g}%)",
                f"Dear {r['owner_name']},\n\n"
                f"Please be informed that the SalesPilot monthly platform commission rate has been updated "
                f"from {round(old_rate * 100, 2):g}% to {rate_pct:g}%.\n\n"
                f"You can view your updated commission calculation in the Payments tab of your Business Portal.\n\n"
                f"Regards,\nSalesPilot Administration Team",
            )
            for r in recipients
        ])

    return jsonify({
        "ok": True,
        "commission_rate": new_rate,
        "commission_rate_pct": rate_pct,
        "notified_count": sent_count,
        "message": f"Commission rate updated to {rate_pct:g}%." + (f" Notified {sent_count} business email(s)." if notify_customers else ""),
    }), 200


@app.get("/api/admin/overview")
def admin_overview():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    year = (request.args.get("year") or "").strip()
    if not re.match(r"^\d{4}$", year):
        year = datetime.now().strftime("%Y")

    current_month = datetime.now().strftime("%Y-%m")

    conn = get_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)

            cur.execute("SELECT COUNT(*) AS total_biz FROM businesses")
            total_biz = int((cur.fetchone() or {}).get("total_biz") or 0)

            cur.execute(
                """
                SELECT COUNT(DISTINCT b.id) AS active_biz
                FROM businesses b
                WHERE LOWER(COALESCE(b.account_status, 'Active')) != 'suspended'
                  AND (
                    DATE_FORMAT(b.last_login_at, '%%Y-%%m') = %s
                    OR EXISTS (SELECT 1 FROM sales_records s WHERE s.business_id = b.id AND s.entry_month = %s)
                    OR EXISTS (SELECT 1 FROM purchase_records p WHERE p.business_id = b.id AND p.entry_month = %s)
                  )
                """,
                (current_month, current_month, current_month),
            )
            active_biz = int((cur.fetchone() or {}).get("active_biz") or 0)

            cur.execute(
                "SELECT COALESCE(SUM(total_amount), 0) AS total_sales FROM sales_records WHERE entry_month LIKE %s",
                (f"{year}-%",),
            )
            year_sales = float((cur.fetchone() or {}).get("total_sales") or 0)

            cur.execute(
                "SELECT COALESCE(SUM(total_amount), 0) AS total_purchases FROM purchase_records WHERE entry_month LIKE %s",
                (f"{year}-%",),
            )
            year_purchases = float((cur.fetchone() or {}).get("total_purchases") or 0)

            cur.execute(
                "SELECT COUNT(*) AS pending_slips FROM payments WHERE payment_type = 'Bank Slip' AND status = 'Pending'"
            )
            pending_slips = int((cur.fetchone() or {}).get("pending_slips") or 0)

            cur.execute(
                """
                SELECT m.month_key,
                       COALESCE(s.sales_sum, 0) AS sales_total,
                       COALESCE(p.purchase_sum, 0) AS purchase_total
                FROM (
                    SELECT DISTINCT entry_month AS month_key FROM sales_records WHERE entry_month LIKE %s
                    UNION
                    SELECT DISTINCT entry_month AS month_key FROM purchase_records WHERE entry_month LIKE %s
                ) m
                LEFT JOIN (
                    SELECT entry_month, SUM(total_amount) AS sales_sum
                    FROM sales_records WHERE entry_month LIKE %s GROUP BY entry_month
                ) s ON s.entry_month = m.month_key
                LEFT JOIN (
                    SELECT entry_month, SUM(total_amount) AS purchase_sum
                    FROM purchase_records WHERE entry_month LIKE %s GROUP BY entry_month
                ) p ON p.entry_month = m.month_key
                ORDER BY m.month_key ASC
                """,
                (f"{year}-%", f"{year}-%", f"{year}-%", f"{year}-%"),
            )
            series_rows = cur.fetchall()
    finally:
        conn.close()

    commission_total = round(year_sales * rate, 2)
    monthly_series = [
        {
            "month": r["month_key"],
            "sales": float(r["sales_total"] or 0),
            "purchases": float(r["purchase_total"] or 0),
            "commission": round(float(r["sales_total"] or 0) * rate, 2),
        }
        for r in series_rows
    ]

    return jsonify({
        "ok": True,
        "year": year,
        "current_month": current_month,
        "commission_rate": rate,
        "commission_rate_pct": round(rate * 100, 2),
        "total_businesses": total_biz,
        "active_businesses": active_biz,
        "year_sales": year_sales,
        "year_purchases": year_purchases,
        "commission_total": commission_total,
        "pending_slips": pending_slips,
        "monthly_series": monthly_series,
    }), 200


@app.get("/api/admin/businesses")
def admin_businesses_list():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    search = (request.args.get("search") or "").strip().lower()
    status_filter = (request.args.get("status") or "all").strip().lower()
    current_month = datetime.now().strftime("%Y-%m")

    conn = get_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            cur.execute(
                """
                SELECT b.id, b.business_name, b.owner_name, b.gender, b.category, b.phone,
                       b.store_address, b.email, b.last_login_at, b.account_status, b.created_at,
                       COALESCE(s.m_sales, 0) AS current_month_sales,
                       COALESCE(p.m_purchases, 0) AS current_month_purchases
                FROM businesses b
                LEFT JOIN (
                    SELECT business_id, SUM(total_amount) AS m_sales
                    FROM sales_records WHERE entry_month = %s GROUP BY business_id
                ) s ON s.business_id = b.id
                LEFT JOIN (
                    SELECT business_id, SUM(total_amount) AS m_purchases
                    FROM purchase_records WHERE entry_month = %s GROUP BY business_id
                ) p ON p.business_id = b.id
                ORDER BY b.id DESC
                """,
                (current_month, current_month),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        acct_status = (r.get("account_status") or "Active").strip()
        is_suspended = acct_status.lower() == "suspended"
        if status_filter == "active" and is_suspended:
            continue
        if status_filter == "suspended" and not is_suspended:
            continue

        haystack = f"{r.get('business_name','')} {r.get('owner_name','')} {r.get('email','')} {r.get('phone','')} {r.get('category','')}".lower()
        if search and search not in haystack:
            continue

        m_sales = float(r.get("current_month_sales") or 0)
        items.append({
            "id": r["id"],
            "business_name": r["business_name"],
            "owner_name": r["owner_name"],
            "gender": r.get("gender") or "Prefer not to say",
            "category": r["category"],
            "phone": r["phone"],
            "store_address": r["store_address"],
            "email": r.get("email") or "",
            "last_login_at": str(r["last_login_at"]) if r.get("last_login_at") else "Never",
            "account_status": "Suspended" if is_suspended else "Active",
            "created_at": str(r["created_at"])[:10] if r.get("created_at") else "",
            "current_month_sales": m_sales,
            "current_month_purchases": float(r.get("current_month_purchases") or 0),
            "current_month_commission": round(m_sales * rate, 2),
        })

    return jsonify({"ok": True, "businesses": items}), 200


@app.get("/api/admin/businesses/<int:biz_id>")
def admin_business_detail(biz_id: int):
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    conn = get_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            cur.execute("SELECT * FROM businesses WHERE id = %s", (biz_id,))
            biz = cur.fetchone()
            if not biz:
                return jsonify({"ok": False, "message": "Business not found."}), 404

            cur.execute(
                """
                SELECT entry_month,
                       SUM(sales_cnt) AS sales_count,
                       SUM(sales_sum) AS sales_total,
                       SUM(purchase_cnt) AS purchase_count,
                       SUM(purchase_sum) AS purchase_total
                FROM (
                    SELECT entry_month, COUNT(*) AS sales_cnt, COALESCE(SUM(total_amount), 0) AS sales_sum, 0 AS purchase_cnt, 0 AS purchase_sum
                    FROM sales_records WHERE business_id = %s GROUP BY entry_month
                    UNION ALL
                    SELECT entry_month, 0 AS sales_cnt, 0 AS sales_sum, COUNT(*) AS purchase_cnt, COALESCE(SUM(total_amount), 0) AS purchase_sum
                    FROM purchase_records WHERE business_id = %s GROUP BY entry_month
                ) t
                GROUP BY entry_month
                ORDER BY entry_month DESC
                """,
                (biz_id, biz_id),
            )
            months = cur.fetchall()
    finally:
        conn.close()

    monthly = [
        {
            "month": m["entry_month"],
            "sales_count": int(m.get("sales_count") or 0),
            "sales_total": float(m.get("sales_total") or 0),
            "purchase_count": int(m.get("purchase_count") or 0),
            "purchase_total": float(m.get("purchase_total") or 0),
            "commission": round(float(m.get("sales_total") or 0) * rate, 2),
        }
        for m in months
    ]

    return jsonify({
        "ok": True,
        "business": {
            "id": biz["id"],
            "business_name": biz["business_name"],
            "owner_name": biz["owner_name"],
            "gender": biz.get("gender") or "Prefer not to say",
            "category": biz["category"],
            "phone": biz["phone"],
            "store_address": biz["store_address"],
            "email": biz.get("email") or "",
            "last_login_at": str(biz["last_login_at"]) if biz.get("last_login_at") else "Never",
            "account_status": "Suspended" if (biz.get("account_status") or "Active").lower() == "suspended" else "Active",
            "created_at": str(biz["created_at"])[:19] if biz.get("created_at") else "",
        },
        "monthly": monthly,
    }), 200


@app.put("/api/admin/businesses/<int:biz_id>/status")
def admin_business_status(biz_id: int):
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip().capitalize()
    if new_status not in ("Active", "Suspended"):
        return jsonify({"ok": False, "message": "Status must be Active or Suspended."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE businesses SET account_status = %s WHERE id = %s", (new_status, biz_id))
            if cur.rowcount == 0:
                return jsonify({"ok": False, "message": "Business not found."}), 404
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True, "status": new_status, "message": f"Account status updated to {new_status}."}), 200


@app.get("/api/admin/payments")
def admin_payments_list():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    month_filter = (request.args.get("month") or "").strip()
    year_filter = (request.args.get("year") or "").strip()

    where_clauses = []
    params: list = []
    if re.match(r"^\d{4}-\d{2}$", month_filter):
        where_clauses.append("p.payment_month = %s")
        params.append(month_filter)
    elif re.match(r"^\d{4}$", year_filter):
        where_clauses.append("p.payment_month LIKE %s")
        params.append(f"{year_filter}-%")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    conn = get_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            cur.execute(
                f"""
                SELECT p.id, p.business_id, b.business_name, b.owner_name, b.email,
                       p.payment_month, p.amount, p.payment_type, p.card_last4,
                       p.slip_filename, p.slip_url, p.status, p.admin_note, p.created_at
                FROM payments p
                JOIN businesses b ON b.id = p.business_id
                {where_sql}
                ORDER BY p.created_at DESC, p.id DESC
                """,
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "commission_rate_pct": round(rate * 100, 2),
        "payments": [
            {
                "id": r["id"],
                "business_id": r["business_id"],
                "business_name": r["business_name"],
                "owner_name": r["owner_name"],
                "email": r.get("email") or "",
                "payment_month": r["payment_month"],
                "amount": float(r["amount"] or 0),
                "payment_type": r["payment_type"],
                "card_last4": r.get("card_last4") or "",
                "slip_filename": r.get("slip_filename") or "",
                "slip_url": r.get("slip_url") or "",
                "status": r["status"],
                "admin_note": r.get("admin_note") or "",
                "created_at": str(r["created_at"])[:16],
            }
            for r in rows
        ],
    }), 200


@app.get("/api/admin/payments/unpaid-alert")
def admin_unpaid_alert():
    """Returns businesses that have not paid commission for the given month (or carry-over balance)."""
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    month = (request.args.get("month") or datetime.now().strftime("%Y-%m")).strip()
    if not re.match(r"^\d{4}-\d{2}$", month):
        month = datetime.now().strftime("%Y-%m")

    conn = get_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            cur.execute("SELECT id, business_name, owner_name, email FROM businesses ORDER BY business_name ASC")
            businesses = cur.fetchall()

            cur.execute("SELECT business_id, entry_month, COALESCE(SUM(total_amount), 0) AS s FROM sales_records GROUP BY business_id, entry_month")
            sales_rows = cur.fetchall()

            cur.execute("SELECT business_id, payment_month, COALESCE(SUM(amount), 0) AS p FROM payments WHERE status = 'Verified' GROUP BY business_id, payment_month")
            paid_rows = cur.fetchall()
    finally:
        conn.close()

    sales_by_biz: dict[int, dict[str, float]] = {}
    for s in sales_rows:
        sales_by_biz.setdefault(s["business_id"], {})[s["entry_month"]] = float(s["s"] or 0)

    paid_by_biz: dict[int, dict[str, float]] = {}
    for p in paid_rows:
        paid_by_biz.setdefault(p["business_id"], {})[p["payment_month"]] = float(p["p"] or 0)

    unpaid = []
    for b in businesses:
        bid = b["id"]
        s_map = sales_by_biz.get(bid, {})
        p_map = paid_by_biz.get(bid, {})

        all_months = sorted(set(s_map.keys()) | set(p_map.keys()))
        prior_net = 0.0
        for m in all_months:
            if m < month:
                prior_net += round(s_map.get(m, 0.0) * rate, 2) - round(p_map.get(m, 0.0), 2)

        curr_comm = round(s_map.get(month, 0.0) * rate, 2)
        paid_curr = round(p_map.get(month, 0.0), 2)
        due_now = round(max(curr_comm + max(prior_net, 0.0) - max(-prior_net, 0.0) - paid_curr, 0.0), 2)

        if due_now > 0.01:
            unpaid.append({
                "business_id": bid,
                "business_name": b["business_name"],
                "owner_name": b["owner_name"],
                "email": b.get("email") or "No email",
                "month": month,
                "unpaid_amount": due_now,
            })

    return jsonify({"ok": True, "month": month, "unpaid": unpaid}), 200


def _compute_admin_payment_balance(cur, business_id: int, target_month: str, rate: float) -> dict:
    cur.execute(
        "SELECT entry_month, COALESCE(SUM(total_amount), 0) AS s FROM sales_records WHERE business_id = %s GROUP BY entry_month",
        (business_id,),
    )
    sales_map = {r["entry_month"]: float(r["s"] or 0) for r in cur.fetchall()}

    cur.execute(
        "SELECT payment_month, COALESCE(SUM(amount), 0) AS p FROM payments WHERE business_id = %s AND status = 'Verified' GROUP BY payment_month",
        (business_id,),
    )
    paid_map = {r["payment_month"]: float(r["p"] or 0) for r in cur.fetchall()}

    current_comm = round(sales_map.get(target_month, 0.0) * rate, 2)
    prior_months = sorted(set(sales_map.keys()) | set(paid_map.keys()))
    prior_net = 0.0
    for m in prior_months:
        if m < target_month:
            prior_net += round(sales_map.get(m, 0.0) * rate, 2) - round(paid_map.get(m, 0.0), 2)

    prior_net = round(prior_net, 2)
    carried_balance = round(max(prior_net, 0.0), 2)
    overpayment_credit = round(max(-prior_net, 0.0), 2)
    paid_this_month = round(paid_map.get(target_month, 0.0), 2)

    net_total = round(current_comm + carried_balance - overpayment_credit - paid_this_month, 2)
    return {
        "remaining_balance": round(max(net_total, 0.0), 2),
        "overpayment_credit": round(max(-net_total, 0.0), 2),
    }


@app.put("/api/admin/payments/<int:payment_id>/status")
def admin_payment_status(payment_id: int):
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip().capitalize()
    admin_note = (data.get("admin_note") or "").strip() or None

    if new_status not in ("Verified", "Rejected", "Pending"):
        return jsonify({"ok": False, "message": "Invalid status."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT business_id, payment_month FROM payments WHERE id = %s", (payment_id,))
            pay_row = cur.fetchone()
            if not pay_row:
                return jsonify({"ok": False, "message": "Payment record not found."}), 404

            cur.execute("UPDATE payments SET status = %s, admin_note = %s WHERE id = %s", (new_status, admin_note, payment_id))
            rate = _get_commission_rate(cur)
            bal = _compute_admin_payment_balance(cur, pay_row["business_id"], pay_row["payment_month"], rate)
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "status": new_status,
        "remaining_balance": bal["remaining_balance"],
        "overpayment_credit": bal["overpayment_credit"],
        "message": f"Payment marked as {new_status}.",
    }), 200


MAX_ATTACHMENT_BYTES = 4 * 1024 * 1024  # Vercel rejects requests above 4.5 MB


@app.post("/api/admin/mail/send")
def admin_send_mail():
    if not _is_admin_logged_in():
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) if request.is_json else request.form
    data = data or {}
    to_email = (data.get("to") or "").strip()
    subject = (data.get("subject") or "").strip()
    message = (data.get("message") or "").strip()

    if not to_email or not subject or not message:
        return jsonify({"ok": False, "message": "Recipient email, subject, and message are required."}), 400

    attachment = None
    upload = request.files.get("attachment")
    if upload and upload.filename:
        types = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        name = re.split(r"[\\/]", upload.filename)[-1]
        name = re.sub(r"[\x00-\x1f]", "", name)
        mime = types.get(Path(name).suffix.lower())
        if not mime:
            return jsonify({"ok": False, "message": "Only PDF, JPG or PNG files can be attached."}), 400
        content = upload.read(MAX_ATTACHMENT_BYTES + 1)
        if len(content) > MAX_ATTACHMENT_BYTES:
            return jsonify({"ok": False, "message": "The attachment must be 4 MB or smaller."}), 400
        attachment = (name, content, mime)

    ok, info = send_mail_message(to_email, subject, message, attachment)
    if not ok:
        return jsonify({"ok": False, "message": info}), 500

    extra = " with attachment" if attachment else ""
    return jsonify({"ok": True, "message": f"Email sent to {to_email}{extra}."}), 200


if __name__ == "__main__":
    ensure_admin_schema()
    app.run(host="127.0.0.1", port=5001, debug=os.getenv("FLASK_DEBUG", "0") == "1")