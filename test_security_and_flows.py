"""
Боен автоматизиран одит за „Изрядно“ (Multi-Tenant сигурност, RBAC, PIN отнемане на сесия,
качвания, експорти, Архив, Сверка и Счетоводен Auto-Auditor).

Работи 100% ЛОКАЛНО върху временна SQLite база — НЕ пипа Neon продукционната база
и НЕ харчи никакъв Gemini API ресурс (0 заявки).

Стартиране:
  python test_security_and_flows.py
"""
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import datetime

# 1. Изолираме средата ПРЕДИ да импортираме server.* (без DATABASE_URL -> локален временен SQLite!)
os.environ.pop("DATABASE_URL", None)
os.environ["ALLOW_SQLITE_FALLBACK"] = "1"
os.environ["SESSION_SECRET"] = "test-secret-key-izriadno-audit-2026"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

TMP_DIR = tempfile.mkdtemp(prefix="izriadno_audit_")
TMP_DB = os.path.join(TMP_DIR, "test_fakturi.db")
TMP_UPLOADS = os.path.join(TMP_DIR, "uploads")
TMP_EXPORTS = os.path.join(TMP_DIR, "exports")
os.makedirs(TMP_UPLOADS, exist_ok=True)
os.makedirs(TMP_EXPORTS, exist_ok=True)

import server.database as db
db.DB_PATH = TMP_DB

import server.main as app_main
app_main.UPLOAD_DIR = TMP_UPLOADS
app_main.EXPORT_DIR = TMP_EXPORTS
db.init_db()

import http.cookiejar
import json
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
import uvicorn
import engine
import jev_advisor


PASSED = 0
FAILED = []
SERVER_BASE = ""


class _Resp:
    def __init__(self, status_code: int, body: bytes, headers: dict):
        self.status_code = status_code
        self.content = body
        self.text = body.decode("utf-8", errors="replace")
        self.headers = {k.lower(): v for k, v in headers.items()}

    def json(self):
        return json.loads(self.text)


class CookieClient:
    """Чист stdlib HTTP клиент с истински CookieJar (без нужда от httpx)."""
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def _request(self, method: str, path: str, json_body=None, data=None, files=None):
        url = self.base_url + path
        headers = {}
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif files is not None:
            boundary = f"----IzriadnoAudit{uuid.uuid4().hex}"
            parts = []
            for k, v in (data or {}).items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
            for k, (fname, fobj, ctype) in files.items():
                fbytes = fobj.read()
                parts.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\nContent-Type: {ctype}\r\n\r\n".encode("utf-8")
                    + fbytes + b"\r\n"
                )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=15) as r:
                return _Resp(r.status, r.read(), dict(r.headers.items()))
        except urllib.error.HTTPError as e:
            return _Resp(e.code, e.read(), dict(e.headers.items()))

    def get(self, path: str):
        return self._request("GET", path)

    def post(self, path: str, json=None, data=None, files=None):
        return self._request("POST", path, json_body=json, data=data, files=files)

    def put(self, path: str, json=None):
        return self._request("PUT", path, json_body=json)

    def delete(self, path: str):
        return self._request("DELETE", path)


