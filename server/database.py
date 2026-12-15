import os
import re
import sqlite3
import hashlib
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "storage", "fakturi.db")

def _get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url

def is_postgres() -> bool:
    return bool(_get_database_url())

def _normalize_pg_row(row):
    if row is None:
        return None
    out = {}
    for k, v in dict(row).items():
        if isinstance(v, memoryview):
            out[k] = bytes(v)
        elif isinstance(v, datetime):
            out[k] = v.strftime("%Y-%m-%d %H:%M:%S")
        else:
            out[k] = v
    return out

class PGCursorWrapper:
    def __init__(self, raw_cursor):
        self._cur = raw_cursor
        self.lastrowid = None

    def execute(self, sql: str, params=None):
        pg_sql = sql.replace("?", "%s")
        is_insert = pg_sql.lstrip().upper().startswith("INSERT INTO")
        has_returning = "RETURNING" in pg_sql.upper()
        needs_returning_id = is_insert and not has_returning and "into app_settings" not in pg_sql.lower()
        if needs_returning_id:
            pg_sql = pg_sql.rstrip().rstrip(";") + " RETURNING id"

        if params is not None:
            self._cur.execute(pg_sql, params)
        else:
            self._cur.execute(pg_sql)

        if needs_returning_id:
            row = self._cur.fetchone()
            self.lastrowid = row["id"] if row and "id" in row else None
        return self

    def fetchone(self):
        return _normalize_pg_row(self._cur.fetchone())

    def fetchall(self):
        return [_normalize_pg_row(r) for r in self._cur.fetchall()]

    @property
    def rowcount(self):
        return self._cur.rowcount

class PGConnectionWrapper:
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self):
        from psycopg2.extras import RealDictCursor
        return PGCursorWrapper(self._conn.cursor(cursor_factory=RealDictCursor))

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

