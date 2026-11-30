import os
import sqlite3
import hashlib
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "storage", "fakturi.db")

def get_connection():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def init_db():
    conn = get_connection()
    c = conn.cursor()

    # 1. Companies
    c.execute("""
        CREATE TABLE IF NOT EXISTS companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            uic TEXT NOT NULL UNIQUE,
            vat_number TEXT,
            mol TEXT,
            iban TEXT,
            bank_name TEXT,
            chart_of_accounts_file TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 2. Locations (Обекти)
    c.execute("""
        CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            code TEXT NOT NULL,
            stock_account TEXT DEFAULT '3041',
            revenue_account TEXT DEFAULT '7021',
            pin_code TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id)
        )
    """)

    # 3. Users (Admin, Accountant, Staff)
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL, -- 'admin', 'accountant', 'employee'
            company_id INTEGER,
            location_id INTEGER,
            full_name TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 4. Batches (Месечни пакети за обработка)
    c.execute("""
        CREATE TABLE IF NOT EXISTS batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            status TEXT DEFAULT 'collecting', -- 'collecting', 'processing', 'completed'
            submitted_at DATETIME,
            processed_at DATETIME,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(company_id, location_id, year, month),
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 5. Documents (Заснети/Качени документи в общата входяща папка)
    c.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            company_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            original_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            mime_type TEXT,
            doc_type TEXT DEFAULT 'raw', -- 'raw', 'purchase', 'sale', 'bank_pdf'
            detected_partner TEXT,
            detected_invoice_num TEXT,
            detected_amount REAL,
            uploaded_by TEXT, -- 'employee', 'accountant'
            uploaded_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            file_data BLOB,
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # Safe migrations for existing databases
    c.execute("PRAGMA table_info(companies)")
    comp_cols = [row["name"] for row in c.fetchall()]
    if "accountant_user_id" not in comp_cols:
        c.execute("ALTER TABLE companies ADD COLUMN accountant_user_id INTEGER")

    c.execute("PRAGMA table_info(documents)")
    doc_cols = [row["name"] for row in c.fetchall()]
    if "file_data" not in doc_cols:
        c.execute("ALTER TABLE documents ADD COLUMN file_data BLOB")
    if "package_id" not in doc_cols:
        c.execute("ALTER TABLE documents ADD COLUMN package_id INTEGER")

    # 6. Packages (Номерирани пратки за обработка: Пратка №1, Пратка №2... без смесване!)
    c.execute("""
        CREATE TABLE IF NOT EXISTS packages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            accountant_user_id INTEGER,
            company_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            package_number INTEGER NOT NULL DEFAULT 1,
            status TEXT DEFAULT 'submitted', -- 'submitted', 'downloaded', 'completed'
            doc_count INTEGER DEFAULT 0,
            submitted_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            downloaded_at DATETIME,
            completed_at DATETIME,
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (company_id) REFERENCES companies(id),
            FOREIGN KEY (location_id) REFERENCES locations(id)
        )
    """)

    # 7. Export Files (Генерирани Microinvest .xls / .csv файлове)
    c.execute("""
        CREATE TABLE IF NOT EXISTS export_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            package_id INTEGER,
            file_type TEXT NOT NULL, -- 'purchase_xls', 'sale_xls', 'bank_xls', 'report_md'
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_data BLOB,
            doc_count INTEGER DEFAULT 0,
            downloaded_at DATETIME,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (package_id) REFERENCES packages(id)
        )
    """)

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

    # Ensure existing companies without accountant_user_id are linked to their accountant user
    c.execute("SELECT id FROM users WHERE role = 'accountant' ORDER BY id ASC LIMIT 1")
    default_acc = c.fetchone()
    if default_acc:
        c.execute("UPDATE companies SET accountant_user_id = ? WHERE accountant_user_id IS NULL", (default_acc["id"],))

    conn.commit()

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

        c.execute("""
            INSERT INTO users (username, password_hash, role, company_id, location_id, full_name)
            VALUES (?, ?, ?, ?, ?, ?)
        """, ("magazin1", hash_password("1234"), "employee", company_id, loc1_id, "Служител Обект 1 (Дружба)"))

        # Initial Active Batch: Nov 2026
        now = datetime.now()
        c.execute("""
            INSERT INTO batches (company_id, location_id, year, month, status)
            VALUES (?, ?, ?, ?, ?)
        """, (company_id, loc1_id, 2026, 11, "collecting"))

        conn.commit()

    conn.close()

if __name__ == "__main__":
    init_db()
    print("Database initialized successfully!")
