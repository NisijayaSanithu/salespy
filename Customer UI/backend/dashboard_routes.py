from datetime import datetime
from email.message import EmailMessage
import hashlib
import io
import json
import os
from pathlib import Path
import re
import smtplib
import time
import urllib.request
from flask import Blueprint, jsonify, redirect, request, send_from_directory, session
import pymysql
from pymysql.cursors import DictCursor
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

ALLOWED_EXTENSIONS = {
    "xlsx", "xls", "csv",
    "pdf",
    "doc", "docx",
    "png", "jpg", "jpeg", "webp",
}

dashboard_bp = Blueprint("dashboard", __name__)


def _ssl_config_from_env() -> dict:
    ca_path = (os.getenv("AIVEN_MYSQL_CA") or "").strip()
    if ca_path:
        # The .env path may be a Windows path; on a server only the file name matters.
        name = re.split(r"[\\/]", ca_path)[-1]
        here = Path(__file__).resolve().parent
        for cand in (Path(ca_path), BASE_DIR / ca_path, here / ca_path, BASE_DIR / name, here / name, BASE_DIR.parent / name):
            try:
                if cand.is_file():
                    return {"ca": str(cand)}
            except OSError:
                continue
    # Aiven requires TLS: encrypt even when the CA file is missing instead of failing.
    return {"fake_flag_to_enable_tls": True}


def _get_dashboard_db():
    return pymysql.connect(
        host=os.getenv("AIVEN_MYSQL_HOST", "YOUR_AIVEN_HOST"),
        port=int(os.getenv("AIVEN_MYSQL_PORT", "24347")),
        user=os.getenv("AIVEN_MYSQL_USER", "avnadmin"),
        password=os.getenv("AIVEN_MYSQL_PASSWORD", "YOUR_AIVEN_PASSWORD"),
        database=os.getenv("AIVEN_MYSQL_DB", "defaultdb"),
        charset="utf8mb4",
        cursorclass=DictCursor,
        ssl=_ssl_config_from_env(),
        autocommit=False,
    )


def _get_commission_rate(cur=None) -> float:
    fallback = 0.02
    try:
        fallback = max(0.0, min(float(os.getenv("ADMIN_COMMISSION_RATE", "0.02")), 1.0))
    except ValueError:
        fallback = 0.02

    if cur is None:
        return fallback
    try:
        cur.execute("SELECT setting_value FROM platform_settings WHERE setting_key = 'commission_rate' LIMIT 1")
        row = cur.fetchone()
        if row and row.get("setting_value") is not None:
            return max(0.0, min(float(row["setting_value"]), 1.0))
    except Exception:
        pass
    return fallback