def _start_test_server():
    global SERVER_BASE
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    SERVER_BASE = f"http://127.0.0.1:{port}"
    cfg = uvicorn.Config(app_main.app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(50):
        try:
            urllib.request.urlopen(SERVER_BASE + "/", timeout=1).read()
            break
        except Exception:
            time.sleep(0.1)
    return srv


def check(name: str, condition: bool, detail: str = ""):
    global PASSED
    if condition:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  -->  {detail}")


def make_client():
    return CookieClient(SERVER_BASE)


def run_all_tests():
    print("=" * 72)
    print("  ИЗРЯДНО — БОЕН ОДИТ ЗА СИГУРНОСТ, MULTI-TENANT ИЗОЛАЦИЯ И ПОТОЦИ")
    print("=" * 72)

    # Seed Admin + 2 Accountants directly in temp DB with known passwords
    conn = db.get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, username FROM users WHERE role='admin' LIMIT 1")
    adm = cur.fetchone()
    if adm:
        admin_user = adm["username"]
        cur.execute("UPDATE users SET password_hash=? WHERE id=?", (db.hash_password("AdminTest123!"), adm["id"]))
    else:
        admin_user = "admin_test"
        cur.execute(
            "INSERT INTO users (username, password_hash, role, full_name, approval_status) VALUES (?,?,?,?,'approved')",
            (admin_user, db.hash_password("AdminTest123!"), "admin", "Test Admin"),
        )
    cur.execute(
        "INSERT INTO users (username, password_hash, role, full_name, approval_status) VALUES (?,?,?,?,'approved')",
        ("acc_a", db.hash_password("PassA123!"), "accountant", "Счетоводител А"),
    )
    acc_a_id = cur.lastrowid
    cur.execute(
        "INSERT INTO users (username, password_hash, role, full_name, approval_status) VALUES (?,?,?,?,'approved')",
        ("acc_b", db.hash_password("PassB123!"), "accountant", "Счетоводител Б"),
    )
    acc_b_id = cur.lastrowid
    conn.commit()
    conn.close()

    c_anon = make_client()
    c_admin = make_client()
    c_a = make_client()
    c_b = make_client()
    c_emp = make_client()

    # ------------------------------------------------------------------
    # 1. AUTH & CACHE-CONTROL HEADERS
    # ------------------------------------------------------------------
    print("\n[1] Автентикация, Cache-Control и достъп на анонимни потребители")
    r_home = c_anon.get("/")
    check("GET / връща 200", r_home.status_code == 200, f"got {r_home.status_code}")
    check("GET / има Cache-Control: no-store", "no-store" in r_home.headers.get("cache-control", "").lower(), f"hdr={r_home.headers.get('cache-control')}")

    r_me_anon = c_anon.get("/api/auth/me")
    check("Анонимен /api/auth/me -> authenticated=False", r_me_anon.status_code == 200 and not r_me_anon.json().get("authenticated"), f"got {r_me_anon.status_code} {r_me_anon.text}")
    check("/api/auth/me има Cache-Control: no-store", "no-store" in r_me_anon.headers.get("cache-control", "").lower(), f"hdr={r_me_anon.headers.get('cache-control')}")

    check("Анонимен /api/companies -> 401", c_anon.get("/api/companies").status_code == 401)
    check("Анонимен /api/admin/packages -> 401", c_anon.get("/api/admin/packages").status_code == 401)
    check("Анонимен /api/admin/billing -> 401", c_anon.get("/api/admin/billing").status_code == 401)

    r_adm_l = c_admin.post("/api/auth/login", json={"username": admin_user, "password": "AdminTest123!"})
    check("Admin login -> 200", r_adm_l.status_code == 200, r_adm_l.text)

    r_a_l = c_a.post("/api/auth/login", json={"username": "acc_a", "password": "PassA123!"})
    check("Accountant A login -> 200", r_a_l.status_code == 200, r_a_l.text)

    r_b_l = c_b.post("/api/auth/login", json={"username": "acc_b", "password": "PassB123!"})
    check("Accountant B login -> 200", r_b_l.status_code == 200, r_b_l.text)

    # ------------------------------------------------------------------
    # 2. SETUP COMPANY A (Accountant A) & COMPANY B (Accountant B)
    # ------------------------------------------------------------------
    print("\n[2] Създаване на Фирма А (Счетоводител А) и Фирма Б (Счетоводител Б)")
    ra_comp = c_a.post("/api/companies", json={"name": "ФИРМА А ЕООД", "uic": "205551112", "mol": "Иван А"})
    check("Счетоводител А създава Фирма А", ra_comp.status_code == 200, ra_comp.text)
    ra_j = ra_comp.json()
    comp_a_id = ra_j.get("company_id") or ra_j.get("id") or (ra_j.get("company") or {}).get("id")

    ra_locs = c_a.get(f"/api/companies/{comp_a_id}/locations").json()["locations"]
    loc_a_id = ra_locs[0]["id"]
    r_pin_a = c_a.put(f"/api/locations/{loc_a_id}", json={"name": "Обект А1", "pin_code": "2468", "stock_account": "304/1/1", "revenue_account": "702/1/1"})
    check("Счетоводител А задава ПИН 2468 за Обект А1", r_pin_a.status_code == 200, r_pin_a.text)

    rb_comp = c_b.post("/api/companies", json={"name": "ФИРМА Б ООД", "uic": "131063188", "mol": "Петър Б"})
    check("Счетоводител Б създава Фирма Б", rb_comp.status_code == 200, rb_comp.text)
    rb_j = rb_comp.json()
    comp_b_id = rb_j.get("company_id") or rb_j.get("id") or (rb_j.get("company") or {}).get("id")
    loc_b_id = c_b.get(f"/api/companies/{comp_b_id}/locations").json()["locations"][0]["id"]

    # Duplicate PIN protection across companies
    r_dup_pin = c_b.put(f"/api/locations/{loc_b_id}", json={"name": "Обект Б1", "pin_code": "2468", "stock_account": "304/1/1", "revenue_account": "702/1/1"})
    check("Защита срещу дублиран ПИН 2468 в друга фирма (400/409)", r_dup_pin.status_code in (400, 409), f"got {r_dup_pin.status_code}: {r_dup_pin.text}")
    r_pin_b = c_b.put(f"/api/locations/{loc_b_id}", json={"name": "Обект Б1", "pin_code": "3579", "stock_account": "304/1/1", "revenue_account": "702/1/1"})
    check("Счетоводител Б задава уникален ПИН 3579", r_pin_b.status_code == 200, r_pin_b.text)

    # Upload a document to Company A (as Accountant A)
    fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 512 + b"\xff\xd9"
    r_up_a = c_a.post(
        "/api/upload",
        data={"company_id": str(comp_a_id), "location_id": str(loc_a_id), "year": "2026", "month": "12", "doc_type": "invoice"},
        files={"file": ("faktura_a.jpg", io.BytesIO(fake_jpg), "image/jpeg")},
    )
    check("Качване на снимка във Фирма А -> 200", r_up_a.status_code == 200, r_up_a.text)
    up_j = r_up_a.json()
    doc_a_id = up_j.get("document_id") or up_j.get("doc_id") or up_j.get("id") or (up_j.get("document") or {}).get("id")
    batch_a_id = up_j.get("batch_id") or (up_j.get("document") or {}).get("batch_id")
    if not batch_a_id:
        rb_info = c_a.get(f"/api/batches/{comp_a_id}/{loc_a_id}/2026/12").json()
        batch_a_id = (rb_info.get("batch") or {}).get("id") or rb_info.get("batch_id")

    # Admin uploads a ready monthly .xls export for Company A
    r_exp_a = c_admin.post(
        "/api/admin/upload-monthly-result",
        data={
            "company_id": str(comp_a_id),
            "location_id": str(loc_a_id),
            "year": "2026",
            "month": "12",
            "file_type": "purchase_xls",
            "doc_count": "1",
            "expected_uic": "205551112",
        },
        files={"file": ("Microinvest_Pokupki_A.xls", io.BytesIO(b"fake-xls-content"), "application/vnd.ms-excel")},
    )
    check("Админ качва готов .xls за Фирма А -> 200", r_exp_a.status_code == 200, r_exp_a.text)
    exp_a_id = r_exp_a.json().get("export_id")

    # ------------------------------------------------------------------
    # 3. MULTI-TENANT ISOLATION ATTACKS (Accountant B -> Company A)
    # ------------------------------------------------------------------
    print("\n[3] Multi-Tenant атаки: Счетоводител Б опитва да пипне Фирма А")
    rb_list = c_b.get("/api/companies").json().get("companies", [])
    check("GET /api/companies за Б НЕ съдържа Фирма А", all(c["id"] != comp_a_id for c in rb_list), f"companies={rb_list}")

    rb_spoof = c_b.get(f"/api/companies?accountant_id={acc_a_id}").json().get("companies", [])
    check("Spoof ?accountant_id=А НЕ показва Фирма А на Б", all(c["id"] != comp_a_id for c in rb_spoof), f"companies={rb_spoof}")

    def _chk403(label, resp):
        check(label, resp.status_code == 403, f"got {resp.status_code}: {resp.text[:160]}")

    _chk403("Б -> GET /api/companies/{compA} -> 403", c_b.get(f"/api/companies/{comp_a_id}"))
    _chk403("Б -> PUT /api/companies/{compA} -> 403", c_b.put(f"/api/companies/{comp_a_id}", json={"name": "HACKED", "uic": "205551112", "mol": "X"}))
    _chk403("Б -> GET /api/companies/{compA}/locations -> 403", c_b.get(f"/api/companies/{comp_a_id}/locations"))
    _chk403("Б -> POST /api/companies/{compA}/locations -> 403", c_b.post(f"/api/companies/{comp_a_id}/locations", json={"name": "Evil", "pin_code": "7777", "stock_account": "304/1/1", "revenue_account": "702/1/1"}))
    _chk403("Б -> PUT /api/locations/{locA} -> 403", c_b.put(f"/api/locations/{loc_a_id}", json={"name": "Hacked", "pin_code": "9999", "stock_account": "304/1/1", "revenue_account": "702/1/1"}))
    _chk403("Б -> GET /api/companies/{compA}/archive -> 403", c_b.get(f"/api/companies/{comp_a_id}/archive"))
    _chk403("Б -> GET /api/companies/{compA}/counter -> 403", c_b.get(f"/api/companies/{comp_a_id}/counter"))
    _chk403("Б -> GET /api/batches/{compA}/{locA}/2026/12 -> 403", c_b.get(f"/api/batches/{comp_a_id}/{loc_a_id}/2026/12"))
    _chk403("Б -> GET /api/documents/{docA}/view -> 403", c_b.get(f"/api/documents/{doc_a_id}/view"))
    _chk403("Б -> DELETE /api/documents/{docA} -> 403", c_b.delete(f"/api/documents/{doc_a_id}"))
    _chk403("Б -> POST /api/documents/{docA}/delete -> 403", c_b.post(f"/api/documents/{doc_a_id}/delete"))
    if exp_a_id:
        _chk403("Б -> GET /api/exports/{expA}/download -> 403", c_b.get(f"/api/exports/{exp_a_id}/download"))
        r_ex_an = c_anon.get(f"/api/exports/{exp_a_id}/download")
        check("Анонимен -> GET /api/exports/{expA}/download -> 401", r_ex_an.status_code == 401, f"got {r_ex_an.status_code}")
    _chk403("Б -> POST /api/upload във Фирма А -> 403", c_b.post(
        "/api/upload",
        data={"company_id": str(comp_a_id), "location_id": str(loc_a_id), "year": "2026", "month": "12", "doc_type": "invoice"},
        files={"file": ("evil.jpg", io.BytesIO(fake_jpg), "image/jpeg")},
    ))
    _chk403("Б -> POST /api/batches/{batchA}/submit -> 403", c_b.post(f"/api/batches/{batch_a_id}/submit"))

    # Accountant B tries Admin routes
    _chk403("Б -> GET /api/admin/packages -> 403", c_b.get("/api/admin/packages"))
    _chk403("Б -> GET /api/admin/billing -> 403", c_b.get("/api/admin/billing"))
    _chk403("Б -> GET /api/admin/registrations -> 403", c_b.get("/api/admin/registrations"))
    _chk403("Б -> POST /api/admin/close-month/2026/12 -> 403", c_b.post("/api/admin/close-month/2026/12"))

    # Accountant A CAN view own doc & download own export & see pending_exports_count
    ra_list = c_a.get("/api/companies").json().get("companies", [])
    comp_a_row = next((c for c in ra_list if c["id"] == comp_a_id), {})
    check("Счетоводител А вижда зелена точка (pending_exports_count >= 1)", comp_a_row.get("pending_exports_count", 0) >= 1, f"row={comp_a_row}")
    r_own_v = c_a.get(f"/api/documents/{doc_a_id}/view")
    check("Счетоводител А вижда собствената си снимка -> 200", r_own_v.status_code == 200, f"got {r_own_v.status_code}: {r_own_v.text[:120]}")
    if exp_a_id:
        r_own_e = c_a.get(f"/api/exports/{exp_a_id}/download")
        check("Счетоводител А сваля собствения си .xls -> 200", r_own_e.status_code == 200, f"got {r_own_e.status_code}")

    # ------------------------------------------------------------------
    # 4. EMPLOYEE RBAC + INSTANT PIN REVOCATION + LOGOUT
    # ------------------------------------------------------------------
    print("\n[4] Мобилен служител: RBAC, незабавно отнемане при смяна на ПИН и Изход")
    r_emp_in = c_emp.post("/api/auth/pin-login", json={"pin_code": "2468"})
    check("Служител влиза с ПИН 2468 -> 200", r_emp_in.status_code == 200, r_emp_in.text)
    check("Служител /api/auth/me -> authenticated=True", c_emp.get("/api/auth/me").json().get("authenticated") is True)

    # Employee uploads to OWN location A -> 200
    r_emp_up = c_emp.post(
        "/api/upload",
        data={"company_id": str(comp_a_id), "location_id": str(loc_a_id), "year": "2026", "month": "12", "doc_type": "invoice"},
        files={"file": ("emp_photo.jpg", io.BytesIO(fake_jpg), "image/jpeg")},
    )
    check("Служител качва снимка в своя Обект А1 -> 200", r_emp_up.status_code == 200, r_emp_up.text)

    # Employee CANNOT upload to Location B, CANNOT view Archive/Counter/Admin
    _chk403("Служител -> качване в чужд Обект Б1 -> 403", c_emp.post(
        "/api/upload",
        data={"company_id": str(comp_b_id), "location_id": str(loc_b_id), "year": "2026", "month": "12", "doc_type": "invoice"},
        files={"file": ("hack.jpg", io.BytesIO(fake_jpg), "image/jpeg")},
    ))
    _chk403("Служител -> Архив на Фирма А -> 403", c_emp.get(f"/api/companies/{comp_a_id}/archive"))
    _chk403("Служител -> Сверка на Фирма А -> 403", c_emp.get(f"/api/companies/{comp_a_id}/counter"))
    _chk403("Служител -> Admin пакети -> 403", c_emp.get("/api/admin/packages"))

    # Accountant A changes Location A PIN 2468 -> 9182
    r_pin_chg = c_a.put(f"/api/locations/{loc_a_id}", json={"name": "Обект А1", "pin_code": "9182", "stock_account": "304/1/1", "revenue_account": "702/1/1"})
    check("Счетоводител А сменя ПИН-а 2468 -> 9182", r_pin_chg.status_code == 200, r_pin_chg.text)

    # CRITICAL: Old employee cookie MUST BE IMMEDIATELY REVOKED!
    r_me_rev = c_emp.get("/api/auth/me")
    check("Старата сесия на служителя е НЕЗАБАВНО изхвърлена от /api/auth/me (authenticated=False)", not r_me_rev.json().get("authenticated"), f"got {r_me_rev.text}")
    check("Старата сесия НЕ може да качва снимки -> 401", c_emp.post(
        "/api/upload",
        data={"company_id": str(comp_a_id), "location_id": str(loc_a_id), "year": "2026", "month": "12", "doc_type": "invoice"},
        files={"file": ("revoked.jpg", io.BytesIO(fake_jpg), "image/jpeg")},
    ).status_code == 401)
    r_old_p = c_emp.post("/api/auth/pin-login", json={"pin_code": "2468"})
    check("Старият ПИН 2468 се отхвърля -> 401", r_old_p.status_code == 401, f"got {r_old_p.status_code}")
    r_new_p = c_emp.post("/api/auth/pin-login", json={"pin_code": "9182"})
    check("Новият ПИН 9182 влиза успешно -> 200", r_new_p.status_code == 200, f"got {r_new_p.status_code}: {r_new_p.text}")

    # Logout clears session cookie completely
    check("POST /api/auth/logout -> 200", c_emp.post("/api/auth/logout").status_code == 200)
    r_me_out = c_emp.get("/api/auth/me")
    check("След Изход /api/auth/me -> authenticated=False", not r_me_out.json().get("authenticated"), f"got {r_me_out.text}")

    # ------------------------------------------------------------------
    # 5. FRONTEND JS SYNTAX + ACCOUNTING AUTO-AUDITOR + DORMANT JEV
    # ------------------------------------------------------------------
    print("\n[5] Frontend JS синтаксис, Счетоводен Auto-Auditor и спящ Jev")
    html = open(os.path.join(BASE_DIR, "static", "index.html"), encoding="utf-8").read()
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    tmp_js = os.path.join(TMP_DIR, "check.js")
    with open(tmp_js, "w", encoding="utf-8") as jf:
        jf.write("\n".join(scripts))
    js_chk = subprocess.run(["node", "--check", tmp_js], capture_output=True, text=True)
    check("static/index.html минава node --check (0 JS грешки)", js_chk.returncode == 0, js_chk.stderr)

    ref = datetime.date(2026, 12, 8)
    a1 = engine.audit_parsed_invoice({"date": "07.12.2024", "partner_eik": "131063188", "net_amount": 100, "vat_amount": 20, "total_amount": 120, "invoice_num": "0000123456"}, own_uic="131333961", reference_date=ref)
    a2 = engine.audit_parsed_invoice({"date": "07.12.2026", "partner_eik": "131063189", "net_amount": 100, "vat_amount": 20, "total_amount": 120, "invoice_num": "0000123456"}, own_uic="131333961", reference_date=ref)
    a3 = engine.audit_parsed_invoice({"date": "07.12.2026", "partner_eik": "131063188", "net_amount": 100, "vat_amount": 20, "total_amount": 120, "invoice_num": "0000123456"}, own_uic="131333961", reference_date=ref)
    check("Auto-Auditor хваща стара дата 07.12.2024", (not a1["ok"]) and ("date" in a1["recheck_fields"]))
    check("Auto-Auditor хваща сбъркана цифра в ЕИК", (not a2["ok"]) and ("partner_eik" in a2["recheck_fields"]))
    check("Auto-Auditor пуска изрядна фактура", a3["ok"] is True)
    check("Jev адаптерът е спящ по подразбиране (0 заявки)", jev_advisor.is_enabled() is False)

    print("\n" + "=" * 72)
    print(f"  РЕЗУЛТАТ: {PASSED} PASSED | {len(FAILED)} FAILED")
    print("=" * 72)
    if FAILED:
        for name, detail in FAILED:
            print(f"  !!! FAILED: {name} -> {detail}")
        sys.exit(1)


if __name__ == "__main__":
    srv = _start_test_server()
    try:
        run_all_tests()
    finally:
        srv.should_exit = True
        time.sleep(0.2)
        shutil.rmtree(TMP_DIR, ignore_errors=True)