def get_connection():
    db_url = _get_database_url()
    if db_url:
        import time
        import psycopg2
        last_err = None
        for attempt in range(4):
            try:
                raw_conn = psycopg2.connect(db_url, connect_timeout=15)
                with raw_conn.cursor() as tz_cur:
                    tz_cur.execute("SET TIME ZONE 'Europe/Sofia'")
                raw_conn.commit()
                return PGConnectionWrapper(raw_conn)
            except psycopg2.OperationalError as e:
                last_err = e
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                else:
                    raise last_err
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def init_db():
    conn = get_connection()
    c = conn.cursor()
    pg = is_postgres()

    id_pk = "SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    dt_type = "TIMESTAMP" if pg else "DATETIME"
    blob_type = "BYTEA" if pg else "BLOB"
    real_type = "DOUBLE PRECISION" if pg else "REAL"

    # 1. Companies
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS companies (
            id {id_pk},
            name TEXT NOT NULL,
            uic TEXT NOT NULL UNIQUE,
            vat_number TEXT,
            mol TEXT,
            iban TEXT,
            bank_name TEXT,
            chart_of_accounts_file TEXT,
            chart_of_accounts_json TEXT,
            partner_rules_file TEXT,
            partner_rules_json TEXT,
            vat_cutoff_day INTEGER DEFAULT 14,
            accountant_user_id INTEGER,
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 2. Locations (Обекти)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS locations (
            id {id_pk},
            company_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            code TEXT NOT NULL,
            stock_account TEXT DEFAULT '3041',
            revenue_account TEXT DEFAULT '7021',
            bank_account TEXT DEFAULT '503',
            vat_purchase_account TEXT DEFAULT '453/1',
            pin_code TEXT NOT NULL,
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id)
        )
    """)

    # 3. Users (Admin, Accountant, Staff)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            id {id_pk},
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            company_id INTEGER,
            location_id INTEGER,
            full_name TEXT NOT NULL,
            firm_name TEXT,
            uic TEXT,
            phone TEXT,
            email TEXT,
            accounting_software TEXT DEFAULT 'Microinvest Делта Pro',
            approval_status TEXT DEFAULT 'approved',
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 4. Batches (Месечни пакети за обработка)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS batches (
            id {id_pk},
            company_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            status TEXT DEFAULT 'collecting',
            submitted_at {dt_type},
            processed_at {dt_type},
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(company_id, location_id, year, month),
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 5. Documents (Заснети/Качени документи в общата входяща папка)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS documents (
            id {id_pk},
            batch_id INTEGER NOT NULL,
            company_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            original_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            mime_type TEXT,
            doc_type TEXT DEFAULT 'raw',
            detected_partner TEXT,
            detected_invoice_num TEXT,
            detected_amount {real_type},
            uploaded_by TEXT,
            uploaded_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            file_data {blob_type},
            package_id INTEGER,
            is_archived INTEGER DEFAULT 0,
            archived_name TEXT,
            detected_date TEXT,
            archived_at {dt_type},
            doc_category TEXT DEFAULT 'purchase',
            accounting_period TEXT,
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 6. Packages (Номерирани пратки за обработка: Пратка №1, Пратка №2... без смесване!)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS packages (
            id {id_pk},
            batch_id INTEGER NOT NULL,
            accountant_user_id INTEGER,
            company_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            package_number INTEGER NOT NULL DEFAULT 1,
            status TEXT DEFAULT 'submitted',
            doc_count INTEGER DEFAULT 0,
            submitted_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            downloaded_at {dt_type},
            completed_at {dt_type},
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 7. Export Files (Генерирани Microinvest .xls / Z-отчет файлове)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS export_files (
            id {id_pk},
            batch_id INTEGER NOT NULL,
            package_id INTEGER,
            file_type TEXT NOT NULL,
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_data {blob_type},
            doc_count INTEGER DEFAULT 0,
            downloaded_at {dt_type},
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (package_id) REFERENCES packages(id)
        )
    """)

    # 8. App Settings (Key-Value конфигурация, напр. цена на 1 обработена фактура)
    c.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL
        )
    """)

    # 9. Support Tickets (Заявки от счетоводители към AI Помощник / Системен специалист)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS support_tickets (
            id {id_pk},
            company_id INTEGER NOT NULL,
            accountant_user_id INTEGER,
            category TEXT DEFAULT 'general',
            status TEXT DEFAULT 'open',
            summary TEXT,
            has_unread_reply INTEGER DEFAULT 0,
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            updated_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            resolved_at {dt_type},
            FOREIGN KEY (company_id) REFERENCES companies(id)
        )
    """)

    # 10. Support Messages (История на чата в профила на фирмата + прикачени скрийншоти)
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS support_messages (
            id {id_pk},
            company_id INTEGER NOT NULL,
            ticket_id INTEGER,
            sender_role TEXT NOT NULL,
            sender_name TEXT,
            category TEXT,
            content TEXT NOT NULL,
            attachment_name TEXT,
            attachment_mime TEXT,
            attachment_data {blob_type},
            created_at {dt_type} DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (ticket_id) REFERENCES support_tickets(id)
        )
    """)

    # Safe migrations for existing databases (PostgreSQL & SQLite)
    if pg:
        c.execute("ALTER TABLE companies ADD COLUMN IF NOT EXISTS chart_of_accounts_json TEXT")
        c.execute("ALTER TABLE companies ADD COLUMN IF NOT EXISTS partner_rules_file TEXT")
        c.execute("ALTER TABLE companies ADD COLUMN IF NOT EXISTS partner_rules_json TEXT")
        c.execute("ALTER TABLE companies ADD COLUMN IF NOT EXISTS vat_cutoff_day INTEGER DEFAULT 14")
        c.execute("ALTER TABLE locations ADD COLUMN IF NOT EXISTS bank_account TEXT DEFAULT '503'")
        c.execute("ALTER TABLE locations ADD COLUMN IF NOT EXISTS vat_purchase_account TEXT DEFAULT '453/1'")
        c.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS is_archived INTEGER DEFAULT 0")
        c.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS archived_name TEXT")
        c.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS detected_date TEXT")
        c.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP")
        c.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS doc_category TEXT DEFAULT 'purchase'")
        c.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS accounting_period TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS firm_name TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS uic TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS accounting_software TEXT DEFAULT 'Microinvest Делта Pro'")
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS approval_status TEXT DEFAULT 'approved'")
    else:
        c.execute("PRAGMA table_info(companies)")
        comp_cols = [row["name"] for row in c.fetchall()]
        if "accountant_user_id" not in comp_cols:
            c.execute("ALTER TABLE companies ADD COLUMN accountant_user_id INTEGER")
        if "chart_of_accounts_json" not in comp_cols:
            c.execute("ALTER TABLE companies ADD COLUMN chart_of_accounts_json TEXT")
        if "partner_rules_file" not in comp_cols:
            c.execute("ALTER TABLE companies ADD COLUMN partner_rules_file TEXT")
        if "partner_rules_json" not in comp_cols:
            c.execute("ALTER TABLE companies ADD COLUMN partner_rules_json TEXT")
        if "vat_cutoff_day" not in comp_cols:
            c.execute("ALTER TABLE companies ADD COLUMN vat_cutoff_day INTEGER DEFAULT 14")

        c.execute("PRAGMA table_info(locations)")
        loc_cols = [row["name"] for row in c.fetchall()]
        if "bank_account" not in loc_cols:
            c.execute("ALTER TABLE locations ADD COLUMN bank_account TEXT DEFAULT '503'")
        if "vat_purchase_account" not in loc_cols:
            c.execute("ALTER TABLE locations ADD COLUMN vat_purchase_account TEXT DEFAULT '453/1'")

        c.execute("PRAGMA table_info(documents)")
        doc_cols = [row["name"] for row in c.fetchall()]
        if "file_data" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN file_data BLOB")
        if "package_id" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN package_id INTEGER")
        if "is_archived" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN is_archived INTEGER DEFAULT 0")
        if "archived_name" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN archived_name TEXT")
        if "detected_date" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN detected_date TEXT")
        if "archived_at" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN archived_at DATETIME")
        if "doc_category" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN doc_category TEXT DEFAULT 'purchase'")
        if "accounting_period" not in doc_cols:
            c.execute("ALTER TABLE documents ADD COLUMN accounting_period TEXT")

    try:
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_locations_pin_unique ON locations(pin_code)")
    except Exception:
        pass

        c.execute("PRAGMA table_info(export_files)")
        exp_cols = [row["name"] for row in c.fetchall()]
        if "package_id" not in exp_cols:
            c.execute("ALTER TABLE export_files ADD COLUMN package_id INTEGER")
        if "file_data" not in exp_cols:
            c.execute("ALTER TABLE export_files ADD COLUMN file_data BLOB")
        if "doc_count" not in exp_cols:
            c.execute("ALTER TABLE export_files ADD COLUMN doc_count INTEGER DEFAULT 0")
        if "downloaded_at" not in exp_cols:
            c.execute("ALTER TABLE export_files ADD COLUMN downloaded_at DATETIME")

        c.execute("PRAGMA table_info(users)")
        user_cols = [row["name"] for row in c.fetchall()]
        if "firm_name" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN firm_name TEXT")
        if "uic" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN uic TEXT")
        if "phone" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN phone TEXT")
        if "email" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN email TEXT")
        if "accounting_software" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN accounting_software TEXT DEFAULT 'Microinvest Делта Pro'")
        if "approval_status" not in user_cols:
            c.execute("ALTER TABLE users ADD COLUMN approval_status TEXT DEFAULT 'approved'")

    c.execute("SELECT setting_value FROM app_settings WHERE setting_key = 'price_per_invoice'")
    if not c.fetchone():
        c.execute("INSERT INTO app_settings (setting_key, setting_value) VALUES ('price_per_invoice', '0.50')")

    # Seed initial pilot company and users if empty
    c.execute("SELECT COUNT(*) as count FROM companies")
    if c.fetchone()["count"] == 0:
        c.execute("""
            INSERT INTO companies (name, uic, vat_number, mol, iban, bank_name)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            "ЛОТОС Ю ЕООД",
            "131333961",
            "BG131333961",
            "ЮЛИЯ РАЙЧЕВА СТАНЕВА",
            "BG62STSA93000028055933",
            "Банка ДСК"
        ))
        company_id = c.lastrowid

        # Locations for ЛОТОС Ю
        c.execute("""
            INSERT INTO locations (company_id, name, code, stock_account, revenue_account, pin_code)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (company_id, "Обект 1 (Магазин Дружба)", "O1", "3041", "7021", "1234"))
        loc1_id = c.lastrowid

        c.execute("""
            INSERT INTO locations (company_id, name, code, stock_account, revenue_account, pin_code)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (company_id, "Обект 2 (Магазин Център)", "O2", "3042", "7022", "5678"))
        loc2_id = c.lastrowid

        # Users
        c.execute("""
            INSERT INTO users (username, password_hash, role, full_name)
            VALUES (?, ?, ?, ?)
        """, ("admin", hash_password("admin123"), "admin", "Главен Администратор"))

        c.execute("""
            INSERT INTO users (username, password_hash, role, company_id, full_name)
            VALUES (?, ?, ?, ?, ?)
        """, ("kantora", hash_password("kantora123"), "accountant", company_id, "Счетоводна Кантора „Експерт“ ООД"))
        kantora_id = c.lastrowid

        c.execute("UPDATE companies SET accountant_user_id = ? WHERE id = ?", (kantora_id, company_id))

        c.execute("""
            INSERT INTO users (username, password_hash, role, company_id, location_id, full_name)
            VALUES (?, ?, ?, ?, ?, ?)
        """, ("magazin1", hash_password("1234"), "employee", company_id, loc1_id, "Служител Обект 1 (Дружба)"))

        # Initial Active Batch: Nov 2026
        c.execute("""
            INSERT INTO batches (company_id, location_id, year, month, status)
            VALUES (?, ?, ?, ?, ?)
        """, (company_id, loc1_id, 2026, 11, "collecting"))

    # Ensure existing companies without accountant_user_id are linked to their accountant user
    c.execute("SELECT id FROM users WHERE role = 'accountant' ORDER BY id ASC LIMIT 1")
    default_acc = c.fetchone()
    if default_acc:
        c.execute("UPDATE companies SET accountant_user_id = ? WHERE accountant_user_id IS NULL", (default_acc["id"],))

    conn.commit()
    conn.close()

if __name__ == "__main__":
    init_db()
    print("Database initialized successfully! (PostgreSQL)" if is_postgres() else "Database initialized successfully! (SQLite)")