def _upload_to_cloudinary(raw_bytes: bytes, filename: str, mime: str) -> tuple[str | None, str | None]:
    cloud_name = (os.getenv("CLOUDINARY_CLOUD_NAME") or "").strip()
    api_key = (os.getenv("CLOUDINARY_API_KEY") or "").strip()
    api_secret = (os.getenv("CLOUDINARY_API_SECRET") or "").strip()

    if not (cloud_name and api_key and api_secret):
        return None, "Cloudinary is not configured yet. Add CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET to .env."

    timestamp = str(int(time.time()))
    folder = "salespilot_slips"
    sig_str = f"folder={folder}&timestamp={timestamp}{api_secret}"
    signature = hashlib.sha1(sig_str.encode("utf-8")).hexdigest()

    boundary = "----SalesPilotCloudinaryBoundary7MA4YWxkTrZu0gW"
    resource_type = "raw" if "pdf" in (mime or "").lower() else "image"

    body = io.BytesIO()
    def add_field(name: str, value: str):
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.write(f"{value}\r\n".encode())

    add_field("timestamp", timestamp)
    add_field("folder", folder)
    add_field("api_key", api_key)
    add_field("signature", signature)

    body.write(f"--{boundary}\r\n".encode())
    body.write(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
    body.write(f"Content-Type: {mime or 'application/octet-stream'}\r\n\r\n".encode())
    body.write(raw_bytes)
    body.write(f"\r\n--{boundary}--\r\n".encode())

    url = f"https://api.cloudinary.com/v1_1/{cloud_name}/{resource_type}/upload"
    req = urllib.request.Request(
        url,
        data=body.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            secure_url = payload.get("secure_url")
            if secure_url:
                return secure_url, None
            return None, "Cloudinary did not return a file URL."
    except Exception as exc:
        return None, f"Cloudinary slip upload failed: {exc}"


def _send_customer_mail(to_email: str, subject: str, content: str) -> bool:
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip()
    pwd = os.getenv("SMTP_PASSWORD", "").strip()
    sender = (os.getenv("SMTP_FROM", "") or user).strip()

    if not (to_email and host and user and pwd and sender):
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(content)

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                s.login(user, pwd)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.starttls()
                s.login(user, pwd)
                s.send_message(msg)
        return True
    except Exception:
        return False


def _normalize_phone_local(raw_phone: str) -> str | None:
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


def _normalize_email_local(raw_email: str | None) -> str | None:
    cleaned = (raw_email or "").strip().lower()
    if not cleaned:
        return None
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cleaned):
        return "__INVALID__"
    return cleaned


def _derive_month(date_str: str | None, fallback_month: str | None = None) -> str:
    raw = (date_str or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw[:7]
    if re.match(r"^\d{4}-\d{2}$", raw):
        return raw
    if fallback_month and re.match(r"^\d{4}-\d{2}$", fallback_month.strip()):
        return fallback_month.strip()
    return datetime.now().strftime("%Y-%m")


def _normalize_date(date_str: str | None, target_month: str | None = None) -> str:
    raw = (date_str or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        try:
            datetime.strptime(raw, "%Y-%m-%d")  # rejects 2026-13-45 etc.
            return raw
        except ValueError:
            pass
    if target_month and re.match(r"^\d{4}-\d{2}$", target_month.strip()):
        return f"{target_month.strip()}-01"
    return datetime.now().strftime("%Y-%m-%d")


UNIT_CATALOG = {
    "pcs": ("count", 1.0),
    "kg": ("weight", 1.0), "g": ("weight", 0.001),
    "l": ("volume", 1.0), "ml": ("volume", 0.001),
    "m": ("length", 1.0), "cm": ("length", 0.01),
    "in": ("length", 0.0254), "ft": ("length", 0.3048), "yd": ("length", 0.9144),
}
UNIT_ALIASES = {
    "piece": "pcs", "pieces": "pcs", "pc": "pcs", "unit": "pcs", "units": "pcs",
    "nos": "pcs", "number": "pcs", "whole": "pcs", "whole number": "pcs", "count": "pcs",
    "kilogram": "kg", "kilograms": "kg", "kgs": "kg", "kilo": "kg", "kilos": "kg",
    "gram": "g", "grams": "g", "gm": "g", "gms": "g",
    "litre": "l", "litres": "l", "liter": "l", "liters": "l", "ltr": "l", "lt": "l",
    "millilitre": "ml", "millilitres": "ml", "milliliter": "ml", "milliliters": "ml",
    "metre": "m", "metres": "m", "meter": "m", "meters": "m", "mtr": "m",
    "centimetre": "cm", "centimetres": "cm", "centimeter": "cm", "centimeters": "cm",
    "inch": "in", "inches": "in", "foot": "ft", "feet": "ft", "yard": "yd", "yards": "yd",
}


def _normalize_unit(raw) -> tuple[str, str, float]:
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text:
        return "pcs", "count", 1.0
    key = UNIT_ALIASES.get(text.lower().rstrip("."), text.lower().rstrip("."))
    if key in UNIT_CATALOG:
        family, factor = UNIT_CATALOG[key]
        return key, family, factor
    label = text[:20]
    return label, "custom:" + label.lower(), 1.0


def _family_hint(unit: str) -> str:
    _u, family, _f = _normalize_unit(unit)
    return {
        "count": "pieces (pcs)",
        "weight": "kg or g",
        "volume": "l or ml",
        "length": "m, cm, in, ft or yd",
    }.get(family, f'"{_u}"')


def ensure_dashboard_tables():
    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW COLUMNS FROM businesses LIKE 'last_login_at'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE businesses ADD COLUMN last_login_at DATETIME NULL AFTER password_hash")

            cur.execute("SHOW COLUMNS FROM businesses LIKE 'avatar_style'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE businesses ADD COLUMN avatar_style VARCHAR(32) NOT NULL DEFAULT 'cartoon_1' AFTER email")

            cur.execute("SHOW COLUMNS FROM businesses LIKE 'gender'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE businesses ADD COLUMN gender VARCHAR(24) NOT NULL DEFAULT 'Prefer not to say' AFTER owner_name")

            cur.execute("SHOW COLUMNS FROM businesses LIKE 'account_status'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE businesses ADD COLUMN account_status VARCHAR(20) NOT NULL DEFAULT 'Active' AFTER last_login_at")

            cur.execute("SHOW INDEX FROM businesses WHERE Column_name = 'business_name' AND Non_unique = 0")
            for idx in cur.fetchall():
                idx_name = idx.get("Key_name")
                if idx_name and idx_name != "PRIMARY":
                    cur.execute(f"ALTER TABLE businesses DROP INDEX `{idx_name}`")

            cur.execute("SHOW INDEX FROM businesses WHERE Column_name = 'store_address' AND Non_unique = 0")
            if not cur.fetchone():
                try:
                    cur.execute("ALTER TABLE businesses MODIFY COLUMN store_address VARCHAR(255) NOT NULL")
                    cur.execute("ALTER TABLE businesses ADD UNIQUE INDEX uq_businesses_store_address (store_address)")
                except Exception:
                    pass

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_settings (
                    setting_key VARCHAR(64) PRIMARY KEY,
                    setting_value VARCHAR(128) NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )
            default_rate = _get_commission_rate()
            cur.execute(
                "INSERT IGNORE INTO platform_settings (setting_key, setting_value) VALUES ('commission_rate', %s)",
                (str(default_rate),),
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sales_records (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    business_id INT NOT NULL,
                    entry_date DATE NOT NULL,
                    entry_month CHAR(7) NOT NULL,
                    product_name VARCHAR(160) NOT NULL,
                    quantity DECIMAL(12, 3) NOT NULL,
                    product_category VARCHAR(100) NOT NULL,
                    unit_price DECIMAL(12, 2) NOT NULL,
                    total_amount DECIMAL(14, 2) NOT NULL,
                    note VARCHAR(255) NULL,
                    source_type ENUM('manual', 'ai_document') NOT NULL DEFAULT 'manual',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_sales_business (business_id),
                    INDEX idx_sales_biz_month (business_id, entry_month),
                    CONSTRAINT fk_sales_business
                        FOREIGN KEY (business_id) REFERENCES businesses(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )

            cur.execute("SHOW COLUMNS FROM sales_records LIKE 'entry_month'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE sales_records ADD COLUMN entry_month CHAR(7) NOT NULL DEFAULT '2026-12' AFTER entry_date")
                cur.execute("UPDATE sales_records SET entry_month = DATE_FORMAT(entry_date, '%Y-%m')")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS purchase_records (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    business_id INT NOT NULL,
                    entry_date DATE NOT NULL,
                    entry_month CHAR(7) NOT NULL,
                    product_name VARCHAR(160) NOT NULL,
                    quantity DECIMAL(12, 3) NOT NULL,
                    product_category VARCHAR(100) NOT NULL,
                    unit_price DECIMAL(12, 2) NOT NULL,
                    total_amount DECIMAL(14, 2) NOT NULL,
                    note VARCHAR(255) NULL,
                    source_type ENUM('manual', 'ai_document') NOT NULL DEFAULT 'manual',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_purchase_business (business_id),
                    INDEX idx_purchase_biz_month (business_id, entry_month),
                    CONSTRAINT fk_purchase_business
                        FOREIGN KEY (business_id) REFERENCES businesses(id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )

            cur.execute("SHOW COLUMNS FROM purchase_records LIKE 'entry_month'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE purchase_records ADD COLUMN entry_month CHAR(7) NOT NULL DEFAULT '2026-12' AFTER entry_date")
                cur.execute("UPDATE purchase_records SET entry_month = DATE_FORMAT(entry_date, '%Y-%m')")

            for tbl in ("sales_records", "purchase_records"):
                cur.execute(f"SHOW COLUMNS FROM {tbl} LIKE 'product_code'")
                if not cur.fetchone():
                    cur.execute(f"ALTER TABLE {tbl} ADD COLUMN product_code VARCHAR(40) NULL AFTER entry_month")

            for tbl in ("sales_records", "purchase_records"):
                cur.execute(f"SHOW COLUMNS FROM {tbl} LIKE 'quantity_unit'")
                if not cur.fetchone():
                    cur.execute(f"ALTER TABLE {tbl} ADD COLUMN quantity_unit VARCHAR(20) NOT NULL DEFAULT 'pcs' AFTER quantity")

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

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_code_seq (
                    business_id INT PRIMARY KEY,
                    last_code INT NOT NULL DEFAULT 0
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
                """
            )

            _backfill_product_codes(cur)
        conn.commit()
    finally:
        conn.close()


def _resolve_product_code(cur, business_id: int, product_name: str, raw_code: str | None) -> str:
    code = (raw_code or "").strip()[:40]
    if code:
        return code

    name_key = (product_name or "").strip().lower()
    cur.execute(
        """
        SELECT product_code FROM (
            SELECT product_code, product_name FROM sales_records WHERE business_id = %s AND product_code IS NOT NULL
            UNION ALL
            SELECT product_code, product_name FROM purchase_records WHERE business_id = %s AND product_code IS NOT NULL
        ) t
        WHERE LOWER(TRIM(product_name)) = %s
        LIMIT 1
        """,
        (business_id, business_id, name_key),
    )
    existing = cur.fetchone()
    if existing and existing.get("product_code"):
        return existing["product_code"]

    cur.execute(
        """
        SELECT COALESCE(MAX(CAST(product_code AS UNSIGNED)), 0) AS max_code FROM (
            SELECT product_code FROM sales_records WHERE business_id = %s AND product_code REGEXP '^[0-9]+$'
            UNION ALL
            SELECT product_code FROM purchase_records WHERE business_id = %s AND product_code REGEXP '^[0-9]+$'
        ) t
        """,
        (business_id, business_id),
    )
    row = cur.fetchone() or {}
    existing_max = int(row.get("max_code") or 0)

    # Atomic counter: the row lock serialises two simultaneous saves, so they can never get the same code.
    cur.execute(
        """
        INSERT INTO product_code_seq (business_id, last_code) VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE last_code = GREATEST(last_code, %s) + 1
        """,
        (business_id, existing_max + 1, existing_max),
    )
    cur.execute("SELECT last_code FROM product_code_seq WHERE business_id = %s", (business_id,))
    return str(int((cur.fetchone() or {}).get("last_code") or existing_max + 1))


def _backfill_product_codes(cur) -> None:
    cur.execute(
        """
        SELECT DISTINCT business_id, product_name FROM (
            SELECT business_id, product_name FROM sales_records WHERE product_code IS NULL
            UNION
            SELECT business_id, product_name FROM purchase_records WHERE product_code IS NULL
        ) t
        ORDER BY business_id
        """
    )
    pending = cur.fetchall()
    for item in pending:
        biz_id = item["business_id"]
        name = item["product_name"]
        code = _resolve_product_code(cur, biz_id, name, None)
        for tbl in ("sales_records", "purchase_records"):
            cur.execute(
                f"UPDATE {tbl} SET product_code = %s WHERE business_id = %s AND product_code IS NULL AND LOWER(TRIM(product_name)) = %s",
                (code, biz_id, name.strip().lower()),
            )


def _fmt_qty(value: float) -> str:
    return f"{round(float(value), 3):g}"


def _base_quantities(cur, business_id: int, product_code: str | None) -> tuple[float, float]:
    code = (product_code or "").strip().lower()
    if not code:
        return 0.0, 0.0
    totals = []
    for tbl in ("purchase_records", "sales_records"):
        cur.execute(
            f"SELECT quantity_unit, COALESCE(SUM(quantity), 0) AS q FROM {tbl} "
            f"WHERE business_id = %s AND LOWER(product_code) = %s GROUP BY quantity_unit",
            (business_id, code),
        )
        totals.append(sum(float(r["q"] or 0) * _normalize_unit(r["quantity_unit"])[2] for r in cur.fetchall()))
    return totals[0], totals[1]


def _stock_level(cur, business_id: int, product_code: str | None) -> float:
    bought, sold = _base_quantities(cur, business_id, product_code)
    return round(bought - sold, 3)


def _product_unit(cur, business_id: int, product_code: str | None, exclude: tuple[str, int] | None = None) -> str | None:
    code = (product_code or "").strip().lower()
    if not code:
        return None
    for tbl in ("purchase_records", "sales_records"):
        sql = f"SELECT quantity_unit FROM {tbl} WHERE business_id = %s AND LOWER(product_code) = %s"
        params: list = [business_id, code]
        if exclude and exclude[0] == tbl:
            sql += " AND id <> %s"
            params.append(exclude[1])
        sql += " ORDER BY entry_date ASC, id ASC LIMIT 1"
        cur.execute(sql, params)
        row = cur.fetchone()
        if row:
            return _normalize_unit(row["quantity_unit"])[0]
    return None


def _unit_conflict(cur, business_id: int, product_code: str, unit: str, exclude=None) -> str | None:
    existing = _product_unit(cur, business_id, product_code, exclude)
    if existing and _normalize_unit(existing)[1] != _normalize_unit(unit)[1]:
        return (
            f"This product is already recorded in {existing}. "
            f"Please use a matching unit: {_family_hint(existing)}."
        )
    return None


def _fmt_stock(base_qty: float, unit: str) -> str:
    u, _fam, factor = _normalize_unit(unit)
    return f"{_fmt_qty(base_qty / factor)} {u}"


def _existing_code_for_name(cur, business_id: int, product_name: str) -> str | None:
    cur.execute(
        """
        SELECT product_code FROM (
            SELECT product_code, product_name FROM sales_records WHERE business_id = %s AND product_code IS NOT NULL
            UNION ALL
            SELECT product_code, product_name FROM purchase_records WHERE business_id = %s AND product_code IS NOT NULL
        ) t
        WHERE LOWER(TRIM(product_name)) = %s
        LIMIT 1
        """,
        (business_id, business_id, (product_name or "").strip().lower()),
    )
    row = cur.fetchone()
    return row["product_code"] if row and row.get("product_code") else None


def _oversell_response(message: str, level: float):
    return jsonify({
        "ok": False,
        "needs_confirm": True,
        "in_stock": level,
        "message": message,
    }), 409


def get_logged_in_business() -> dict | None:
    business_id = session.get("business_id")
    if not business_id:
        return None

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, business_name, owner_name, gender, category, phone,
                       store_address, email, avatar_style, last_login_at, account_status, created_at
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

    for field in ("created_at", "last_login_at"):
        if business.get(field) is not None:
            business[field] = str(business[field])
    business["avatar_style"] = business.get("avatar_style") or "cartoon_1"
    business["gender"] = business.get("gender") or "Prefer not to say"

    return business


def _allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _parse_csv_rows(file_bytes: bytes, fallback_note: str = "", target_month: str | None = None) -> list[dict]:
    import csv

    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    rows = []
    default_date = _normalize_date(None, target_month)

    for r in reader:
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        product = norm.get("product_name") or norm.get("product") or norm.get("item") or ""
        raw_qty = norm.get("quantity") or norm.get("qty") or ""
        raw_price = norm.get("unit_price") or norm.get("price") or norm.get("rate") or ""

        if not product or raw_qty == "" or raw_price == "":
            continue

        try:
            qty = float(raw_qty)
            price = float(raw_price)
        except ValueError:
            continue

        if qty <= 0 or price < 0:
            continue

        row_date = _normalize_date(norm.get("date"), target_month or default_date[:7])
        rows.append({
            "date": row_date,
            "entry_month": _derive_month(row_date, target_month),
            "product_code": norm.get("product_code") or norm.get("code") or norm.get("sku") or "",
            "product_name": product,
            "product_category": norm.get("product_category") or norm.get("category") or "Other",
            "quantity": qty,
            "quantity_unit": _normalize_unit(norm.get("quantity_unit") or norm.get("unit") or norm.get("uom"))[0],
            "unit_price": price,
            "note": norm.get("note") or fallback_note,
        })
    return rows


def _file_to_text(raw_bytes: bytes, ext: str) -> str | None:
    try:
        if ext in ("xlsx", "xls"):
            import pandas as pd
            sheets = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=None, dtype=str)
            parts = []
            for name, df in sheets.items():
                parts.append(f"Sheet: {name}\n{df.fillna('').to_csv(index=False)}")
            return "\n".join(parts)
        if ext == "docx":
            from docx import Document
            doc = Document(io.BytesIO(raw_bytes))
            lines = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    lines.append(" | ".join(c.text.strip() for c in row.cells))
            return "\n".join(lines)
    except Exception:
        return None
    return None


def extract_document_with_ai_plugin(
    file_storage,
    entry_type: str,
    note: str = "",
    business: dict | None = None,
    target_month: str | None = None,
) -> tuple[list[dict], str | None]:
    filename = secure_filename(file_storage.filename or "document")
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    raw_bytes = file_storage.read()
    default_date = _normalize_date(None, target_month)
    active_month = _derive_month(default_date, target_month)
    default_cat = (business or {}).get("category") or "Other"

    if not raw_bytes:
        return [], "Uploaded file is empty."

    if ext == "csv":
        parsed = _parse_csv_rows(raw_bytes, fallback_note=note or f"Extracted from {filename}", target_month=active_month)
        if not parsed:
            return [], "Required CSV columns/values (product_name, quantity > 0, unit_price >= 0) were not found."
        return parsed, None

    if ext == "doc":
        return [], "Old .doc files are not supported. Please save it as .docx or PDF and upload again."

    text_content = None
    if ext in ("xlsx", "xls", "docx"):
        text_content = _file_to_text(raw_bytes, ext)
        if not text_content or not text_content.strip():
            return [], f"Could not read '{filename}'. Please check the file or upload a PDF/CSV instead."

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return [], "GEMINI_API_KEY is missing in .env. Cannot extract or validate retail items."

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return [], "google-genai package is not installed. Cannot run AI document extraction."

    mime_map = {
        "pdf": "application/pdf",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xls": "application/vnd.ms-excel",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    mime_type = mime_map.get(ext, "application/octet-stream")

    prompt = (
        f"You are a strict retail accounting extractor for business '{(business or {}).get('business_name', 'Firm')}' "
        f"({entry_type} records, reporting month '{active_month}'). "
        f"The document may be in English, Sinhala, or Singlish (Sri Lankan retail context). "
        f"Check whether the document contains actual retail {entry_type} line items with a valid product/item name, "
        f"positive quantity, and unit price (>= 0). "
        f"If the file is unrelated (e.g. lecture notes, study guide, syllabus, general text) or lacks valid item name, quantity, and price, "
        f"return an empty JSON array []. "
        f"Otherwise return ONLY a JSON array of objects with keys: "
        f"date (YYYY-MM-DD, fallback '{default_date}'), "
        f"product_code (string, the item code/SKU/barcode if the document shows one, otherwise empty string), "
        f"product_name (string), "
        f"product_category (string, fallback '{default_cat}'), "
        f"quantity (number > 0), "
        f"quantity_unit (string, the unit the quantity is measured in, e.g. pcs, kg, g, l, ml, m, cm; use 'pcs' when none is shown), "
        f"unit_price (number >= 0, the price per ONE quantity_unit), "
        f"note (string, fallback '{note or filename}')."
    )

    client = genai.Client(api_key=api_key)
    if text_content:
        contents = [prompt + "\n\nDocument content:\n" + text_content[:60000]]
    else:
        contents = [types.Part.from_bytes(data=raw_bytes, mime_type=mime_type), prompt]

    model_name = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()

    try:
        response = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.0,
            ),
        )
    except Exception as exc:
        return [], f"AI service error: {exc}"

    try:
        items = json.loads(response.text or "[]")
    except json.JSONDecodeError:
        return [], "AI returned an invalid response format. Please upload a valid invoice, bill, receipt, or spreadsheet."

    cleaned_rows: list[dict] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        product_name = (item.get("product_name") or "").strip()
        if not product_name:
            continue
        if item.get("quantity") is None or item.get("unit_price") is None:
            continue
        try:
            qty = float(item.get("quantity"))
            price = float(item.get("unit_price"))
        except (TypeError, ValueError):
            continue
        if qty <= 0 or price < 0:
            continue

        row_date = _normalize_date(item.get("date"), active_month)
        cleaned_rows.append({
            "date": row_date,
            "entry_month": _derive_month(row_date, active_month),
            "product_code": str(item.get("product_code") or "").strip(),
            "product_name": product_name,
            "product_category": (item.get("product_category") or "").strip() or default_cat,
            "quantity": qty,
            "quantity_unit": _normalize_unit(item.get("quantity_unit"))[0],
            "unit_price": price,
            "note": (item.get("note") or "").strip() or note or filename,
        })

    if not cleaned_rows:
        return [], (
            f"Required {entry_type} data (product name, quantity, unit price) was not found in '{filename}'. "
            "Please upload a document or image containing valid retail items."
        )

    return cleaned_rows, None


def _table_for_type(entry_type: str) -> str:
    return "sales_records" if entry_type == "sales" else "purchase_records"


@dashboard_bp.get("/dashboard")
def dashboard_page():
    if not get_logged_in_business():
        return redirect("/#login")
    return send_from_directory(FRONTEND_DIR, "dashboard.html")


@dashboard_bp.get("/api/dashboard/me")
def dashboard_me():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    selected_month = (request.args.get("month") or "").strip()

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS total_val FROM sales_records WHERE business_id = %s",
                (business["id"],),
            )
            sales_all = cur.fetchone() or {}

            cur.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS total_val FROM purchase_records WHERE business_id = %s",
                (business["id"],),
            )
            purchase_all = cur.fetchone() or {}

            month_sales = None
            month_purchase = None
            if re.match(r"^\d{4}-\d{2}$", selected_month):
                cur.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS total_val FROM sales_records WHERE business_id = %s AND entry_month = %s",
                    (business["id"], selected_month),
                )
                month_sales = cur.fetchone() or {}

                cur.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS total_val FROM purchase_records WHERE business_id = %s AND entry_month = %s",
                    (business["id"], selected_month),
                )
                month_purchase = cur.fetchone() or {}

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
                (business["id"], business["id"]),
            )
            monthly_breakdown = cur.fetchall()
    finally:
        conn.close()

    for m in monthly_breakdown:
        m["sales_count"] = int(m.get("sales_count") or 0)
        m["purchase_count"] = int(m.get("purchase_count") or 0)
        m["sales_total"] = float(m.get("sales_total") or 0)
        m["purchase_total"] = float(m.get("purchase_total") or 0)

    return jsonify({
        "ok": True,
        "business": business,
        "sales_count": int(sales_all.get("cnt") or 0),
        "purchase_count": int(purchase_all.get("cnt") or 0),
        "sales_total": float(sales_all.get("total_val") or 0),
        "purchase_total": float(purchase_all.get("total_val") or 0),
        "selected_month": selected_month or None,
        "month_summary": {
            "sales_count": int((month_sales or {}).get("cnt") or 0),
            "sales_total": float((month_sales or {}).get("total_val") or 0),
            "purchase_count": int((month_purchase or {}).get("cnt") or 0),
            "purchase_total": float((month_purchase or {}).get("total_val") or 0),
        } if re.match(r"^\d{4}-\d{2}$", selected_month) else None,
        "monthly_breakdown": monthly_breakdown,
    }), 200


@dashboard_bp.get("/api/dashboard/records")
def dashboard_records():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    entry_type = (request.args.get("type") or "sales").strip().lower()
    if entry_type not in ("sales", "purchase"):
        return jsonify({"ok": False, "message": "Type must be sales or purchase."}), 400

    month = (request.args.get("month") or "").strip()
    table_name = _table_for_type(entry_type)

    try:
        page = max(int(request.args.get("page") or 1), 1)
    except ValueError:
        page = 1
    try:
        page_size = min(max(int(request.args.get("page_size") or 10), 1), 100)
    except ValueError:
        page_size = 10

    where = "WHERE business_id = %s"
    params: list = [business["id"]]
    if re.match(r"^\d{4}-\d{2}$", month):
        where += " AND entry_month = %s"
        params.append(month)

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS c FROM {table_name} {where}", params)
            total = int((cur.fetchone() or {}).get("c") or 0)
            pages = max((total + page_size - 1) // page_size, 1)
            page = min(page, pages)
            cur.execute(
                f"SELECT id, entry_date, product_code, product_category, product_name, quantity, quantity_unit, "
                f"unit_price, total_amount, note FROM {table_name} {where} "
                f"ORDER BY entry_date DESC, id DESC LIMIT %s OFFSET %s",
                params + [page_size, (page - 1) * page_size],
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "type": entry_type,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "records": [
            {
                "id": r["id"],
                "date": str(r["entry_date"]),
                "product_code": r.get("product_code") or "",
                "category": r["product_category"],
                "product_name": r["product_name"],
                "quantity": float(r["quantity"] or 0),
                "quantity_unit": _normalize_unit(r.get("quantity_unit"))[0],
                "unit_price": float(r["unit_price"] or 0),
                "value": float(r["total_amount"] or 0),
                "note": r.get("note") or "",
            }
            for r in rows
        ],
    }), 200


@dashboard_bp.get("/api/dashboard/stock")
def dashboard_stock():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 'purchase' AS kind, id, entry_date, product_code, product_name, product_category, quantity, quantity_unit, total_amount
                FROM purchase_records WHERE business_id = %s
                UNION ALL
                SELECT 'sales' AS kind, id, entry_date, product_code, product_name, product_category, quantity, quantity_unit, total_amount
                FROM sales_records WHERE business_id = %s
                ORDER BY entry_date ASC, id ASC
                """,
                (business["id"], business["id"]),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    items: dict[str, dict] = {}
    for r in rows:
        code = (r.get("product_code") or "").strip() or "-"
        key = code.lower() if code != "-" else f"name:{(r['product_name'] or '').strip().lower()}"
        item = items.setdefault(key, {
            "product_code": code,
            "product_name": r["product_name"],
            "category": r["product_category"],
            "purchased_base": 0.0,
            "purchased_cost": 0.0,
            "sold_base": 0.0,
            "unit": None,
            "fallback_unit": None,
        })
        item["product_name"] = r["product_name"]
        item["category"] = r["product_category"]
        unit, _family, factor = _normalize_unit(r.get("quantity_unit"))
        base_qty = float(r["quantity"] or 0) * factor
        if r["kind"] == "purchase":
            item["purchased_base"] += base_qty
            item["purchased_cost"] += float(r["total_amount"] or 0)
            if item["unit"] is None:
                item["unit"] = unit
        else:
            item["sold_base"] += base_qty
            if item["fallback_unit"] is None:
                item["fallback_unit"] = unit

    products = []
    for item in items.values():
        unit = item["unit"] or item["fallback_unit"] or "pcs"
        factor = _normalize_unit(unit)[2]
        in_stock_base = item["purchased_base"] - item["sold_base"]
        in_stock = round(in_stock_base / factor, 3)
        avg_cost = (item["purchased_cost"] / item["purchased_base"]) if item["purchased_base"] > 0 else 0.0
        if in_stock <= 0:
            status = "out_of_stock"
        elif in_stock <= 10:
            status = "low_stock"
        else:
            status = "in_stock"
        products.append({
            "product_code": item["product_code"],
            "product_name": item["product_name"],
            "category": item["category"],
            "in_stock": in_stock,
            "unit": unit,
            "inventory_value": round(max(in_stock_base, 0) * avg_cost, 2),
            "status": status,
        })

    def _sort_key(p):
        code = p["product_code"]
        return (0, int(code), "") if code.isdigit() else (1, 0, code.lower())

    products.sort(key=_sort_key)
    return jsonify({"ok": True, "products": products}), 200


@dashboard_bp.put("/api/dashboard/profile")
def update_profile():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    business_name = (data.get("business_name") or "").strip()
    owner_name = (data.get("owner_name") or "").strip()
    gender = (data.get("gender") or business.get("gender") or "Prefer not to say").strip()[:24]
    phone = _normalize_phone_local(data.get("phone") or "")
    store_address = (data.get("store_address") or "").strip()
    email = _normalize_email_local(data.get("email"))
    avatar_style = (data.get("avatar_style") or business.get("avatar_style") or "cartoon_1").strip()
    new_password = data.get("new_password") or ""

    if not business_name or not owner_name or not store_address:
        return jsonify({"ok": False, "message": "Shop name, owner name, and store address are required."}), 400

    if not phone:
        return jsonify({"ok": False, "message": "Enter a valid Sri Lankan phone number starting with +94."}), 400

    if email == "__INVALID__":
        return jsonify({"ok": False, "message": "Please enter a valid email address or leave it blank."}), 400

    if new_password and len(new_password) < 8:
        return jsonify({"ok": False, "message": "New password must be at least 8 digits/characters."}), 400

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM businesses WHERE phone = %s AND id != %s LIMIT 1", (phone, business["id"]))
            if cur.fetchone():
                return jsonify({"ok": False, "message": "This phone number already exists in another business."}), 409

            if email:
                cur.execute("SELECT id FROM businesses WHERE LOWER(email) = %s AND id != %s LIMIT 1", (email, business["id"]))
                if cur.fetchone():
                    return jsonify({"ok": False, "message": "This email address already exists in another business."}), 409

            cur.execute(
                "SELECT id FROM businesses WHERE LOWER(TRIM(store_address)) = LOWER(TRIM(%s)) AND id != %s LIMIT 1",
                (store_address, business["id"]),
            )
            if cur.fetchone():
                return jsonify({"ok": False, "message": "This store address already exists in another business."}), 409

            if new_password:
                cur.execute(
                    """
                    UPDATE businesses
                    SET business_name = %s, owner_name = %s, gender = %s, phone = %s,
                        store_address = %s, email = %s, avatar_style = %s, password_hash = %s
                    WHERE id = %s
                    """,
                    (business_name, owner_name, gender, phone, store_address, email, avatar_style, generate_password_hash(new_password), business["id"]),
                )
            else:
                cur.execute(
                    """
                    UPDATE businesses
                    SET business_name = %s, owner_name = %s, gender = %s, phone = %s,
                        store_address = %s, email = %s, avatar_style = %s
                    WHERE id = %s
                    """,
                    (business_name, owner_name, gender, phone, store_address, email, avatar_style, business["id"]),
                )
        conn.commit()
    except pymysql.err.IntegrityError as exc:
        conn.rollback()
        err_text = str(exc).lower()
        if "email" in err_text:
            msg = "This email address already exists in another business."
        elif "phone" in err_text:
            msg = "This phone number already exists in another business."
        else:
            msg = "This store address already exists in another business."
        return jsonify({"ok": False, "message": msg}), 409
    finally:
        conn.close()

    session["business_name"] = business_name

    return jsonify({
        "ok": True,
        "message": "Profile updated successfully.",
        "business": {
            **business,
            "business_name": business_name,
            "owner_name": owner_name,
            "gender": gender,
            "phone": phone,
            "store_address": store_address,
            "email": email,
            "avatar_style": avatar_style,
        },
    }), 200


@dashboard_bp.post("/api/entries/manual")
def create_manual_entry():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    entry_type = (data.get("entry_type") or "sales").strip().lower()
    if entry_type not in ("sales", "purchase"):
        return jsonify({"ok": False, "message": "Entry type must be sales or purchase."}), 400

    entry_date = _normalize_date(data.get("date"))
    entry_month = _derive_month(entry_date, data.get("entry_month"))
    product_name = (data.get("product_name") or "").strip()
    product_category = (data.get("product_category") or "").strip()
    note = (data.get("note") or "").strip() or None

    try:
        quantity = float(data.get("quantity"))
        unit_price = float(data.get("unit_price"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Quantity and unit price must be valid numbers."}), 400

    if not entry_date or not product_name or not product_category or quantity <= 0 or unit_price < 0:
        return jsonify({
            "ok": False,
            "message": "Please provide valid date, product name, category, quantity, and unit price.",
        }), 400

    total_amount = round(quantity * unit_price, 2)
    table_name = _table_for_type(entry_type)

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            product_code = _resolve_product_code(cur, business["id"], product_name, data.get("product_code"))

            unit, _family, factor = _normalize_unit(data.get("quantity_unit"))
            conflict = _unit_conflict(cur, business["id"], product_code, unit)
            if conflict:
                return jsonify({"ok": False, "message": conflict}), 400

            if entry_type == "sales" and not data.get("confirm_oversell"):
                level = _stock_level(cur, business["id"], product_code)
                if round(quantity * factor, 3) > level:
                    stock_unit = _product_unit(cur, business["id"], product_code) or unit
                    return _oversell_response(
                        f"Only {_fmt_stock(max(level, 0), stock_unit)} in stock for '{product_name}', "
                        f"but this sale is {_fmt_qty(quantity)} {unit}.",
                        level,
                    )

            cur.execute(
                f"""
                INSERT INTO {table_name} (
                    business_id, entry_date, entry_month, product_code, product_name, quantity, quantity_unit,
                    product_category, unit_price, total_amount, note, source_type
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'manual')
                """,
                (
                    business["id"],
                    entry_date,
                    entry_month,
                    product_code,
                    product_name,
                    quantity,
                    unit,
                    product_category,
                    unit_price,
                    total_amount,
                    note,
                ),
            )
            record_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "id": record_id,
        "entry_type": entry_type,
        "entry_month": entry_month,
        "message": f"{entry_type.capitalize()} record saved for {business['business_name']} ({entry_month}).",
    }), 201


@dashboard_bp.get("/api/entries/stock-check")
def stock_check():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    code = (request.args.get("product_code") or "").strip()
    name = (request.args.get("product_name") or "").strip()
    unit, _family, factor = _normalize_unit(request.args.get("quantity_unit"))
    try:
        quantity = float(request.args.get("quantity") or 0)
    except ValueError:
        quantity = 0.0

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            if not code and name:
                code = _existing_code_for_name(cur, business["id"], name) or ""
            if not code:
                return jsonify({
                    "ok": True, "known": False, "kind": "warn", "product_code": "",
                    "message": "No stock recorded for this product yet. Add a purchase first.",
                }), 200

            level = _stock_level(cur, business["id"], code)
            stock_unit = _product_unit(cur, business["id"], code) or unit
            conflict = _unit_conflict(cur, business["id"], code, unit)
    finally:
        conn.close()

    in_stock_text = _fmt_stock(max(level, 0), stock_unit)
    if conflict:
        kind, message = "warn", conflict
    elif quantity > 0 and round(quantity * factor, 3) > level:
        kind, message = "warn", f"Only {in_stock_text} in stock, but this sale is {_fmt_qty(quantity)} {unit}."
    elif level <= 0:
        kind, message = "warn", "Out of stock. Add a purchase first."
    else:
        kind, message = "ok", f"{in_stock_text} in stock."

    return jsonify({
        "ok": True, "known": True, "kind": kind, "product_code": code,
        "in_stock": level, "unit": stock_unit, "message": message,
    }), 200


def _check_negative_stock(cur, business_id: int, before: dict, names: dict):
    for key, old_level in before.items():
        new_level = _stock_level(cur, business_id, key)
        if new_level < 0 and new_level < old_level:
            unit = _product_unit(cur, business_id, key) or "pcs"
            return (
                f"This change would leave '{names.get(key, key)}' with {_fmt_stock(new_level, unit)} in stock (below zero).",
                new_level,
            )
    return None


@dashboard_bp.put("/api/entries/<entry_type>/<int:record_id>")
def update_entry(entry_type, record_id):
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    entry_type = (entry_type or "").strip().lower()
    if entry_type not in ("sales", "purchase"):
        return jsonify({"ok": False, "message": "Entry type must be sales or purchase."}), 400

    data = request.get_json(silent=True) or {}
    entry_date = _normalize_date(data.get("date"))
    entry_month = _derive_month(entry_date, None)
    product_name = (data.get("product_name") or "").strip()
    product_category = (data.get("product_category") or "").strip()
    note = (data.get("note") or "").strip() or None

    try:
        quantity = float(data.get("quantity"))
        unit_price = float(data.get("unit_price"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Quantity and unit price must be valid numbers."}), 400

    if not entry_date or not product_name or not product_category or quantity <= 0 or unit_price < 0:
        return jsonify({
            "ok": False,
            "message": "Please provide valid date, product name, category, quantity, and unit price.",
        }), 400

    total_amount = round(quantity * unit_price, 2)
    table_name = _table_for_type(entry_type)
    bid = business["id"]

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, product_code, product_name FROM {table_name} WHERE id = %s AND business_id = %s",
                (record_id, bid),
            )
            old = cur.fetchone()
            if not old:
                return jsonify({"ok": False, "message": "Record not found."}), 404

            unit = _normalize_unit(data.get("quantity_unit"))[0]
            old_code = (old.get("product_code") or "").strip()
            typed_code = (data.get("product_code") or "").strip()
            if not typed_code and old_code and (old.get("product_name") or "").strip().lower() == product_name.lower():
                new_code = old_code
            else:
                new_code = _resolve_product_code(cur, bid, product_name, typed_code)

            conflict = _unit_conflict(cur, bid, new_code, unit, exclude=(table_name, record_id))
            if conflict:
                return jsonify({"ok": False, "message": conflict}), 400

            names: dict[str, str] = {}
            before: dict[str, float] = {}
            for code, nm in ((old_code, old.get("product_name")), (new_code, product_name)):
                if code:
                    key = code.lower()
                    names[key] = nm
                    before.setdefault(key, _stock_level(cur, bid, key))

            cur.execute(
                f"""
                UPDATE {table_name}
                SET entry_date = %s, entry_month = %s, product_code = %s, product_name = %s,
                    quantity = %s, quantity_unit = %s, product_category = %s, unit_price = %s,
                    total_amount = %s, note = %s
                WHERE id = %s AND business_id = %s
                """,
                (entry_date, entry_month, new_code, product_name, quantity, unit,
                 product_category, unit_price, total_amount, note, record_id, bid),
            )

            if not data.get("confirm_oversell"):
                problem = _check_negative_stock(cur, bid, before, names)
                if problem:
                    conn.rollback()
                    return _oversell_response(*problem)
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True, "message": f"{entry_type.capitalize()} record updated."}), 200


@dashboard_bp.delete("/api/entries/<entry_type>/<int:record_id>")
def delete_entry(entry_type, record_id):
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    entry_type = (entry_type or "").strip().lower()
    if entry_type not in ("sales", "purchase"):
        return jsonify({"ok": False, "message": "Entry type must be sales or purchase."}), 400

    table_name = _table_for_type(entry_type)
    bid = business["id"]
    confirmed = (request.args.get("confirm_oversell") or "") == "1"

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, product_code, product_name FROM {table_name} WHERE id = %s AND business_id = %s",
                (record_id, bid),
            )
            old = cur.fetchone()
            if not old:
                return jsonify({"ok": False, "message": "Record not found."}), 404

            code = (old.get("product_code") or "").strip().lower()
            before = {code: _stock_level(cur, bid, code)} if code else {}
            names = {code: old.get("product_name")} if code else {}

            cur.execute(f"DELETE FROM {table_name} WHERE id = %s AND business_id = %s", (record_id, bid))

            if entry_type == "purchase" and not confirmed:
                problem = _check_negative_stock(cur, bid, before, names)
                if problem:
                    conn.rollback()
                    return _oversell_response(*problem)
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True, "message": f"{entry_type.capitalize()} record deleted."}), 200


@dashboard_bp.post("/api/entries/extract-ai")
def extract_ai_entry():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    entry_type = (request.form.get("entry_type") or "sales").strip().lower()
    if entry_type not in ("sales", "purchase"):
        return jsonify({"ok": False, "message": "Document type must be sales or purchase."}), 400

    target_month = (request.form.get("entry_month") or "").strip() or None
    note = (request.form.get("note") or "").strip()
    file = request.files.get("document")

    if not file or not file.filename:
        return jsonify({"ok": False, "message": "Please choose a document or image file to upload."}), 400

    if not _allowed_file(file.filename):
        return jsonify({
            "ok": False,
            "message": "Unsupported file format. Allowed: Excel (.xlsx, .xls, .csv), PDF (.pdf), DOC (.doc, .docx), and Images.",
        }), 400

    rows, err_msg = extract_document_with_ai_plugin(
        file_storage=file,
        entry_type=entry_type,
        note=note,
        business=business,
        target_month=target_month,
    )

    if err_msg or not rows:
        return jsonify({
            "ok": False,
            "rows": [],
            "message": err_msg or "Required data fields (product name, quantity, unit price) were not found in this document.",
        }), 400

    return jsonify({
        "ok": True,
        "entry_type": entry_type,
        "rows": rows,
        "message": f"Extracted {len(rows)} row(s) for {business['business_name']}. Review and send to cloud database.",
    }), 200


@dashboard_bp.post("/api/entries/bulk")
def save_bulk_entries():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    entry_type = (data.get("entry_type") or "sales").strip().lower()
    if entry_type not in ("sales", "purchase"):
        return jsonify({"ok": False, "message": "Entry type must be sales or purchase."}), 400

    default_month = (data.get("entry_month") or "").strip() or None
    confirm_oversell = bool(data.get("confirm_oversell"))
    oversold: list[str] = []
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        return jsonify({"ok": False, "message": "No extracted rows provided to save."}), 400

    table_name = _table_for_type(entry_type)
    inserted = 0
    skipped = 0
    saved_months = set()

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            for r in rows:
                if not isinstance(r, dict):
                    continue
                product_name = (r.get("product_name") or "").strip()
                if not product_name:
                    continue
                row_month = _derive_month(r.get("date"), r.get("entry_month") or default_month)
                entry_date = _normalize_date(r.get("date"), row_month)
                product_category = (r.get("product_category") or "").strip() or business.get("category") or "Other"
                note = (r.get("note") or "").strip() or None
                try:
                    quantity = float(r.get("quantity", 1))
                    unit_price = float(r.get("unit_price", 0))
                except (TypeError, ValueError):
                    continue

                if quantity <= 0 or unit_price < 0:
                    continue

                total_amount = round(quantity * unit_price, 2)
                product_code = _resolve_product_code(cur, business["id"], product_name, r.get("product_code"))
                unit, _family, factor = _normalize_unit(r.get("quantity_unit"))
                if _unit_conflict(cur, business["id"], product_code, unit):
                    skipped += 1
                    continue
                if entry_type == "sales" and not confirm_oversell:
                    # Rows saved earlier in this loop are already counted (same transaction).
                    level = _stock_level(cur, business["id"], product_code)
                    if round(quantity * factor, 3) > level:
                        stock_unit = _product_unit(cur, business["id"], product_code) or unit
                        oversold.append(
                            f"{product_name} (in stock {_fmt_stock(max(level, 0), stock_unit)}, "
                            f"sale {_fmt_qty(quantity)} {unit})"
                        )
                cur.execute(
                    f"""
                    INSERT INTO {table_name} (
                        business_id, entry_date, entry_month, product_code, product_name, quantity, quantity_unit,
                        product_category, unit_price, total_amount, note, source_type
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ai_document')
                    """,
                    (
                        business["id"],
                        entry_date,
                        row_month,
                        product_code,
                        product_name,
                        quantity,
                        unit,
                        product_category,
                        unit_price,
                        total_amount,
                        note,
                    ),
                )
                inserted += 1
                saved_months.add(row_month)

            if oversold:
                conn.rollback()
                return jsonify({
                    "ok": False,
                    "needs_confirm": True,
                    "message": "Not enough stock for: " + "; ".join(oversold) + ".",
                }), 409
        conn.commit()
    finally:
        conn.close()

    if inserted == 0:
        msg = "No valid rows could be saved."
        if skipped:
            msg += f" {skipped} row(s) were skipped because their unit does not match the product's existing unit."
        return jsonify({"ok": False, "message": msg}), 400

    months_label = ", ".join(sorted(saved_months))
    return jsonify({
        "ok": True,
        "inserted": inserted,
        "months": sorted(saved_months),
        "skipped": skipped,
        "message": (
            f"Saved {inserted} {entry_type} record(s) for {business['business_name']} ({months_label})."
            + (f" {skipped} row(s) skipped: unit does not match the product's existing unit." if skipped else "")
        ),
    }), 201


def _compute_commission_summary(cur, business_id: int, target_month: str, rate: float) -> dict:
    """Computes current month commission, prior balance/credit, and total payable/credit."""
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

    current_sales = round(sales_map.get(target_month, 0.0), 2)
    current_commission = round(current_sales * rate, 2)

    # Prior months (strictly before target_month): positive = unpaid balance added, negative = overpayment credit reduced
    prior_months = sorted(set(sales_map.keys()) | set(paid_map.keys()))
    prior_net = 0.0
    for m in prior_months:
        if m < target_month:
            m_comm = round(sales_map.get(m, 0.0) * rate, 2)
            m_paid = round(paid_map.get(m, 0.0), 2)
            prior_net += (m_comm - m_paid)

    prior_net = round(prior_net, 2)
    carried_balance = round(max(prior_net, 0.0), 2)
    overpayment_credit = round(max(-prior_net, 0.0), 2)

    paid_this_month = round(paid_map.get(target_month, 0.0), 2)
    net_total_for_month = round(current_commission + carried_balance - overpayment_credit - paid_this_month, 2)

    amount_due_now = round(max(net_total_for_month, 0.0), 2)
    remaining_credit = round(max(-net_total_for_month, 0.0), 2)

    return {
        "month": target_month,
        "month_sales": current_sales,
        "commission_rate_pct": round(rate * 100, 2),
        "current_commission": current_commission,
        "carried_balance": carried_balance,
        "overpayment_credit": overpayment_credit,
        "paid_this_month": paid_this_month,
        "commission_due": amount_due_now,
        "remaining_credit": remaining_credit,
    }


MAX_PAYMENT_AMOUNT = 10_000_000


def _valid_month(value: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value or ""))


def _luhn_ok(number: str) -> bool:
    total, alt = 0, False
    for ch in reversed(number):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


SLIP_TYPES = {"pdf", "png", "jpg", "jpeg", "webp"}


@dashboard_bp.get("/api/dashboard/payments")
def customer_payments_list():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    month = (request.args.get("month") or datetime.now().strftime("%Y-%m")).strip()
    if not _valid_month(month):
        month = datetime.now().strftime("%Y-%m")
    year = (request.args.get("year") or "").strip()

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            summary = _compute_commission_summary(cur, business["id"], month, rate)

            sql = """
                SELECT id, payment_month, amount, payment_type, card_last4, slip_filename, slip_url, status, admin_note, created_at
                FROM payments
                WHERE business_id = %s
            """
            params: list = [business["id"]]
            if re.match(r"^\d{4}$", year):
                sql += " AND payment_month LIKE %s"
                params.append(f"{year}-%")
            sql += " ORDER BY created_at DESC, id DESC"
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        **summary,
        "payments": [
            {
                "id": r["id"],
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


@dashboard_bp.post("/api/dashboard/payments/card")
def customer_pay_card():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    payment_month = (data.get("payment_month") or datetime.now().strftime("%Y-%m")).strip()
    card_num = re.sub(r"\D", "", data.get("card_number") or "")
    try:
        amount = round(float(data.get("amount") or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0

    if not _valid_month(payment_month):
        return jsonify({"ok": False, "message": "Invalid payment month."}), 400
    if not (12 <= len(card_num) <= 19):
        return jsonify({"ok": False, "message": "Card number must be 12 to 19 digits."}), 400
    # Demo mode accepts any number. Set CARD_LUHN_CHECK=1 to reject numbers that fail the real card checksum.
    if os.getenv("CARD_LUHN_CHECK", "0").strip() == "1" and not _luhn_ok(card_num):
        return jsonify({"ok": False, "message": "This card number is not valid. Please check it."}), 400
    if amount <= 0 or amount > MAX_PAYMENT_AMOUNT:
        return jsonify({"ok": False, "message": f"Enter an amount between 0.01 and {MAX_PAYMENT_AMOUNT:,}."}), 400

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            before_sum = _compute_commission_summary(cur, business["id"], payment_month, rate)
            cur.execute(
                """
                INSERT INTO payments (business_id, payment_month, amount, payment_type, card_last4, status)
                VALUES (%s, %s, %s, 'Card', %s, 'Verified')
                """,
                (business["id"], payment_month, amount, card_num[-4:]),
            )
            after_sum = _compute_commission_summary(cur, business["id"], payment_month, rate)
        conn.commit()
    finally:
        conn.close()

    remain = after_sum["commission_due"]
    over = after_sum["remaining_credit"]
    status_note = ""
    if remain > 0:
        status_note = f" Partial payment received: remaining balance is Rs. {remain:,.2f}."
    elif over > 0:
        status_note = f" Overpayment credit of Rs. {over:,.2f} will reduce next month's commission."

    mailed = False
    if business.get("email"):
        mailed = _send_customer_mail(
            business["email"],
            f"SalesPilot Payment Verified — {business['business_name']} ({payment_month})",
            f"Dear {business['owner_name']},\n\n"
            f"Your card payment of Rs. {amount:,.2f} for {business['business_name']} ({payment_month}) is Verified.\n"
            f"{status_note.strip()}\n\nThank you,\nSalesPilot Team",
        )

    return jsonify({
        "ok": True,
        "remaining_balance": remain,
        "remaining_credit": over,
        "message": f"Card payment of Rs. {amount:,.2f} verified.{status_note}" + (" Confirmation email sent." if mailed else ""),
    }), 201


@dashboard_bp.post("/api/dashboard/payments/slip")
def customer_upload_slip():
    business = get_logged_in_business()
    if not business:
        return jsonify({"ok": False, "message": "Unauthorized"}), 401

    payment_month = (request.form.get("payment_month") or datetime.now().strftime("%Y-%m")).strip()
    try:
        amount = round(float(request.form.get("amount") or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0

    if not _valid_month(payment_month):
        return jsonify({"ok": False, "message": "Invalid payment month."}), 400

    file = request.files.get("slip")
    if not file or not file.filename or amount <= 0 or amount > MAX_PAYMENT_AMOUNT:
        return jsonify({"ok": False, "message": "Please upload a bank slip and enter a valid amount."}), 400

    fname = secure_filename(file.filename)
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    if ext not in SLIP_TYPES:
        return jsonify({"ok": False, "message": "Slip must be a PDF, PNG, JPG or WEBP file."}), 400

    raw = file.read()
    if len(raw) > 4 * 1024 * 1024:
        return jsonify({"ok": False, "message": "Slip file must be under 4 MB."}), 400

    mime = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
            "jpeg": "image/jpeg", "webp": "image/webp"}[ext]

    slip_url, upload_err = _upload_to_cloudinary(raw, fname, mime)
    if upload_err or not slip_url:
        return jsonify({"ok": False, "message": upload_err or "Could not upload slip to Cloudinary."}), 503

    conn = _get_dashboard_db()
    try:
        with conn.cursor() as cur:
            rate = _get_commission_rate(cur)
            summary = _compute_commission_summary(cur, business["id"], payment_month, rate)
            cur.execute(
                """
                INSERT INTO payments (business_id, payment_month, amount, payment_type, slip_filename, slip_mime, slip_url, status)
                VALUES (%s, %s, %s, 'Bank Slip', %s, %s, %s, 'Pending')
                """,
                (business["id"], payment_month, amount, fname, mime, slip_url),
            )
        conn.commit()
    finally:
        conn.close()

    remain = round(max(summary["commission_due"] - amount, 0.0), 2)
    partial_msg = f" Note: Remaining balance for {payment_month} is Rs. {remain:,.2f}." if remain > 0 else ""

    if remain > 0 and business.get("email"):
        _send_customer_mail(
            business["email"],
            f"SalesPilot Partial Slip Received — {business['business_name']} ({payment_month})",
            f"Dear {business['owner_name']},\n\n"
            f"We received your bank slip of Rs. {amount:,.2f} for {business['business_name']} ({payment_month}). "
            f"Remaining balance after verification: Rs. {remain:,.2f}.\n\nSalesPilot Team",
        )

    return jsonify({
        "ok": True,
        "slip_url": slip_url,
        "remaining_balance": remain,
        "message": f"Bank slip uploaded to Cloudinary! Admin notified.{partial_msg}",
    }), 201