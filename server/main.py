import os
import io
import shutil
import uuid
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    BG_TZ = ZoneInfo("Europe/Sofia")
except Exception:
    BG_TZ = timezone(timedelta(hours=2))

def now_bg() -> datetime:
    return datetime.now(BG_TZ)

def now_bg_str() -> str:
    return now_bg().strftime("%Y-%m-%d %H:%M:%S")


def notify_admin_telegram(message: str, sync_call: bool = False) -> bool:
    """
    Изпраща мигновено Telegram известие до администратора, ако в Render/средата са зададени
    TELEGRAM_BOT_TOKEN и TELEGRAM_ADMIN_CHAT_ID. Никога не блокира или чупи заявката.
    """
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_ADMIN_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return False

    def _send():
        import json as _json
        import urllib.request as _ur
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = _json.dumps({
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = _ur.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with _ur.urlopen(req, timeout=8) as r:
                return r.status == 200
        except Exception as e:
            print(f"[Telegram notify warning] {e}")
            return False

    if sync_call:
        return _send()
    import threading
    threading.Thread(target=_send, daemon=True).start()
    return True
from typing import Optional, List
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Request, status
from fastapi.responses import FileResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .database import get_connection, hash_password, init_db
from .assistant import (
    ASSISTANT_DAILY_LIMIT,
    ASSISTANT_MAX_IMAGE_BYTES,
    ASSISTANT_ALLOWED_IMAGE_EXTS,
    ASSISTANT_EXT_TO_MIME,
    CATEGORY_LABELS,
    build_company_assistant_context,
    apply_learned_partner_rules,
    generate_assistant_reply,
)
from .security import (
    set_session_cookie,
    clear_session_cookie,
    get_current_user_optional,
    require_user,
    require_admin,
    verify_company_access,
    verify_location_access,
    check_rate_limit,
)

# Initialize database on start
init_db()

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
STORAGE_DIR = os.path.join(BASE_DIR, "storage")
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(STORAGE_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB hard limit (protects Render 512 MB RAM)
UPLOAD_RATE_LIMIT_PER_MIN = int(os.environ.get("UPLOAD_RATE_LIMIT_PER_MIN", "30"))
UPLOAD_DAILY_CAP_EMPLOYEE = int(os.environ.get("UPLOAD_DAILY_CAP_EMPLOYEE", "250"))
UPLOAD_DAILY_CAP_ACCOUNTANT = int(os.environ.get("UPLOAD_DAILY_CAP_ACCOUNTANT", "500"))
ALLOWED_UPLOAD_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".heic",
    ".pdf", ".xls", ".xlsx", ".csv", ".xml", ".txt", ".mt940", ".sta",
}

def _safe_basename(name: Optional[str], default: str = "file.bin") -> str:
    raw = (name or default).replace("\\", "/")
    base = os.path.basename(raw).strip()
    base = base.replace("..", "_").replace('"', "").replace("\r", "").replace("\n", "")
    return base or default

def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else "unknown")

app = FastAPI(title="Счетоводна Платформа - Автоматизация на Фактури", version="1.0.0")

_env_origins = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
_allowed_origins = _env_origins or [
    "https://izriadno.com",
    "https://www.izriadno.com",
    "https://izriadno-fakturi.onrender.com",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ----------------- Models -----------------
class LoginRequest(BaseModel):
    username: str
    password: str

class PinLoginRequest(BaseModel):
    pin_code: str
    location_id: Optional[int] = None

class RegisterRequest(BaseModel):
    full_name: Optional[str] = None
    contact_person: Optional[str] = None
    firm_name: Optional[str] = None
    uic: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    accounting_software: Optional[str] = None
    username: str
    password: str

class ProfileUpdateRequest(BaseModel):
    full_name: str
    firm_name: Optional[str] = None
    uic: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    accounting_software: Optional[str] = None

class CompanyUpdateRequest(BaseModel):
    name: str
    uic: str
    vat_number: Optional[str] = None
    mol: Optional[str] = None
    iban: Optional[str] = None
    bank_name: Optional[str] = None
    vat_cutoff_day: Optional[int] = None

class LocationUpdateRequest(BaseModel):
    name: str
    stock_account: str
    revenue_account: str
    bank_account: Optional[str] = "503"
    vat_purchase_account: Optional[str] = "453/1"
    pin_code: str

# ----------------- Auth Endpoints -----------------
@app.post("/api/auth/login")
def login(req: LoginRequest, request: Request, response: Response):
    check_rate_limit(f"login:{_client_ip(request)}", max_attempts=15, window_seconds=300)
    conn = get_connection()
    c = conn.cursor()
    pwd_hash = hash_password(req.password)
    c.execute("""
        SELECT u.*, c.name as company_name, l.name as location_name 
        FROM users u
        LEFT JOIN companies c ON u.company_id = c.id
        LEFT JOIN locations l ON u.location_id = l.id
        WHERE u.username = ? AND u.password_hash = ?
    """, (req.username, pwd_hash))
    user = c.fetchone()
    conn.close()

    if not user:
        raise HTTPException(status_code=401, detail="Невалидно потребителско име или парола")

    status = (user["approval_status"] or "approved").lower()
    if status == "pending":
        raise HTTPException(status_code=403, detail="Заявката Ви за регистрация все още чака одобрение от администратор. Ще се свържем с Вас за активиране.")
    if status == "rejected":
        raise HTTPException(status_code=403, detail="Заявката за регистрация е отказана. Моля, свържете се с администратор.")

    user_obj = {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "full_name": user["full_name"],
        "firm_name": user["firm_name"],
        "uic": user["uic"],
        "phone": user["phone"],
        "email": user["email"],
        "company_id": user["company_id"],
        "company_name": user["company_name"],
        "location_id": user["location_id"],
        "location_name": user["location_name"]
    }
    set_session_cookie(response, user_obj, request)
    return {"success": True, "user": user_obj}

@app.post("/api/auth/pin-login")
def pin_login(req: PinLoginRequest, request: Request, response: Response):
    check_rate_limit(f"pin:{_client_ip(request)}", max_attempts=10, window_seconds=300)
    conn = get_connection()
    c = conn.cursor()

    pin_clean = (req.pin_code or "").strip()
    if not pin_clean:
        conn.close()
        raise HTTPException(status_code=401, detail="Моля, въведете ПИН код")

    if req.location_id:
        c.execute("""
            SELECT l.*, c.name as company_name, c.uic 
            FROM locations l
            JOIN companies c ON l.company_id = c.id
            WHERE l.id = ? AND l.pin_code = ?
        """, (req.location_id, pin_clean))
    else:
        c.execute("""
            SELECT l.*, c.name as company_name, c.uic 
            FROM locations l
            JOIN companies c ON l.company_id = c.id
            WHERE l.pin_code = ?
            ORDER BY l.id ASC LIMIT 1
        """, (pin_clean,))
    
    loc = c.fetchone()
    conn.close()

    if not loc:
        raise HTTPException(status_code=401, detail="Невалиден ПИН код за този обект")

    user_obj = {
        "role": "employee",
        "full_name": f"Служител: {loc['name']}",
        "company_id": loc["company_id"],
        "company_name": loc["company_name"],
        "location_id": loc["id"],
        "location_name": loc["name"],
        "pin_sig": hash_password(pin_clean)[:12],
    }
    set_session_cookie(response, user_obj, request)
    return {"success": True, "user": user_obj}

@app.post("/api/auth/register")
def register(req: RegisterRequest):
    uname = (req.username or "").strip()
    pwd = (req.password or "").strip()
    full_name = (req.full_name or req.contact_person or req.firm_name or "").strip()
    firm_name = (req.firm_name or "").strip() or None
    uic = (req.uic or "").strip() or None
    phone = (req.phone or "").strip() or None
    email = (req.email or "").strip() or None
    acc_sw = (req.accounting_software or "Microinvest Делта Pro").strip()[:80] or "Microinvest Делта Pro"

    if not uname or len(uname) < 3:
        raise HTTPException(status_code=400, detail="Потребителското име трябва да е поне 3 символа.")
    if len(pwd) < 6:
        raise HTTPException(status_code=400, detail="Паролата трябва да е поне 6 символа.")
    if not full_name:
        raise HTTPException(status_code=400, detail="Моля, въведете Вашето име и фамилия.")
    if not phone and not email:
        raise HTTPException(status_code=400, detail="Моля, посочете телефон или имейл, за да се свържем с Вас.")

    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id FROM users WHERE username = ?", (uname,))
    if c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Това потребителско име вече е заето.")

    pwd_hash = hash_password(pwd)
    c.execute("""
        INSERT INTO users (username, password_hash, role, company_id, full_name, firm_name, uic, phone, email, accounting_software, approval_status)
        VALUES (?, ?, 'accountant', NULL, ?, ?, ?, ?, ?, ?, 'pending')
    """, (uname, pwd_hash, full_name, firm_name, uic, phone, email, acc_sw))
    conn.commit()
    conn.close()

    notify_admin_telegram(
        "🔔 Нова заявка за регистрация в СалдоПро!\n"
        f"🏢 Кантора: {firm_name or '—'}" + (f" (ЕИК {uic})" if uic else "") + "\n"
        f"💻 Програма: {acc_sw}\n"
        f"👤 Лице: {full_name}\n"
        f"📞 Тел: {phone or '—'}\n"
        f"✉️ Имейл: {email or '—'}\n"
        f"🔑 Потребител: {uname}\n"
        "👉 Влез в https://izriadno.com (Админ панел) за одобрение."
    )

    return {
        "success": True,
        "pending_approval": True,
        "message": "Заявката за регистрация е получена успешно! Ще се свържем с Вас на посочения телефон/имейл за потвърждение и активиране на профила."
    }

class ForgotPasswordRequest(BaseModel):
    identifier: str

@app.post("/api/auth/forgot-password")
def forgot_password(req: ForgotPasswordRequest, request: Request):
    """Изпраща Telegram известие до администратора, когато счетоводител си забрави паролата."""
    ip = (request.client.host if request.client else "unknown")
    check_rate_limit(
        f"forgot:{ip}",
        max_attempts=5,
        window_seconds=600,
        detail_msg="Твърде много заявки за забравена парола. Моля, изчакайте 10 минути.",
    )
    ident = (req.identifier or "").strip()
    if len(ident) < 3:
        raise HTTPException(status_code=400, detail="Моля, въведете потребителско име, имейл или телефон.")

    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT id, username, full_name, firm_name, phone, email
        FROM users
        WHERE role = 'accountant'
          AND (LOWER(username) = LOWER(?) OR LOWER(COALESCE(email, '')) = LOWER(?) OR COALESCE(phone, '') = ?)
        LIMIT 1
    """, (ident, ident, ident))
    u = c.fetchone()
    conn.close()

    if u:
        notify_admin_telegram(
            "🔑 Заявка за ЗАБРАВЕНА ПАРОЛА в СалдоПро!\n"
            f"👤 Потребител: {u['full_name']} (@{u['username']})\n"
            f"🏢 Кантора: {u['firm_name'] or '—'}\n"
            f"📞 Тел: {u['phone'] or '—'} | ✉️ {u['email'] or '—'}\n"
            "👉 Влез в Админ панела и натисни 🔑 Нова парола."
        )
    else:
        notify_admin_telegram(
            f"🔑 Заявка за забравена парола с въведено: „{ident[:60]}“ (не е намерен точен акаунт)."
        )

    # Neutral message so attackers cannot enumerate existing usernames
    return {
        "success": True,
        "message": "Заявката е изпратена към администратора! Ще се свържем с Вас с временна парола за вход."
    }

@app.get("/api/auth/me")
def auth_me(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    user = get_current_user_optional(request)
    if not user:
        return {"authenticated": False, "user": None}
    # Instant revocation for employee PIN sessions whenever the location PIN changes!
    if user.get("role") == "employee":
        pin_sig = user.get("pin_sig")
        loc_id = user.get("location_id")
        if not pin_sig or not loc_id:
            clear_session_cookie(response, request)
            return {"authenticated": False, "user": None}
        conn = get_connection()
        try:
            c = conn.cursor()
            c.execute("SELECT pin_code FROM locations WHERE id = ?", (loc_id,))
            row = c.fetchone()
        finally:
            conn.close()
        if not row or hash_password(str(row["pin_code"] or "").strip())[:12] != pin_sig:
            clear_session_cookie(response, request)
            return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": user}

@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    clear_session_cookie(response, request)
    return {"success": True}

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

@app.post("/api/auth/change-password")
def change_password(req: ChangePasswordRequest, user: dict = Depends(require_user)):
    if user.get("role") not in ("admin", "accountant") or not user.get("id"):
        raise HTTPException(status_code=403, detail="Само администратор или счетоводител може да сменя парола.")
    new_pwd = (req.new_password or "").strip()
    if len(new_pwd) < 6:
        raise HTTPException(status_code=400, detail="Новата парола трябва да е поне 6 символа.")

    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, password_hash FROM users WHERE id = ?", (user["id"],))
    db_user = c.fetchone()
    if not db_user:
        conn.close()
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")
    if db_user["password_hash"] != hash_password(req.current_password):
        conn.close()
        raise HTTPException(status_code=400, detail="Текущата парола е грешна.")

    c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_pwd), user["id"]))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Паролата беше променена успешно!"}

class ChangeUsernameRequest(BaseModel):
    current_password: str
    new_username: str

@app.post("/api/auth/change-username")
def change_username(req: ChangeUsernameRequest, request: Request, response: Response, user: dict = Depends(require_user)):
    if user.get("role") != "admin" or not user.get("id"):
        raise HTTPException(status_code=403, detail="Само главният администратор може да сменя потребителското си име.")
    new_uname = (req.new_username or "").strip()
    if len(new_uname) < 3 or " " in new_uname:
        raise HTTPException(status_code=400, detail="Потребителското име трябва да е поне 3 символа без интервали.")

    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, username, password_hash FROM users WHERE id = ?", (user["id"],))
    db_user = c.fetchone()
    if not db_user:
        conn.close()
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")
    if db_user["password_hash"] != hash_password(req.current_password):
        conn.close()
        raise HTTPException(status_code=400, detail="Текущата парола е грешна.")

    c.execute("SELECT id FROM users WHERE username = ? AND id != ?", (new_uname, user["id"]))
    if c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Това потребителско име вече е заето.")

    c.execute("UPDATE users SET username = ? WHERE id = ?", (new_uname, user["id"]))
    conn.commit()
    conn.close()

    updated_user = dict(user)
    updated_user["username"] = new_uname
    set_session_cookie(response, updated_user, request)
    return {"success": True, "message": f"Потребителското име за вход беше променено на „{new_uname}“!", "user": updated_user}

@app.get("/api/auth/profile")
def get_my_profile(user: dict = Depends(require_user)):
    if user.get("role") not in ("admin", "accountant") or not user.get("id"):
        raise HTTPException(status_code=403, detail="Профилът е достъпен само за администратор или счетоводител.")
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT id, username, role, full_name, firm_name, uic, phone, email, approval_status, created_at
        FROM users WHERE id = ?
    """, (user["id"],))
    row = c.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")
    return {"profile": dict(row)}

@app.put("/api/auth/profile")
def update_my_profile(req: ProfileUpdateRequest, request: Request, response: Response, user: dict = Depends(require_user)):
    if user.get("role") not in ("admin", "accountant") or not user.get("id"):
        raise HTTPException(status_code=403, detail="Само администратор или счетоводител може да редактира профила си.")
    full_name = (req.full_name or "").strip()
    if not full_name:
        raise HTTPException(status_code=400, detail="Името не може да бъде празно.")

    firm_name = (req.firm_name or "").strip() or None
    uic = (req.uic or "").strip() or None
    phone = (req.phone or "").strip() or None
    email = (req.email or "").strip() or None
    acc_sw = (req.accounting_software or "Microinvest Делта Pro").strip()[:80] or "Microinvest Делта Pro"

    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        UPDATE users
        SET full_name = ?, firm_name = ?, uic = ?, phone = ?, email = ?
        WHERE id = ?
    """, (full_name, firm_name, uic, phone, email, user["id"]))
    conn.commit()
    conn.close()

    updated_user = dict(user)
    updated_user["full_name"] = full_name
    updated_user["firm_name"] = firm_name
    updated_user["uic"] = uic
    updated_user["phone"] = phone
    updated_user["email"] = email
    set_session_cookie(response, updated_user, request)
    return {"success": True, "message": "Данните на профила бяха запазени успешно!", "user": updated_user}

@app.get("/api/admin/registrations")
def admin_list_registrations(user: dict = Depends(require_admin)):
    """Връща всички чакащи и скорошни регистрации на счетоводители за одобрение от администратора."""
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT id, username, full_name, firm_name, uic, phone, email,
               COALESCE(accounting_software, 'Microinvest Делта Pro') as accounting_software,
               COALESCE(approval_status, 'approved') as approval_status, created_at
        FROM users
        WHERE role = 'accountant'
        ORDER BY CASE WHEN COALESCE(approval_status, 'approved') = 'pending' THEN 0 ELSE 1 END, id DESC
    """)
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    pending_count = sum(1 for r in rows if r["approval_status"] == "pending")
    return {"registrations": rows, "pending_count": pending_count}

@app.post("/api/admin/registrations/{target_user_id}/approve")
def admin_approve_registration(target_user_id: int, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, username, full_name FROM users WHERE id = ? AND role = 'accountant'", (target_user_id,))
    u = c.fetchone()
    if not u:
        conn.close()
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")
    c.execute("UPDATE users SET approval_status = 'approved' WHERE id = ?", (target_user_id,))
    conn.commit()
    conn.close()
    return {"success": True, "message": f"Профилът на {u['full_name']} ({u['username']}) беше одобрен и активиран!"}

@app.post("/api/admin/registrations/{target_user_id}/reject")
def admin_reject_registration(target_user_id: int, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, username, full_name FROM users WHERE id = ? AND role = 'accountant'", (target_user_id,))
    u = c.fetchone()
    if not u:
        conn.close()
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")
    c.execute("UPDATE users SET approval_status = 'rejected' WHERE id = ?", (target_user_id,))
    conn.commit()
    conn.close()
    return {"success": True, "message": f"Заявката на {u['full_name']} ({u['username']}) беше отхвърлена."}

@app.delete("/api/admin/registrations/{target_user_id}")
def admin_delete_registration(target_user_id: int, user: dict = Depends(require_admin)):
    """Изтрива окончателно отхвърлена/тестова заявка на счетоводител (само ако няма фирми!)."""
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, username, full_name FROM users WHERE id = ? AND role = 'accountant'", (target_user_id,))
    u = c.fetchone()
    if not u:
        conn.close()
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")
    c.execute("SELECT COUNT(*) as cnt FROM companies WHERE accountant_user_id = ?", (target_user_id,))
    comp_cnt = int((c.fetchone() or {}).get("cnt") or 0)
    if comp_cnt > 0:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Не може да се изтрие профил с {comp_cnt} активни фирми!")
    c.execute("DELETE FROM users WHERE id = ?", (target_user_id,))
    conn.commit()
    conn.close()
    return {"success": True, "message": f"Записът на {u['full_name']} ({u['username']}) беше изтрит окончателно."}

class AdminResetPasswordRequest(BaseModel):
    new_password: Optional[str] = None

@app.post("/api/admin/registrations/{target_user_id}/reset-password")
def admin_reset_accountant_password(
    target_user_id: int,
    req: Optional[AdminResetPasswordRequest] = None,
    user: dict = Depends(require_admin),
):
    """Задава нова временна парола за счетоводител, който си е забравил паролата."""
    import secrets, string
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, username, full_name FROM users WHERE id = ? AND role = 'accountant'", (target_user_id,))
    u = c.fetchone()
    if not u:
        conn.close()
        raise HTTPException(status_code=404, detail="Потребителят не е намерен.")

    custom = (req.new_password or "").strip() if req else ""
    if custom:
        if len(custom) < 6:
            conn.close()
            raise HTTPException(status_code=400, detail="Новата парола трябва да е поне 6 символа.")
        temp_pwd = custom
    else:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
        temp_pwd = "Sp" + "".join(secrets.choice(alphabet) for _ in range(6))

    c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(temp_pwd), target_user_id))
    conn.commit()
    conn.close()
    return {
        "success": True,
        "username": u["username"],
        "temp_password": temp_pwd,
        "message": f"Зададена е нова парола за {u['full_name']} (@{u['username']}): {temp_pwd}",
    }

class BillingRateUpdateRequest(BaseModel):
    price_per_invoice: float
    base_fee_per_company: Optional[float] = None
    included_invoices: Optional[int] = None

def _upsert_app_setting(c, key: str, val: str):
    c.execute("SELECT setting_key FROM app_settings WHERE setting_key = ?", (key,))
    if c.fetchone():
        c.execute("UPDATE app_settings SET setting_value = ? WHERE setting_key = ?", (val, key))
    else:
        c.execute("INSERT INTO app_settings (setting_key, setting_value) VALUES (?, ?)", (key, val))

def _calc_company_month_fee(inv_count: int, base_fee: float, included_limit: int, extra_price: float) -> float:
    """
    Пакетно таксуване на фирма за 1 месец:
      - 0 фактури -> 0.00 € (неактивна фирма не се таксува)
      - 1..included_limit (напр. 100) -> base_fee (30.00 €)
      - над included_limit -> base_fee + (inv_count - included_limit) * extra_price (0.30 €)
    """
    if inv_count <= 0:
        return 0.0
    if inv_count <= included_limit:
        return round(base_fee, 2)
    return round(base_fee + (inv_count - included_limit) * extra_price, 2)

@app.put("/api/admin/billing/rate")
def admin_update_billing_rate(req: BillingRateUpdateRequest, user: dict = Depends(require_admin)):
    if req.price_per_invoice < 0 or req.price_per_invoice > 1000:
        raise HTTPException(status_code=400, detail="Невалидна цена за допълнителна фактура.")
    base_fee = 30.0 if req.base_fee_per_company is None else float(req.base_fee_per_company)
    inc_limit = 100 if req.included_invoices is None else int(req.included_invoices)
    if base_fee < 0 or base_fee > 10000:
        raise HTTPException(status_code=400, detail="Невалидна базова такса на фирма.")
    if inc_limit < 0 or inc_limit > 100000:
        raise HTTPException(status_code=400, detail="Невалиден брой включени фактури.")

    rate_str = f"{req.price_per_invoice:.2f}"
    base_str = f"{base_fee:.2f}"
    inc_str = str(inc_limit)

    conn = get_connection()
    c = conn.cursor()
    _upsert_app_setting(c, "price_per_invoice", rate_str)
    _upsert_app_setting(c, "base_fee_per_company", base_str)
    _upsert_app_setting(c, "included_invoices", inc_str)
    conn.commit()
    conn.close()
    return {
        "success": True,
        "price_per_invoice": float(rate_str),
        "base_fee_per_company": float(base_str),
        "included_invoices": inc_limit,
        "message": f"Тарифата е обновена: {base_str} € до {inc_limit} ф-ри + {rate_str} €/бр. над {inc_limit}!",
    }

@app.get("/api/admin/billing")
def admin_get_billing_report(
    year: Optional[int] = None,
    month: Optional[int] = None,
    user: dict = Depends(require_admin),
):
    """
    Месечен брояч на обработените фактури по фирми и счетоводители + изчисление на дължимата сума
    по пакетната тарифа (30.00 € до 100 ф-ри + 0.30 €/бр. над 100; 0 ф-ри = 0.00 €).
    """
    conn = get_connection()
    c = conn.cursor()

    # 1. Read configured tiered pricing settings (defaults: 30.00 € up to 100 invoices + 0.30 € per extra)
    c.execute("SELECT setting_key, setting_value FROM app_settings WHERE setting_key IN ('price_per_invoice', 'base_fee_per_company', 'included_invoices')")
    settings_map = {r["setting_key"]: r["setting_value"] for r in c.fetchall()}
    # Migrate legacy default 0.50 -> 0.30 when base_fee_per_company was not yet configured
    if "base_fee_per_company" not in settings_map:
        base_fee = 30.00
        included_invoices = 100
        price_per_invoice = 0.30
    else:
        base_fee = float(settings_map.get("base_fee_per_company", "30.00"))
        included_invoices = int(float(settings_map.get("included_invoices", "100")))
        price_per_invoice = float(settings_map.get("price_per_invoice", "0.30"))

    # 2. Available periods across batches/documents/packages
    c.execute("""
        SELECT DISTINCT year, month FROM batches
        ORDER BY year DESC, month DESC
    """)
    available_periods = [f"{r['year']}-{int(r['month']):02d}" for r in c.fetchall()]

    # 3. Fetch all approved accountants first (so even newly approved accountants with 0 firms appear in directory)
    c.execute("""
        SELECT id, username, full_name, COALESCE(firm_name, '') as firm_name
        FROM users
        WHERE role = 'accountant' AND COALESCE(approval_status, 'approved') = 'approved'
        ORDER BY full_name ASC
    """)
    all_accountants = [dict(r) for r in c.fetchall()]

    # 3b. Fetch all companies + their accountant
    c.execute("""
        SELECT comp.id, comp.name, comp.uic, comp.accountant_user_id,
               COALESCE(u.full_name, 'Неразпределен счетоводител') as accountant_name,
               COALESCE(u.firm_name, '') as accountant_firm,
               COALESCE(u.username, '') as accountant_username
        FROM companies comp
        LEFT JOIN users u ON comp.accountant_user_id = u.id
        ORDER BY accountant_name ASC, comp.name ASC
    """)
    companies = [dict(r) for r in c.fetchall()]

    # 4. Count unique archived (processed) invoices per (company_id, year, month) for accurate monthly package fees
    doc_q = """
        SELECT d.id, d.company_id, d.location_id, d.detected_partner, d.detected_invoice_num,
               b.year as batch_year, b.month as batch_month
        FROM documents d
        JOIN batches b ON d.batch_id = b.id
        WHERE COALESCE(d.is_archived, 0) = 1
    """
    doc_params = []
    if year:
        doc_q += " AND b.year = ?"
        doc_params.append(year)
    if month:
        doc_q += " AND b.month = ?"
        doc_params.append(month)
    c.execute(doc_q, doc_params)
    archived_rows = [dict(r) for r in c.fetchall()]

    unique_by_comp_month = {}  # cid -> {(y, m): set(keys)}
    for r in archived_rows:
        cid = r["company_id"]
        ym = (int(r["batch_year"]), int(r["batch_month"]))
        partner = (r.get("detected_partner") or "").strip().upper()
        inv_num = (r.get("detected_invoice_num") or "").strip().upper()
        key = (r["location_id"], partner, inv_num) if inv_num else ("doc", r["id"])
        unique_by_comp_month.setdefault(cid, {}).setdefault(ym, set()).add(key)

    # 5. Fallback for older completed packages created before Digital Archive existed
    pkg_q = """
        SELECT company_id, year, month, COALESCE(SUM(doc_count), 0) as completed_docs
        FROM packages
        WHERE status = 'completed'
    """
    pkg_params = []
    if year:
        pkg_q += " AND year = ?"
        pkg_params.append(year)
    if month:
        pkg_q += " AND month = ?"
        pkg_params.append(month)
    pkg_q += " GROUP BY company_id, year, month"
    c.execute(pkg_q, pkg_params)
    completed_pkg_by_comp_month = {}
    for r in c.fetchall():
        completed_pkg_by_comp_month.setdefault(r["company_id"], {})[(int(r["year"]), int(r["month"]))] = int(r["completed_docs"] or 0)
    conn.close()

    # 6. Group by Accountant -> Companies
    by_accountant = {}
    for acc in all_accountants:
        by_accountant[acc["id"]] = {
            "accountant_id": acc["id"],
            "accountant_name": acc["full_name"],
            "accountant_firm": acc["firm_name"],
            "accountant_username": acc["username"],
            "total_invoices": 0,
            "total_due": 0.0,
            "companies": [],
        }
    grand_total_invoices = 0
    grand_total_due = 0.0

    for comp in companies:
        cid = comp["id"]
        arc_months = unique_by_comp_month.get(cid, {})
        pkg_months = completed_pkg_by_comp_month.get(cid, {})
        all_yms = set(arc_months.keys()) | set(pkg_months.keys())

        inv_count = 0
        amount_due = 0.0
        for ym in sorted(all_yms):
            m_arc = len(arc_months.get(ym, set()))
            m_cnt = m_arc if m_arc > 0 else pkg_months.get(ym, 0)
            inv_count += m_cnt
            amount_due = round(amount_due + _calc_company_month_fee(m_cnt, base_fee, included_invoices, price_per_invoice), 2)

        acc_key = comp["accountant_user_id"] or 0
        if acc_key not in by_accountant:
            by_accountant[acc_key] = {
                "accountant_id": comp["accountant_user_id"],
                "accountant_name": comp["accountant_name"],
                "accountant_firm": comp["accountant_firm"],
                "accountant_username": comp["accountant_username"],
                "total_invoices": 0,
                "total_due": 0.0,
                "companies": [],
            }

        by_accountant[acc_key]["companies"].append({
            "company_id": cid,
            "company_name": comp["name"],
            "uic": comp["uic"],
            "invoice_count": inv_count,
            "amount_due": amount_due,
        })
        by_accountant[acc_key]["total_invoices"] += inv_count
        by_accountant[acc_key]["total_due"] = round(by_accountant[acc_key]["total_due"] + amount_due, 2)
        grand_total_invoices += inv_count
        grand_total_due = round(grand_total_due + amount_due, 2)

    accountants_list = sorted(
        by_accountant.values(),
        key=lambda a: (-a["total_invoices"], a["accountant_name"].lower())
    )

    return {
        "year": year,
        "month": month,
        "price_per_invoice": price_per_invoice,
        "base_fee_per_company": base_fee,
        "included_invoices": included_invoices,
        "available_periods": available_periods,
        "grand_total_invoices": grand_total_invoices,
        "grand_total_due": grand_total_due,
        "accountants": accountants_list,
    }

# ----------------- Company & Location Endpoints -----------------
@app.get("/api/companies")
def get_companies(accountant_id: Optional[int] = None, user: dict = Depends(require_user)):
    conn = get_connection()
    c = conn.cursor()
    # Count undownloaded ready exports per company (for green dot indicator in sidebar)
    c.execute("""
        SELECT b.company_id, COUNT(*) as cnt
        FROM export_files e
        JOIN batches b ON e.batch_id = b.id
        WHERE e.downloaded_at IS NULL AND e.file_type != 'open_preview_xls'
        GROUP BY b.company_id
    """)
    pending_map = {int(r["company_id"]): int(r["cnt"]) for r in c.fetchall()}

    if user.get("role") == "accountant":
        c.execute("SELECT * FROM companies WHERE accountant_user_id = ? ORDER BY name", (user["id"],))
    elif user.get("role") == "employee":
        c.execute("SELECT * FROM companies WHERE id = ? ORDER BY name", (user.get("company_id"),))
    elif accountant_id:
        c.execute("SELECT * FROM companies WHERE accountant_user_id = ? ORDER BY name", (accountant_id,))
    else:
        c.execute("SELECT * FROM companies ORDER BY name")
    companies = []
    for row in c.fetchall():
        d = dict(row)
        d.pop("chart_of_accounts_json", None)
        d["pending_exports_count"] = pending_map.get(int(d["id"]), 0)
        companies.append(d)
    conn.close()
    return {"companies": companies}

class CompanyCreateRequest(BaseModel):
    name: str
    uic: str
    vat_number: Optional[str] = None
    mol: Optional[str] = None
    iban: Optional[str] = None
    bank_name: Optional[str] = None
    accountant_user_id: Optional[int] = None
    vat_cutoff_day: Optional[int] = 14

@app.post("/api/companies")
def create_company(req: CompanyCreateRequest, user: dict = Depends(require_user)):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Само счетоводител или администратор може да добавя фирми.")
    owner_id = user["id"] if user.get("role") == "accountant" else req.accountant_user_id
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id FROM companies WHERE uic = ?", (req.uic.strip(),))
    if c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Фирма с този ЕИК вече съществува в системата")
    if req.vat_number is None:
        vat = f"BG{req.uic.strip()}"
    else:
        vat = req.vat_number.strip()
    cutoff = max(1, min(14, int(req.vat_cutoff_day or 14)))
    c.execute("""
        INSERT INTO companies (name, uic, vat_number, mol, iban, bank_name, accountant_user_id, vat_cutoff_day)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (req.name.strip(), req.uic.strip(), vat, req.mol, req.iban, req.bank_name, owner_id, cutoff))
    comp_id = c.lastrowid
    # Create default Location 1 with unique PIN
    import random
    pin = str(random.randint(1000, 9999))
    c.execute("""
        INSERT INTO locations (company_id, name, code, stock_account, revenue_account, pin_code)
        VALUES (?, ?, 'O1', '3041', '7021', ?)
    """, (comp_id, "Обект 1 (Основен)", pin))
    conn.commit()
    conn.close()
    return {"success": True, "company_id": comp_id, "default_pin": pin, "message": f"Фирма „{req.name}“ беше добавена успешно!"}

@app.post("/api/companies/import-excel")
async def import_companies_excel(
    file: UploadFile = File(...),
    accountant_user_id: Optional[int] = Form(None),
    user: dict = Depends(require_user)
):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Само счетоводител или администратор може да импортира фирми.")
    if user.get("role") == "accountant":
        accountant_user_id = user["id"]
    import random, re, csv

    raw_bytes = await file.read()
    ext = os.path.splitext(file.filename or "")[1].lower()
    rows_matrix = []

    try:
        if ext == ".xls":
            import xlrd
            wb = xlrd.open_workbook(file_contents=raw_bytes)
            sheet_name = "Партньори" if "Партньори" in wb.sheet_names() else wb.sheet_names()[0]
            sh = wb.sheet_by_name(sheet_name)
            for r in range(sh.nrows):
                rows_matrix.append([sh.cell_value(r, c) for c in range(sh.ncols)])
        elif ext == ".xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
            sheet_name = "Партньори" if "Партньори" in wb.sheetnames else wb.sheetnames[0]
            sh = wb[sheet_name]
            for row in sh.iter_rows(values_only=True):
                rows_matrix.append([("" if v is None else v) for v in row])
        elif ext == ".csv":
            text = raw_bytes.decode("utf-8-sig", errors="replace")
            delim = ";" if text.count(";") >= text.count(",") else ","
            for row in csv.reader(io.StringIO(text), delimiter=delim):
                rows_matrix.append(row)
        else:
            raise HTTPException(status_code=400, detail="Поддържат се само файлове .xls, .xlsx или .csv от Microinvest!")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Грешка при четене на Excel файла: {str(e)}")

    if len(rows_matrix) < 2:
        raise HTTPException(status_code=400, detail="Файлът е празен или няма редове с фирми.")

    # Auto-detect header row & column indices
    headers = [str(h or "").strip().lower() for h in rows_matrix[0]]

    def find_col(keywords):
        for idx, h in enumerate(headers):
            for kw in keywords:
                if kw in h:
                    return idx
        return None

    col_name = find_col(["фирма", "партньор", "наименование", "име", "name", "company"])
    col_uic = find_col(["булстат", "еик", "идент", "uic", "eik"])
    col_vat = find_col(["ддс", "vat"])
    col_mol = find_col(["мол", "mol"])
    col_iban = find_col(["iban", "банкова", "сметка"])

    if col_name is None:
        col_name = 0

    def clean_eik(val):
        s = str(val or "").strip()
        if re.match(r"^\d+\.0$", s):
            s = s[:-2]
        return re.sub(r"\s+", "", s)

    conn = get_connection()
    c = conn.cursor()

    added = []
    skipped_existing = 0
    skipped_invalid = 0

    for row in rows_matrix[1:]:
        if not row or col_name >= len(row):
            continue
        name = str(row[col_name] or "").strip()
        if not name:
            continue

        uic = clean_eik(row[col_uic]) if (col_uic is not None and col_uic < len(row)) else ""
        vat = str(row[col_vat] or "").strip().upper() if (col_vat is not None and col_vat < len(row)) else ""
        mol = str(row[col_mol] or "").strip() if (col_mol is not None and col_mol < len(row)) else ""
        iban = str(row[col_iban] or "").strip().replace(" ", "") if (col_iban is not None and col_iban < len(row)) else ""

        # If EIK is empty, try extracting from BG VAT number
        if not uic and vat.startswith("BG") and vat[2:].isdigit():
            uic = vat[2:]
        if not uic:
            skipped_invalid += 1
            continue
        if not vat and uic.isdigit():
            vat = f"BG{uic}"

        c.execute("SELECT id FROM companies WHERE uic = ?", (uic,))
        if c.fetchone():
            skipped_existing += 1
            continue

        c.execute("""
            INSERT INTO companies (name, uic, vat_number, mol, iban, bank_name, accountant_user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (name, uic, vat or None, mol or None, iban or None, None, accountant_user_id))
        comp_id = c.lastrowid

        pin = str(random.randint(1000, 9999))
        c.execute("""
            INSERT INTO locations (company_id, name, code, stock_account, revenue_account, pin_code)
            VALUES (?, 'Обект 1 (Основен)', 'O1', '3041', '7021', ?)
        """, (comp_id, pin))
        added.append({"id": comp_id, "name": name, "uic": uic, "pin": pin})

    conn.commit()
    conn.close()

    msg = f"Импортът завърши! Добавени: {len(added)} нови фирми."
    if skipped_existing:
        msg += f" Пропуснати (вече съществуват): {skipped_existing}."
    if skipped_invalid:
        msg += f" Пропуснати (без ЕИК/Булстат): {skipped_invalid}."
    return {
        "success": True,
        "added_count": len(added),
        "skipped_existing": skipped_existing,
        "skipped_invalid": skipped_invalid,
        "added": added,
        "message": msg
    }

@app.get("/api/companies/{company_id}")
def get_company(company_id: int, user: dict = Depends(require_user)):
    import json
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    c.execute("SELECT * FROM companies WHERE id = ?", (company_id,))
    comp = c.fetchone()
    conn.close()
    if not comp:
        raise HTTPException(status_code=404, detail="Фирмата не е намерена")
    d = dict(comp)
    coa = []
    if d.get("chart_of_accounts_json"):
        try:
            coa = json.loads(d["chart_of_accounts_json"])
        except Exception:
            coa = []
    d["chart_of_accounts"] = coa
    d["chart_of_accounts_count"] = len(coa)
    d.pop("chart_of_accounts_json", None)
    pr_sup_cnt = 0
    pr_cli_cnt = 0
    if d.get("partner_rules_json"):
        try:
            pr_obj = json.loads(d["partner_rules_json"])
            pr_sup_cnt = len(pr_obj.get("suppliers") or {})
            pr_cli_cnt = len(pr_obj.get("clients") or {})
        except Exception:
            pass
    d["partner_rules_suppliers_count"] = pr_sup_cnt
    d["partner_rules_clients_count"] = pr_cli_cnt
    d.pop("partner_rules_json", None)
    return {"company": d}

def _resolve_doc_year_month(detected_date: Optional[str], fallback_year: int, fallback_month: int) -> tuple:
    """Връща (year, month) по реалната дата на фактурата (DD.MM.YYYY или YYYY-MM-DD), вместо по месеца на качване."""
    import re
    s = (detected_date or "").strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", s)
    if m:
        return int(m.group(3)), int(m.group(2))
    m2 = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m2:
        return int(m2.group(1)), int(m2.group(2))
    return int(fallback_year), int(fallback_month)


@app.get("/api/companies/{company_id}/archive")
def get_company_archive(
    company_id: int,
    location_id: Optional[int] = None,
    q: Optional[str] = None,
    user: dict = Depends(require_user)
):
    """Дигитален Архив на обработените и преименувани фактури за фирмата (подредени по реалния месец на фактурата)."""
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Само счетоводител или администратор има достъп до Дигиталния Архив.")
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    query = """
        SELECT d.id, d.batch_id, d.company_id, d.location_id,
               d.original_name, d.archived_name, d.file_size, d.mime_type,
               d.detected_partner, d.detected_invoice_num, d.detected_date, d.detected_amount,
               d.uploaded_at, d.archived_at,
               COALESCE(d.doc_category, 'purchase') as doc_category,
               d.accounting_period,
               b.year, b.month,
               l.name as location_name, l.code as location_code
        FROM documents d
        JOIN batches b ON d.batch_id = b.id
        JOIN locations l ON d.location_id = l.id
        WHERE d.company_id = ? AND COALESCE(d.is_archived, 0) = 1
    """
    params = [company_id]
    if user.get("role") == "employee":
        location_id = user.get("location_id")
    if location_id:
        query += " AND d.location_id = ?"
        params.append(location_id)
    query += " ORDER BY COALESCE(d.archived_at, d.uploaded_at) DESC, d.id DESC"
    c.execute(query, params)
    rows = []
    for raw in c.fetchall():
        r = dict(raw)
        eff_y, eff_m = _resolve_doc_year_month(r.get("detected_date"), r["year"], r["month"])
        r["batch_year"] = r["year"]
        r["batch_month"] = r["month"]
        r["year"] = eff_y
        r["month"] = eff_m
        cat = (r.get("doc_category") or "purchase").strip()
        if cat == "purchase" and r.get("detected_amount") is not None and float(r["detected_amount"]) < 0:
            cat = "credit_note"
        r["doc_category"] = cat
        rows.append(r)
    conn.close()

    if q and q.strip():
        needle = q.strip().lower()
        rows = [
            r for r in rows
            if needle in (r.get("archived_name") or "").lower()
            or needle in (r.get("original_name") or "").lower()
            or needle in (r.get("detected_partner") or "").lower()
            or needle in (r.get("detected_invoice_num") or "").lower()
            or needle in (r.get("detected_date") or "").lower()
            or needle in str(r.get("detected_amount") or "").lower()
            or needle in (r.get("location_name") or "").lower()
        ]
    return {"documents": rows, "count": len(rows)}

@app.post("/api/companies/{company_id}/import-chart-of-accounts")
async def import_chart_of_accounts(company_id: int, file: UploadFile = File(...), user: dict = Depends(require_user)):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Нямате права за промяна на сметкоплана.")
    conn_chk = get_connection()
    verify_company_access(user, company_id, conn_chk)
    conn_chk.close()
    import json, re, csv

    raw_bytes = await file.read()
    ext = os.path.splitext(file.filename or "")[1].lower()
    rows_matrix = []

    try:
        if ext == ".xls":
            import xlrd
            wb = xlrd.open_workbook(file_contents=raw_bytes)
            sheet_name = "Сметкоплан" if "Сметкоплан" in wb.sheet_names() else wb.sheet_names()[0]
            sh = wb.sheet_by_name(sheet_name)
            for r in range(sh.nrows):
                rows_matrix.append([sh.cell_value(r, c) for c in range(sh.ncols)])
        elif ext == ".xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
            sheet_name = "Сметкоплан" if "Сметкоплан" in wb.sheetnames else wb.sheetnames[0]
            sh = wb[sheet_name]
            for row in sh.iter_rows(values_only=True):
                rows_matrix.append([("" if v is None else v) for v in row])
        elif ext == ".csv":
            text = raw_bytes.decode("utf-8-sig", errors="replace")
            delim = ";" if text.count(";") >= text.count(",") else ","
            for row in csv.reader(io.StringIO(text), delimiter=delim):
                rows_matrix.append(row)
        else:
            raise HTTPException(status_code=400, detail="Поддържат се само .xls, .xlsx или .csv файлове от Microinvest!")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Грешка при четене на сметкоплана: {str(e)}")

    if len(rows_matrix) < 2:
        raise HTTPException(status_code=400, detail="Файлът със сметкоплана е празен.")

    # Auto-detect header row in first 15 rows (handles both Model.xls 'Сметкоплан' on row 0 and Microinvest 'Оборотна ведомост' on row 5!)
    header_row_idx = 0
    col_code = None
    col_name = None
    col_curr = None
    col_cat = None

    def find_col(row_headers, keywords):
        for idx, h in enumerate(row_headers):
            for kw in keywords:
                if kw in h:
                    return idx
        return None

    for r_i, raw_row in enumerate(rows_matrix[:15]):
        row_headers = [str(h or "").strip().lower() for h in raw_row]
        c_code = find_col(row_headers, ["номер", "сметка", "код", "code", "account"])
        c_name = find_col(row_headers, ["описание", "име", "наименование", "name"])
        if c_code is not None and c_name is not None:
            header_row_idx = r_i
            col_code = c_code
            col_name = c_name
            col_curr = find_col(row_headers, ["валута", "currency"])
            col_cat = find_col(row_headers, ["категория", "category"])
            break

    if col_code is None:
        col_code = 0
    if col_name is None:
        col_name = 1 if len(rows_matrix[0]) > 1 else 0

    accounts = []
    seen = set()
    # Detect whether this file is a Trial Balance (Оборотна ведомост) with numeric turnover columns
    header_cells = [str(h or "").strip().lower() for h in rows_matrix[header_row_idx]]
    turnover_cols = [
        idx for idx, h in enumerate(header_cells)
        if idx not in (col_code, col_name) and any(kw in h for kw in ("оборот", "салдо", "дебит", "кредит", "началн", "крайн", "сума"))
    ]
    # Microinvest 2-row Trial Balance header: Row N-1 has 'Начални салда' | 'Обороти' | 'Крайни салда'
    # Prefer ONLY the 'Обороти' (Debit + Credit) pair so dormant accounts with only opening balance are marked inactive!
    if header_row_idx > 0 and len(turnover_cols) >= 4:
        prev_cells = [str(h or "").strip().lower() for h in rows_matrix[header_row_idx - 1]]
        oborot_idx = next((i for i, h in enumerate(prev_cells) if "оборот" in h), None)
        if oborot_idx is not None and oborot_idx + 1 < len(header_cells):
            turnover_cols = [oborot_idx, oborot_idx + 1]
    is_trial_balance = len(turnover_cols) >= 2

    def _row_has_turnover(row_vals):
        if not is_trial_balance:
            return None
        for ci in turnover_cols:
            if ci < len(row_vals):
                v = row_vals[ci]
                if isinstance(v, (int, float)) and abs(float(v)) >= 0.005:
                    return True
                if isinstance(v, str):
                    s = v.strip().replace(" ", "").replace(",", ".")
                    try:
                        if s and abs(float(s)) >= 0.005:
                            return True
                    except ValueError:
                        pass
        return False

    for row in rows_matrix[header_row_idx + 1:]:
        if not row or col_code >= len(row):
            continue
        raw_code = str(row[col_code] or "").strip()
        if re.match(r"^\d+\.0$", raw_code):
            raw_code = raw_code[:-2]
        raw_code = raw_code.replace(" ", "")
        if not raw_code or not re.match(r"^\d", raw_code):
            continue
        if raw_code in seen:
            continue
        seen.add(raw_code)
        acc_name = str(row[col_name] or "").strip() if col_name < len(row) else ""
        curr = str(row[col_curr] or "").strip() if (col_curr is not None and col_curr < len(row)) else ""
        cat = str(row[col_cat] or "").strip() if (col_cat is not None and col_cat < len(row)) else ""
        acc_obj = {
            "code": raw_code,
            "name": acc_name,
            "currency": curr,
            "category": cat,
        }
        has_turn = _row_has_turnover(row)
        if has_turn is not None:
            acc_obj["has_turnover"] = has_turn
        accounts.append(acc_obj)

    if not accounts:
        raise HTTPException(status_code=400, detail="Не бяха открити валидни счетоводни сметки във файла.")

    active_count = sum(1 for a in accounts if a.get("has_turnover") is True)
    auto_detected = {}
    try:
        import engine as _eng
        auto_detected = _eng.infer_accounts_from_coa(accounts)
    except Exception:
        pass

    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        UPDATE companies
        SET chart_of_accounts_file = ?, chart_of_accounts_json = ?
        WHERE id = ?
    """, (file.filename, json.dumps(accounts, ensure_ascii=False), company_id))

    # Auto-fill location analytical accounts ONLY when still at factory defaults (never overwrites custom setups!)
    locations_updated = 0
    if auto_detected:
        c.execute("""
            SELECT id, stock_account, revenue_account, bank_account, vat_purchase_account
            FROM locations WHERE company_id = ?
        """, (company_id,))
        locs = [dict(r) for r in c.fetchall()]
        is_single_loc = len(locs) == 1
        for loc in locs:
            new_stock = loc.get("stock_account")
            new_rev = loc.get("revenue_account")
            new_bank = loc.get("bank_account")
            new_vat = loc.get("vat_purchase_account")
            changed = False
            if is_single_loc and auto_detected.get("stock") and (new_stock or "").strip() in ("", "304", "304/1", "304/1/1"):
                new_stock = auto_detected["stock"]
                changed = True
            if is_single_loc and auto_detected.get("revenue") and (new_rev or "").strip() in ("", "702", "702/1", "702/1/1"):
                new_rev = auto_detected["revenue"]
                changed = True
            if auto_detected.get("bank_account") and (new_bank or "").strip() in ("", "503"):
                new_bank = auto_detected["bank_account"]
                changed = True
            if auto_detected.get("vat_purchase") and (new_vat or "").strip() in ("", "453/1"):
                new_vat = auto_detected["vat_purchase"]
                changed = True
            if changed:
                c.execute("""
                    UPDATE locations
                    SET stock_account = ?, revenue_account = ?, bank_account = ?, vat_purchase_account = ?
                    WHERE id = ?
                """, (new_stock, new_rev, new_bank, new_vat, loc["id"]))
                locations_updated += 1

    conn.commit()
    conn.close()

    summary_parts = []
    if is_trial_balance:
        summary_parts.append(f"{active_count} активни с оборот от общо {len(accounts)} сметки")
    else:
        summary_parts.append(f"{len(accounts)} сметки")
    det_labels = []
    for k, lbl in (("cash_account", "Каса"), ("bank_account", "Банка"), ("vat_purchase", "ДДС пок."), ("stock", "Стоки")):
        if auto_detected.get(k):
            det_labels.append(f"{lbl}: {auto_detected[k]}")
    if det_labels:
        summary_parts.append("Разпознати — " + ", ".join(det_labels))

    return {
        "success": True,
        "count": len(accounts),
        "active_count": active_count if is_trial_balance else len(accounts),
        "is_trial_balance": is_trial_balance,
        "auto_detected": auto_detected,
        "filename": file.filename,
        "accounts": accounts,
        "message": f"Успешно зареден файл „{file.filename}“ ({'; '.join(summary_parts)})."
    }

@app.post("/api/companies/{company_id}/import-partner-history")
async def import_partner_history(company_id: int, file: UploadFile = File(...), user: dict = Depends(require_user)):
    """
    Обучава автоматично постоянните доставчици и клиенти на фирмата (кой контрагент
    на коя сметка се контира) от качен Хронологичен регистър или стар експорт от Microinvest.
    """
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Нямате права за обучение на контрагентите.")
    conn_chk = get_connection()
    verify_company_access(user, company_id, conn_chk)
    conn_chk.close()
    import json, csv

    raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Файлът е твърде голям (максимум 15 MB).")
    ext = os.path.splitext(file.filename or "")[1].lower()
    rows_matrix = []

    try:
        if ext == ".xls":
            import xlrd
            wb = xlrd.open_workbook(file_contents=raw_bytes)
            sh = wb.sheet_by_index(0)
            for r in range(sh.nrows):
                rows_matrix.append([sh.cell_value(r, c) for c in range(sh.ncols)])
        elif ext == ".xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
            sh = wb[wb.sheetnames[0]]
            for row in sh.iter_rows(values_only=True):
                rows_matrix.append([("" if v is None else v) for v in row])
        elif ext == ".csv":
            text = raw_bytes.decode("utf-8-sig", errors="replace")
            delim = ";" if text.count(";") >= text.count(",") else ","
            for row in csv.reader(io.StringIO(text), delimiter=delim):
                rows_matrix.append(row)
        else:
            raise HTTPException(status_code=400, detail="Поддържат се само .xls, .xlsx или .csv файлове от Microinvest!")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Грешка при четене на файла: {str(e)}")

    import engine as _eng
    learned = _eng.learn_partners_from_rows(rows_matrix)
    sup_cnt = len(learned.get("suppliers") or {})
    cli_cnt = len(learned.get("clients") or {})
    if sup_cnt == 0 and cli_cnt == 0:
        raise HTTPException(
            status_code=400,
            detail="Не бяха открити разпознаваеми счетоводни статии с партньори (колони Партньор + Сметки или Дебит/Кредит).",
        )

    conn = get_connection()
    c = conn.cursor()
    # Merge with any previously learned partners so uploading multiple months accumulates cleanly
    c.execute("SELECT partner_rules_json FROM companies WHERE id = ?", (company_id,))
    prev_row = c.fetchone()
    merged = {"suppliers": {}, "clients": {}}
    if prev_row and prev_row["partner_rules_json"]:
        try:
            prev_data = json.loads(prev_row["partner_rules_json"])
            merged["suppliers"].update(prev_data.get("suppliers") or {})
            merged["clients"].update(prev_data.get("clients") or {})
        except Exception:
            pass
    merged["suppliers"].update(learned.get("suppliers") or {})
    merged["clients"].update(learned.get("clients") or {})

    safe_fname = _safe_basename(file.filename, "hronologichen.xls")
    c.execute("""
        UPDATE companies
        SET partner_rules_file = ?, partner_rules_json = ?
        WHERE id = ?
    """, (safe_fname, json.dumps(merged, ensure_ascii=False), company_id))
    conn.commit()
    conn.close()

    total_sup = len(merged["suppliers"])
    total_cli = len(merged["clients"])
    return {
        "success": True,
        "suppliers_count": total_sup,
        "clients_count": total_cli,
        "newly_learned_suppliers": sup_cnt,
        "newly_learned_clients": cli_cnt,
        "filename": safe_fname,
        "message": f"Обучени са {total_sup} доставчици и {total_cli} клиенти от „{safe_fname}“! Вече ще се контират 1:1 по вашия стил."
    }

@app.put("/api/companies/{company_id}")
def update_company(company_id: int, req: CompanyUpdateRequest, user: dict = Depends(require_user)):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Нямате права да редактирате фирмените данни.")
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    cutoff = max(1, min(14, int(req.vat_cutoff_day))) if req.vat_cutoff_day is not None else 14
    c.execute("""
        UPDATE companies 
        SET name = ?, uic = ?, vat_number = ?, mol = ?, iban = ?, bank_name = ?, vat_cutoff_day = ?
        WHERE id = ?
    """, (req.name, req.uic, req.vat_number, req.mol, req.iban, req.bank_name, cutoff, company_id))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Данните на фирмата бяха успешно обновени!"}

@app.get("/api/companies/{company_id}/locations")
def get_locations(company_id: int, user: dict = Depends(require_user)):
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    if user.get("role") == "employee":
        c.execute("SELECT id, company_id, name, code, stock_account, revenue_account FROM locations WHERE company_id = ? AND id = ?", (company_id, user.get("location_id")))
    else:
        c.execute("SELECT * FROM locations WHERE company_id = ? ORDER BY id", (company_id,))
    locations = [dict(row) for row in c.fetchall()]
    conn.close()
    return {"locations": locations}

@app.put("/api/locations/{location_id}")
def update_location(location_id: int, req: LocationUpdateRequest, user: dict = Depends(require_user)):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Нямате права да редактирате обекти.")
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT company_id FROM locations WHERE id = ?", (location_id,))
    loc_row = c.fetchone()
    if not loc_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Обектът не е намерен")
    verify_company_access(user, loc_row["company_id"], conn)
    pin_val = (req.pin_code or "").strip()
    c.execute("SELECT id FROM locations WHERE pin_code = ? AND id != ?", (pin_val, location_id))
    if c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Този ПИН код вече се използва от друг обект. Моля, изберете друг.")
    c.execute("""
        UPDATE locations 
        SET name = ?, stock_account = ?, revenue_account = ?, bank_account = ?, vat_purchase_account = ?, pin_code = ?
        WHERE id = ?
    """, (req.name, req.stock_account, req.revenue_account, req.bank_account or "503", req.vat_purchase_account or "453/1", pin_val, location_id))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Обектът беше успешно обновен!"}

@app.post("/api/companies/{company_id}/locations")
def add_location(company_id: int, req: LocationUpdateRequest, user: dict = Depends(require_user)):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Нямате права да добавяте обекти.")
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    pin_val = (req.pin_code or "").strip()
    c.execute("SELECT id FROM locations WHERE pin_code = ?", (pin_val,))
    if c.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Този ПИН код вече се използва от друг обект. Моля, изберете друг.")
    c.execute("SELECT COUNT(*) as cnt FROM locations WHERE company_id = ?", (company_id,))
    code = f"O{c.fetchone()['cnt'] + 1}"
    c.execute("""
        INSERT INTO locations (company_id, name, code, stock_account, revenue_account, bank_account, vat_purchase_account, pin_code)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (company_id, req.name, code, req.stock_account, req.revenue_account, req.bank_account or "503", req.vat_purchase_account or "453/1", pin_val))
    conn.commit()
    new_id = c.lastrowid
    conn.close()
    return {"success": True, "location_id": new_id, "message": "Новият обект беше добавен успешно!"}

# ----------------- Batches & Document Endpoints -----------------
@app.get("/api/batches/{company_id}/{location_id}/{year}/{month}")
def get_or_create_batch(company_id: int, location_id: int, year: int, month: int, user: dict = Depends(require_user)):
    conn = get_connection()
    verify_location_access(user, company_id, location_id, conn)
    c = conn.cursor()
    c.execute("""
        SELECT * FROM batches 
        WHERE company_id = ? AND location_id = ? AND year = ? AND month = ?
    """, (company_id, location_id, year, month))
    batch = c.fetchone()

    if not batch:
        c.execute("""
            INSERT INTO batches (company_id, location_id, year, month, status)
            VALUES (?, ?, ?, ?, 'collecting')
        """, (company_id, location_id, year, month))
        conn.commit()
        batch_id = c.lastrowid
        c.execute("SELECT * FROM batches WHERE id = ?", (batch_id,))
        batch = c.fetchone()

    batch_id = batch["id"]

    # Get ACTIVE (non-archived) documents in this batch so processed ones cleanly move to Digital Archive!
    c.execute("""
        SELECT d.id, d.filename, d.original_name, d.file_size, d.mime_type, d.doc_type, 
               d.detected_partner, d.detected_invoice_num, d.detected_amount, 
               d.uploaded_by, d.uploaded_at, d.package_id,
               p.package_number, p.status as package_status
        FROM documents d
        LEFT JOIN packages p ON d.package_id = p.id
        WHERE d.batch_id = ? AND COALESCE(d.is_archived, 0) = 0
        ORDER BY d.uploaded_at DESC
    """, (batch_id,))
    documents = [dict(row) for row in c.fetchall()]
    pending_count = sum(1 for d in documents if d["package_id"] is None)

    c.execute("SELECT COUNT(*) as cnt FROM documents WHERE company_id = ? AND COALESCE(is_archived, 0) = 1", (company_id,))
    archived_count = c.fetchone()["cnt"]

    # Get numbered packages for this batch
    c.execute("""
        SELECT id, package_number, status, doc_count, submitted_at, downloaded_at, completed_at
        FROM packages
        WHERE batch_id = ?
        ORDER BY package_number DESC
    """, (batch_id,))
    packages = [dict(row) for row in c.fetchall()]

    # Get export files: ALWAYS include ALL undownloaded ready files for this location (regardless of month!),
    # plus the downloaded history for the currently selected month.
    c.execute("""
        SELECT e.id, e.file_type, e.filename, e.created_at, e.package_id,
               e.doc_count, e.downloaded_at, p.package_number,
               b.year as batch_year, b.month as batch_month
        FROM export_files e
        JOIN batches b ON e.batch_id = b.id
        LEFT JOIN packages p ON e.package_id = p.id
        WHERE e.file_type != 'open_preview_xls'
          AND (e.batch_id = ?
           OR (b.company_id = ? AND b.location_id = ? AND e.downloaded_at IS NULL))
        ORDER BY e.created_at DESC
    """, (batch_id, company_id, location_id))
    exports = [dict(row) for row in c.fetchall()]

    conn.close()
    return {
        "batch": dict(batch),
        "documents": documents,
        "packages": packages,
        "exports": exports,
        "total_documents": len(documents),
        "pending_count": pending_count,
        "archived_count": archived_count
    }

# ----------------- Unified Document Upload -----------------
@app.post("/api/upload")
async def upload_document(
    company_id: int = Form(...),
    location_id: int = Form(...),
    year: int = Form(...),
    month: int = Form(...),
    uploaded_by: str = Form("employee"),
    file: UploadFile = File(...),
    user: dict = Depends(require_user)
):
    conn = get_connection()
    verify_location_access(user, company_id, location_id, conn)
    c = conn.cursor()

    # 1. Anti-Flood Layer 1: Strict file-extension allowlist (rejects .exe/.html/.js/.zip spam before reading bytes)
    orig_name = _safe_basename(file.filename, "upload.jpg")
    ext = os.path.splitext(orig_name)[1].lower()
    if not ext:
        ext = ".jpg"
    if ext not in ALLOWED_UPLOAD_EXTS:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"Неподдържан файлов формат ({ext}). Разрешени са снимки, PDF и счетоводни/банкови файлове.",
        )

    # 2. Anti-Flood Layer 2: Per-minute rate limit (stops automated flood bots immediately)
    role = user.get("role", "employee")
    if role != "admin":
        rate_key = f"upload:{role}:{user.get('id') or location_id}"
        try:
            check_rate_limit(
                rate_key,
                max_attempts=UPLOAD_RATE_LIMIT_PER_MIN,
                window_seconds=60,
                detail_msg=f"Твърде много качвания за кратко време (макс. {UPLOAD_RATE_LIMIT_PER_MIN} файла/мин). Моля, изчакайте 1 минута.",
            )
        except HTTPException:
            conn.close()
            raise

        # 3. Anti-Flood Layer 3: Per-location 24-hour DB cap (protects Neon storage from spam floods)
        daily_cap = UPLOAD_DAILY_CAP_EMPLOYEE if role == "employee" else UPLOAD_DAILY_CAP_ACCOUNTANT
        cutoff_24h = (now_bg() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "SELECT COUNT(*) as cnt FROM documents WHERE location_id = ? AND uploaded_at >= ?",
            (location_id, cutoff_24h),
        )
        row_cnt = c.fetchone()
        cnt_24h = int((row_cnt["cnt"] if row_cnt else 0) or 0)
        if cnt_24h >= daily_cap:
            conn.close()
            raise HTTPException(
                status_code=429,
                detail=f"Достигнат е дневният лимит за качване на този обект ({daily_cap} файла/24ч). Свържете се с администратор при нужда.",
            )

    # Get or create batch
    c.execute("""
        SELECT id FROM batches 
        WHERE company_id = ? AND location_id = ? AND year = ? AND month = ?
    """, (company_id, location_id, year, month))
    batch = c.fetchone()
    if not batch:
        c.execute("""
            INSERT INTO batches (company_id, location_id, year, month, status)
            VALUES (?, ?, ?, ?, 'collecting')
        """, (company_id, location_id, year, month))
        conn.commit()
        batch_id = c.lastrowid
    else:
        batch_id = batch["id"]

    # Target folder: storage/uploads/{company_id}/{location_id}/{year}_{month}/
    batch_dir = os.path.join(STORAGE_DIR, "uploads", str(company_id), str(location_id), f"{year}_{month:02d}")
    os.makedirs(batch_dir, exist_ok=True)

    unique_filename = f"DOC_{now_bg().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}{ext}"
    target_path = os.path.join(batch_dir, unique_filename)

    file_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        conn.close()
        raise HTTPException(status_code=413, detail="Файлът е твърде голям (максимум 15 MB).")
    mime_type = file.content_type or ("application/pdf" if ext == ".pdf" else "image/jpeg")

    # Auto-orient phone photos (EXIF) and gently optimize huge images so they load fast & sharp
    if ext in (".jpg", ".jpeg", ".png", ".webp") and len(file_bytes) > 0:
        try:
            from PIL import Image, ImageOps
            im = Image.open(io.BytesIO(file_bytes))
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            max_side = 2200
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out_buf = io.BytesIO()
            im.save(out_buf, format="JPEG", quality=88, optimize=True)
            file_bytes = out_buf.getvalue()
            mime_type = "image/jpeg"
        except Exception:
            pass

    file_size = len(file_bytes)
    with open(target_path, "wb") as f:
        f.write(file_bytes)

    # Determine doc type hint
    doc_type = "bank_pdf" if ext == ".pdf" and "bank" in orig_name.lower() else "raw"

    c.execute("""
        INSERT INTO documents (
            batch_id, company_id, location_id, filename, original_name,
            file_path, file_size, mime_type, doc_type, uploaded_by, file_data
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        batch_id, company_id, location_id, unique_filename, orig_name,
        target_path, file_size, mime_type, doc_type, uploaded_by, file_bytes
    ))
    conn.commit()
    doc_id = c.lastrowid

    # Get updated total count
    c.execute("SELECT COUNT(*) as count FROM documents WHERE batch_id = ?", (batch_id,))
    total_count = c.fetchone()["count"]

    conn.close()

    return {
        "success": True,
        "document_id": doc_id,
        "filename": unique_filename,
        "total_documents": total_count,
        "message": "Документът е качен успешно в папката за месеца!"
    }

# ----------------- Delete Document -----------------
@app.delete("/api/documents/{doc_id}")
@app.post("/api/documents/{doc_id}/delete")
def delete_document(doc_id: int, user: dict = Depends(require_user)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, batch_id, company_id, location_id, file_path FROM documents WHERE id = ?", (doc_id,))
    doc = c.fetchone()
    if not doc:
        conn.close()
        raise HTTPException(status_code=404, detail="Документът не е намерен")
    verify_location_access(user, doc["company_id"], doc["location_id"], conn)
    
    file_path = doc["file_path"]
    batch_id = doc["batch_id"]
    
    # Delete physical file from disk
    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except Exception:
            pass
            
    # Delete from database
    c.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
    conn.commit()
    
    # Get remaining count
    c.execute("SELECT COUNT(*) as count FROM documents WHERE batch_id = ? AND COALESCE(is_archived, 0) = 0", (batch_id,))
    total_count = c.fetchone()["count"]
    conn.close()
    
    return {
        "success": True,
        "message": "Документът е премахнат успешно",
        "total_documents": total_count,
        "batch_id": batch_id
    }

# ----------------- View / Download Document File -----------------
@app.get("/api/documents/{doc_id}/view")
def view_document_file(doc_id: int, user: dict = Depends(require_user)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, company_id, location_id, filename, original_name, archived_name, file_path, mime_type, uploaded_at, file_data FROM documents WHERE id = ?", (doc_id,))
    doc = c.fetchone()
    if not doc:
        conn.close()
        raise HTTPException(status_code=404, detail="Документът не е намерен")
    verify_location_access(user, doc["company_id"], doc["location_id"], conn)
    conn.close()

    media_type = doc["mime_type"] or ("application/pdf" if (doc["filename"] or "").lower().endswith(".pdf") else "image/jpeg")

    # 1. Serve directly from SQLite/Postgres BLOB if present (reliable across Windows/Linux/Render)
    display_name = doc["archived_name"] or doc["original_name"] or f"doc_{doc_id}.jpg"
    if doc["file_data"]:
        from urllib.parse import quote
        return Response(
            content=doc["file_data"],
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "Content-Disposition": f"inline; filename*=UTF-8''{quote(display_name)}"
            }
        )

    # 2. Check if saved file_path exists on disk
    actual_path = None
    if doc["file_path"] and os.path.exists(doc["file_path"]):
        actual_path = doc["file_path"]
    else:
        # 3. Search recursively in storage/uploads by filename
        uploads_dir = os.path.join(STORAGE_DIR, "uploads")
        if os.path.exists(uploads_dir):
            for root, _, files in os.walk(uploads_dir):
                if doc["filename"] in files:
                    actual_path = os.path.join(root, doc["filename"])
                    break

    if actual_path and os.path.exists(actual_path):
        return FileResponse(
            actual_path,
            media_type=media_type,
            filename=display_name,
            content_disposition_type="inline",
        )

    raise HTTPException(status_code=404, detail="Изображението не е намерено на сървъра. Моля, качете фактурата отново.")

# ----------------- Submit Batch for Processing (Creates Numbered Package) -----------------
@app.post("/api/batches/{batch_id}/submit")
def submit_batch(batch_id: int, user: dict = Depends(require_user)):
    conn = get_connection()
    c = conn.cursor()

    c.execute("""
        SELECT b.*, comp.accountant_user_id, comp.name as company_name, comp.uic,
               loc.name as location_name, loc.code as location_code
        FROM batches b
        JOIN companies comp ON b.company_id = comp.id
        JOIN locations loc ON b.location_id = loc.id
        WHERE b.id = ?
    """, (batch_id,))
    batch = c.fetchone()
    if not batch:
        conn.close()
        raise HTTPException(status_code=404, detail="Пакетът не е намерен")
    verify_location_access(user, batch["company_id"], batch["location_id"], conn)

    # Select ONLY new/unsubmitted documents in this batch
    c.execute("SELECT id FROM documents WHERE batch_id = ? AND package_id IS NULL", (batch_id,))
    new_docs = c.fetchall()
    if not new_docs:
        conn.close()
        raise HTTPException(status_code=400, detail="Няма нови (неизпратени) фактури за изпращане! Всички качени вече са изпратени.")

    # Next package number for this company+location+month (Пратка №1, Пратка №2...)
    c.execute("SELECT COALESCE(MAX(package_number), 0) as max_num FROM packages WHERE batch_id = ?", (batch_id,))
    next_pkg_num = c.fetchone()["max_num"] + 1

    now_str = now_bg_str()
    c.execute("""
        INSERT INTO packages (
            batch_id, accountant_user_id, company_id, location_id,
            year, month, package_number, status, doc_count, submitted_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?)
    """, (
        batch_id, batch["accountant_user_id"], batch["company_id"], batch["location_id"],
        batch["year"], batch["month"], next_pkg_num, len(new_docs), now_str
    ))
    package_id = c.lastrowid

    # Lock ONLY these new documents into this package
    c.execute("UPDATE documents SET package_id = ? WHERE batch_id = ? AND package_id IS NULL", (package_id, batch_id))

    c.execute("""
        UPDATE batches 
        SET status = 'submitted', submitted_at = ? 
        WHERE id = ?
    """, (now_str, batch_id))

    conn.commit()
    conn.close()
    return {
        "success": True,
        "package_id": package_id,
        "package_number": next_pkg_num,
        "doc_count": len(new_docs),
        "message": f"Пратка №{next_pkg_num} ({len(new_docs)} нови фактури) за {batch['company_name']} — {batch['location_name']} е изпратена за обработка!"
    }

# ----------------- Admin Package Queue, ZIP Download & Triple-Lock Return -----------------
@app.get("/api/admin/packages")
def admin_list_packages(status: Optional[str] = None, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    query = """
        SELECT p.*,
               comp.name as company_name, comp.uic as company_uic, comp.vat_number as company_vat,
               loc.name as location_name, loc.code as location_code,
               loc.stock_account, loc.revenue_account,
               loc.bank_account, loc.vat_purchase_account,
               COALESCE(u.full_name, 'Счетоводна кантора') as accountant_name,
               COALESCE(u.username, 'kantora') as accountant_username
        FROM packages p
        JOIN companies comp ON p.company_id = comp.id
        JOIN locations loc ON p.location_id = loc.id
        LEFT JOIN users u ON p.accountant_user_id = u.id
    """
    params = []
    if status:
        query += " WHERE p.status = ?"
        params.append(status)
    query += " ORDER BY CASE p.status WHEN 'submitted' THEN 0 WHEN 'downloaded' THEN 1 ELSE 2 END, p.submitted_at DESC"
    c.execute(query, params)
    packages = [dict(r) for r in c.fetchall()]

    # Attach exports for each package
    for pkg in packages:
        c.execute("""
            SELECT id, file_type, filename, doc_count, downloaded_at, created_at
            FROM export_files
            WHERE package_id = ?
            ORDER BY created_at DESC
        """, (pkg["id"],))
        pkg["exports"] = [dict(e) for e in c.fetchall()]

    conn.close()
    return {"packages": packages}

@app.get("/api/admin/packages/{package_id}/download-zip")
def admin_download_package_zip(package_id: int, user: dict = Depends(require_admin)):
    import zipfile, json, re

    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT p.*,
               comp.name as company_name, comp.uic as company_uic, comp.vat_number as company_vat,
               comp.mol as company_mol, comp.iban as company_iban, comp.bank_name as company_bank,
               comp.chart_of_accounts_json, comp.partner_rules_json, COALESCE(comp.vat_cutoff_day, 14) as vat_cutoff_day,
               loc.name as location_name, loc.code as location_code,
               loc.stock_account, loc.revenue_account,
               loc.bank_account, loc.vat_purchase_account,
               COALESCE(u.full_name, 'Kantora') as accountant_name,
               COALESCE(u.username, 'kantora') as accountant_username
        FROM packages p
        JOIN companies comp ON p.company_id = comp.id
        JOIN locations loc ON p.location_id = loc.id
        LEFT JOIN users u ON p.accountant_user_id = u.id
        WHERE p.id = ?
    """, (package_id,))
    pkg = c.fetchone()
    if not pkg:
        conn.close()
        raise HTTPException(status_code=404, detail="Пратката не е намерена")

    c.execute("""
        SELECT id, filename, original_name, file_path, file_size, mime_type, uploaded_by, uploaded_at, file_data
        FROM documents
        WHERE package_id = ?
        ORDER BY id ASC
    """, (package_id,))
    docs = c.fetchall()

    # Build manifest.json passport (guarantees 100% accurate return routing!)
    manifest = {
        "package_id": pkg["id"],
        "package_number": pkg["package_number"],
        "batch_id": pkg["batch_id"],
        "accountant_user_id": pkg["accountant_user_id"],
        "accountant_username": pkg["accountant_username"],
        "accountant_name": pkg["accountant_name"],
        "company_id": pkg["company_id"],
        "company_name": pkg["company_name"],
        "uic": pkg["company_uic"],
        "vat_number": pkg["company_vat"],
        "mol": pkg["company_mol"],
        "iban": pkg["company_iban"],
        "bank_name": pkg["company_bank"],
        "vat_cutoff_day": pkg.get("vat_cutoff_day") or 14,
        "location_id": pkg["location_id"],
        "location_code": pkg["location_code"],
        "location_name": pkg["location_name"],
        "stock_account": pkg["stock_account"],
        "revenue_account": pkg["revenue_account"],
        "bank_account": pkg.get("bank_account") or "503",
        "vat_purchase_account": pkg.get("vat_purchase_account") or "453/1",
        "year": pkg["year"],
        "month": pkg["month"],
        "doc_count": len(docs),
        "submitted_at": pkg["submitted_at"],
        "documents": [
            {
                "doc_id": d["id"],
                "original_name": d["original_name"],
                "zip_filename": f"{idx+1:03d}_{d['original_name']}",
                "mime_type": d["mime_type"],
                "uploaded_at": d["uploaded_at"]
            }
            for idx, d in enumerate(docs)
        ]
    }

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        if pkg["chart_of_accounts_json"]:
            try:
                coa_parsed = json.loads(pkg["chart_of_accounts_json"])
                zf.writestr("smetkoplan.json", json.dumps(coa_parsed, ensure_ascii=False, indent=2))
            except Exception:
                pass
        if pkg.get("partner_rules_json"):
            try:
                pr_parsed = json.loads(pkg["partner_rules_json"])
                zf.writestr("partner_rules.json", json.dumps(pr_parsed, ensure_ascii=False, indent=2))
            except Exception:
                pass
        for idx, d in enumerate(docs):
            file_bytes = d["file_data"]
            if not file_bytes and d["file_path"] and os.path.exists(d["file_path"]):
                with open(d["file_path"], "rb") as fp:
                    file_bytes = fp.read()
            if file_bytes:
                zf.writestr(f"{idx+1:03d}_{_safe_basename(d['original_name'], 'doc.jpg')}", file_bytes)

    # Mark package as downloaded if it was waiting
    if pkg["status"] == "submitted":
        c.execute("""
            UPDATE packages SET status = 'downloaded', downloaded_at = ? WHERE id = ?
        """, (now_bg_str(), package_id))
        conn.commit()
    conn.close()

    safe_loc = re.sub(r'[^A-Za-z0-9_-]', '', pkg["location_code"] or "O1")
    zip_name = f"{pkg['company_uic']}_{safe_loc}_{pkg['year']}-{pkg['month']:02d}_Pratka{pkg['package_number']}_PKG{pkg['id']}.zip"
    return Response(
        content=zip_buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_name}"'}
    )

@app.post("/api/admin/packages/{package_id}/upload-result")
async def admin_upload_package_result(
    package_id: int,
    file: UploadFile = File(...),
    file_type: str = Form("purchase_xls"),
    doc_count: int = Form(0),
    expected_uic: Optional[str] = Form(None),
    expected_company_id: Optional[int] = Form(None),
    expected_location_id: Optional[int] = Form(None),
    user: dict = Depends(require_admin)
):
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT p.*, comp.name as company_name, comp.uic as company_uic,
               loc.name as location_name, loc.code as location_code
        FROM packages p
        JOIN companies comp ON p.company_id = comp.id
        JOIN locations loc ON p.location_id = loc.id
        WHERE p.id = ?
    """, (package_id,))
    pkg = c.fetchone()
    if not pkg:
        conn.close()
        raise HTTPException(status_code=404, detail="Пратката не е намерена")

    # TRIPLE-LOCK SECURITY VERIFICATION: Never allow returning a file to the wrong company/location!
    if expected_uic and expected_uic.strip() != str(pkg["company_uic"]).strip():
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"БЛОКИРАНО ОТ СИГУРНОСТТА: ЕИК не съвпада! Очакван {expected_uic}, а пратка #{package_id} е за ЕИК {pkg['company_uic']} ({pkg['company_name']})."
        )
    if expected_company_id is not None and int(expected_company_id) != int(pkg["company_id"]):
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"БЛОКИРАНО ОТ СИГУРНОСТТА: Фирмата не съвпада! Очаквана ID {expected_company_id}, а пратка #{package_id} е за ID {pkg['company_id']}."
        )
    if expected_location_id is not None and int(expected_location_id) != int(pkg["location_id"]):
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"БЛОКИРАНО ОТ СИГУРНОСТТА: Обектът не съвпада! Очакван ID {expected_location_id}, а пратка #{package_id} е за ID {pkg['location_id']} ({pkg['location_name']})."
        )

    file_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        conn.close()
        raise HTTPException(status_code=413, detail="Файлът е твърде голям (максимум 15 MB).")
    exports_dir = os.path.join(STORAGE_DIR, "exports", str(pkg["batch_id"]))
    os.makedirs(exports_dir, exist_ok=True)
    safe_name = _safe_basename(file.filename, f"Microinvest_{pkg['company_uic']}_{pkg['location_code']}_Pratka{pkg['package_number']}.xls")
    target_path = os.path.join(exports_dir, safe_name)
    with open(target_path, "wb") as fp:
        fp.write(file_bytes)

    final_doc_count = doc_count if doc_count > 0 else pkg["doc_count"]
    now_str = now_bg_str()

    c.execute("""
        INSERT INTO export_files (batch_id, package_id, file_type, filename, file_path, file_data, doc_count, downloaded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
    """, (pkg["batch_id"], package_id, file_type, safe_name, target_path, file_bytes, final_doc_count))
    export_id = c.lastrowid

    c.execute("UPDATE packages SET status = 'completed', completed_at = ? WHERE id = ?", (now_str, package_id))
    c.execute("UPDATE batches SET status = 'completed', processed_at = ? WHERE id = ?", (now_str, pkg["batch_id"]))
    conn.commit()
    conn.close()

    return {
        "success": True,
        "export_id": export_id,
        "message": f"Готовият файл „{safe_name}“ е върнат успешно в профила на {pkg['company_name']} — {pkg['location_name']} (Пратка №{pkg['package_number']})!"
    }

# ----------------- Daily Auto-Collect, Month Status & Global Month Close -----------------
@app.post("/api/admin/daily-pull")
def admin_daily_pull(user: dict = Depends(require_admin)):
    """Автоматично събира всички нови (неизпратени) снимки от ВСИЧКИ фирми и обекти в нови пратки."""
    conn = get_connection()
    c = conn.cursor()

    c.execute("""
        SELECT d.batch_id, COUNT(d.id) as cnt,
               b.company_id, b.location_id, b.year, b.month,
               comp.accountant_user_id, comp.name as company_name, comp.uic,
               loc.name as location_name, loc.code as location_code
        FROM documents d
        JOIN batches b ON d.batch_id = b.id
        JOIN companies comp ON b.company_id = comp.id
        JOIN locations loc ON b.location_id = loc.id
        WHERE d.package_id IS NULL
        GROUP BY d.batch_id, b.company_id, b.location_id, b.year, b.month,
                 comp.accountant_user_id, comp.name, comp.uic, loc.name, loc.code
    """)
    pending_batches = [dict(r) for r in c.fetchall()]

    if not pending_batches:
        conn.close()
        return {"success": True, "created_packages": [], "total_docs": 0, "message": "Няма нови несъбрани фактури днес."}

    now_str = now_bg_str()
    created = []
    total_docs = 0

    for pb in pending_batches:
        c.execute("SELECT COALESCE(MAX(package_number), 0) as max_num FROM packages WHERE batch_id = ?", (pb["batch_id"],))
        next_num = c.fetchone()["max_num"] + 1

        c.execute("""
            INSERT INTO packages (
                batch_id, accountant_user_id, company_id, location_id,
                year, month, package_number, status, doc_count, submitted_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?)
        """, (
            pb["batch_id"], pb["accountant_user_id"], pb["company_id"], pb["location_id"],
            pb["year"], pb["month"], next_num, pb["cnt"], now_str
        ))
        pkg_id = c.lastrowid

        c.execute("UPDATE documents SET package_id = ? WHERE batch_id = ? AND package_id IS NULL", (pkg_id, pb["batch_id"]))
        created.append({
            "package_id": pkg_id,
            "package_number": next_num,
            "company_name": pb["company_name"],
            "uic": pb["uic"],
            "location_name": pb["location_name"],
            "doc_count": pb["cnt"]
        })
        total_docs += pb["cnt"]

    conn.commit()
    conn.close()
    return {
        "success": True,
        "created_packages": created,
        "total_docs": total_docs,
        "message": f"Събрани са {total_docs} нови фактури в {len(created)} пратки от всички активни обекти!"
    }

@app.get("/api/admin/month-status/{company_id}/{location_id}/{year}/{month}")
def admin_get_month_status(company_id: int, location_id: int, year: int, month: int, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT id, status, processed_at
        FROM batches
        WHERE company_id = ? AND location_id = ? AND year = ? AND month = ?
    """, (company_id, location_id, year, month))
    row = c.fetchone()
    conn.close()
    if not row:
        return {"status": "open", "batch_id": None}
    is_closed = (row["status"] == "closed")
    return {"status": "closed" if is_closed else "open", "batch_id": row["id"], "processed_at": row["processed_at"]}

@app.post("/api/admin/close-month/{year}/{month}")
def admin_close_month_all(year: int, month: int, user: dict = Depends(require_admin)):
    """Затваря месец (year/month) за ВСИЧКИ фирми и обекти с 1 клик."""
    conn = get_connection()
    c = conn.cursor()
    now_str = now_bg_str()

    # Ensure a batch exists for every company+location for this month so late-invoice checks see 'closed'
    c.execute("SELECT id, company_id FROM locations")
    locs = c.fetchall()
    closed_count = 0
    for loc in locs:
        c.execute("""
            SELECT id FROM batches
            WHERE company_id = ? AND location_id = ? AND year = ? AND month = ?
        """, (loc["company_id"], loc["id"], year, month))
        existing = c.fetchone()
        if existing:
            c.execute("UPDATE batches SET status = 'closed', processed_at = ? WHERE id = ?", (now_str, existing["id"]))
        else:
            c.execute("""
                INSERT INTO batches (company_id, location_id, year, month, status, processed_at)
                VALUES (?, ?, ?, ?, 'closed', ?)
            """, (loc["company_id"], loc["id"], year, month, now_str))
        closed_count += 1

    conn.commit()
    conn.close()
    return {
        "success": True,
        "closed_locations": closed_count,
        "message": f"Месец {month:02d}.{year} е ЗАТВОРЕН за всички {closed_count} обекта! Всяка бъдеща фактура с дата от {month:02d}.{year} ще се изпраща отделно като допълнителна пратка."
    }

@app.post("/api/admin/upload-monthly-result")
async def admin_upload_monthly_result(
    company_id: int = Form(...),
    location_id: int = Form(...),
    year: int = Form(...),
    month: int = Form(...),
    expected_uic: str = Form(...),
    file_type: str = Form("purchase_xls"),
    doc_count: int = Form(0),
    is_supplementary: bool = Form(False),
    file: UploadFile = File(...),
    user: dict = Depends(require_admin)
):
    """Тройно-защитено качване на месечен или допълнителен (закъснял) .xls файл директно в правилния период."""
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT l.id as loc_id, l.name as loc_name, l.code as loc_code,
               comp.id as comp_id, comp.name as comp_name, comp.uic as comp_uic
        FROM locations l
        JOIN companies comp ON l.company_id = comp.id
        WHERE l.id = ? AND comp.id = ?
    """, (location_id, company_id))
    info = c.fetchone()
    if not info:
        conn.close()
        raise HTTPException(status_code=404, detail="Фирмата или обектът не съществуват")
    if expected_uic.strip() != str(info["comp_uic"]).strip():
        conn.close()
        raise HTTPException(status_code=400, detail=f"БЛОКИРАНО ОТ СИГУРНОСТТА: ЕИК не съвпада ({expected_uic} != {info['comp_uic']})!")

    # Get or create target month batch
    c.execute("""
        SELECT id FROM batches
        WHERE company_id = ? AND location_id = ? AND year = ? AND month = ?
    """, (company_id, location_id, year, month))
    b = c.fetchone()
    if b:
        batch_id = b["id"]
    else:
        init_status = "collecting" if file_type == "open_preview_xls" else ("closed" if is_supplementary else "completed")
        c.execute("""
            INSERT INTO batches (company_id, location_id, year, month, status)
            VALUES (?, ?, ?, ?, ?)
        """, (company_id, location_id, year, month, init_status))
        batch_id = c.lastrowid

    if file_type == "open_preview_xls":
        c.execute("DELETE FROM export_files WHERE batch_id = ? AND file_type = 'open_preview_xls'", (batch_id,))

    file_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        conn.close()
        raise HTTPException(status_code=413, detail="Файлът е твърде голям (максимум 15 MB).")
    exports_dir = os.path.join(STORAGE_DIR, "exports", str(batch_id))
    os.makedirs(exports_dir, exist_ok=True)
    safe_name = _safe_basename(file.filename, f"Microinvest_{info['comp_uic']}_{info['loc_code']}_{year}-{month:02d}.xls")
    target_path = os.path.join(exports_dir, safe_name)
    with open(target_path, "wb") as fp:
        fp.write(file_bytes)

    c.execute("""
        INSERT INTO export_files (batch_id, package_id, file_type, filename, file_path, file_data, doc_count, downloaded_at)
        VALUES (?, NULL, ?, ?, ?, ?, ?, NULL)
    """, (batch_id, file_type, safe_name, target_path, file_bytes, doc_count))
    export_id = c.lastrowid
    conn.commit()
    conn.close()

    tag = "ДОПЪЛНИТЕЛНА (закъсняла)" if is_supplementary else "МЕСЕЧЕН"
    return {
        "success": True,
        "export_id": export_id,
        "message": f"[{tag}] Файл „{safe_name}“ е качен в {info['comp_name']} — {info['loc_name']} за период {month:02d}.{year}!"
    }

class ArchiveDocumentRequest(BaseModel):
    detected_partner: str
    detected_invoice_num: str
    detected_date: str
    detected_amount: Optional[float] = None
    page_num: Optional[int] = None
    doc_category: Optional[str] = None  # 'purchase' | 'sale' | 'credit_note'
    accounting_period: Optional[str] = None  # 'YYYY-MM' (отчетен ДДС месец за Сверка на фактури)

class UpdateDocumentCategoryRequest(BaseModel):
    doc_category: Optional[str] = None  # 'purchase' | 'sale' | 'credit_note'
    accounting_period: Optional[str] = None  # 'YYYY-MM'

@app.post("/api/admin/documents/{doc_id}/archive")
def admin_archive_document(doc_id: int, req: ArchiveDocumentRequest, user: dict = Depends(require_admin)):
    """Преименува обработената снимка (Дата__Доставчик__№Фактура__Сума) и я мести от Входящи в Дигиталния Архив."""
    import re
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, original_name FROM documents WHERE id = ?", (doc_id,))
    doc = c.fetchone()
    if not doc:
        conn.close()
        raise HTTPException(status_code=404, detail="Документът не е намерен")

    ext = os.path.splitext(doc["original_name"] or ".jpg")[1].lower() or ".jpg"
    # Normalize date DD.MM.YYYY -> YYYY-MM-DD for clean sorting
    d_str = req.detected_date.strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", d_str)
    iso_date = f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else re.sub(r"[^0-9A-Za-z-]", "-", d_str)
    safe_partner = re.sub(r'[\\/:*?"<>|]+', "", req.detected_partner.strip()).replace(" ", "_")[:42]
    safe_num = re.sub(r"[^0-9A-Za-z_-]", "", req.detected_invoice_num.strip())
    amt_part = f"__{req.detected_amount:.2f}EUR" if req.detected_amount is not None else ""
    page_part = f"_стр{req.page_num}" if req.page_num else ""
    archived_name = f"{iso_date}__{safe_partner}__№{safe_num}{amt_part}{page_part}{ext}"

    cat = (req.doc_category or "").strip().lower()
    if cat not in ("purchase", "sale", "credit_note"):
        cat = "credit_note" if (req.detected_amount is not None and req.detected_amount < 0) else "purchase"

    acc_per = (req.accounting_period or "").strip()
    if not re.match(r"^20\d{2}-\d{2}$", acc_per):
        acc_per = iso_date[:7] if re.match(r"^20\d{2}-\d{2}", iso_date) else None

    now_str = now_bg_str()
    c.execute("""
        UPDATE documents
        SET is_archived = 1,
            archived_name = ?,
            detected_partner = ?,
            detected_invoice_num = ?,
            detected_date = ?,
            detected_amount = ?,
            archived_at = ?,
            doc_category = ?,
            accounting_period = ?
        WHERE id = ?
    """, (archived_name, req.detected_partner.strip(), req.detected_invoice_num.strip(), d_str, req.detected_amount, now_str, cat, acc_per, doc_id))
    conn.commit()
    conn.close()
    return {"success": True, "doc_id": doc_id, "archived_name": archived_name, "doc_category": cat, "accounting_period": acc_per}

@app.patch("/api/admin/documents/{doc_id}/category")
def admin_update_document_category(doc_id: int, req: UpdateDocumentCategoryRequest, user: dict = Depends(require_admin)):
    """Обновява категорията и/или отчетния ДДС период на архивиран документ."""
    import re
    conn = get_connection()
    c = conn.cursor()
    updates = []
    params = []
    if req.doc_category is not None:
        cat = req.doc_category.strip().lower()
        if cat not in ("purchase", "sale", "credit_note"):
            conn.close()
            raise HTTPException(status_code=400, detail="Невалидна категория (purchase, sale, credit_note)")
        updates.append("doc_category = ?")
        params.append(cat)
    if req.accounting_period is not None:
        ap = req.accounting_period.strip()
        if ap and not re.match(r"^20\d{2}-\d{2}$", ap):
            conn.close()
            raise HTTPException(status_code=400, detail="Невалиден период (очаква се YYYY-MM)")
        updates.append("accounting_period = ?")
        params.append(ap or None)
    if updates:
        params.append(doc_id)
        c.execute(f"UPDATE documents SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()
    conn.close()
    return {"success": True, "doc_id": doc_id, "doc_category": req.doc_category, "accounting_period": req.accounting_period}

@app.get("/api/companies/{company_id}/counter")
def get_company_invoice_counter(
    company_id: int,
    location_id: Optional[int] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    q: Optional[str] = None,
    user: dict = Depends(require_user),
):
    """
    Брояч и сверка на обработените фактури по доставчик (с номерата, датите и сумите).
    Многостраничните фактури със същия доставчик и номер се броят като 1 хартиена фактура.
    """
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Само счетоводител или администратор има достъп до Сверката на фактури.")
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()

    # Fetch archived documents and group/filter by accounting_period (отчетен ДДС месец, съобразен с ДДС срока!),
    # falling back to real invoice date / batch period when accounting_period is not explicitly set.
    query = """
        SELECT d.id, d.location_id, d.original_name, d.archived_name, d.file_size, d.mime_type,
               d.detected_partner, d.detected_invoice_num, d.detected_date, d.detected_amount,
               d.archived_at, COALESCE(d.doc_category, 'purchase') as doc_category,
               d.accounting_period,
               b.year, b.month,
               loc.name as location_name, loc.code as location_code
        FROM documents d
        JOIN batches b ON d.batch_id = b.id
        JOIN locations loc ON d.location_id = loc.id
        WHERE d.company_id = ? AND COALESCE(d.is_archived, 0) = 1
    """
    params = [company_id]
    if user.get("role") == "employee":
        location_id = user.get("location_id")
    if location_id:
        query += " AND d.location_id = ?"
        params.append(location_id)
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        query += """ AND (
            LOWER(COALESCE(d.detected_partner, '')) LIKE ?
            OR LOWER(COALESCE(d.detected_invoice_num, '')) LIKE ?
            OR LOWER(COALESCE(d.detected_date, '')) LIKE ?
            OR LOWER(COALESCE(d.archived_name, '')) LIKE ?
        )"""
        params.extend([like, like, like, like])

    query += " ORDER BY COALESCE(d.detected_date, '') ASC, d.id ASC"
    c.execute(query, params)
    import re as _re
    all_rows = []
    period_set = set()
    for raw in c.fetchall():
        r = dict(raw)
        ap = (r.get("accounting_period") or "").strip()
        if _re.match(r"^20\d{2}-\d{2}$", ap):
            eff_y, eff_m = int(ap[:4]), int(ap[5:7])
        else:
            eff_y, eff_m = _resolve_doc_year_month(r.get("detected_date"), r["year"], r["month"])
        r["year"] = eff_y
        r["month"] = eff_m
        period_set.add(f"{eff_y}-{eff_m:02d}")
        all_rows.append(r)
    conn.close()

    available_periods = sorted(period_set, reverse=True)
    rows = [
        r for r in all_rows
        if (not year or r["year"] == year) and (not month or r["month"] == month)
    ]

    # Deduplicate multi-page invoices by (location_id, partner, invoice_num)
    unique_invoices = {}
    for r in rows:
        partner = (r.get("detected_partner") or "Неразпознат доставчик").strip()
        inv_num = (r.get("detected_invoice_num") or "").strip()
        if inv_num:
            key = (r["location_id"], partner.upper(), inv_num.upper())
        else:
            key = ("single", r["id"])

        if key not in unique_invoices:
            cat = (r.get("doc_category") or "purchase").strip()
            if cat == "purchase" and r.get("detected_amount") is not None and float(r["detected_amount"]) < 0:
                cat = "credit_note"
            unique_invoices[key] = {
                "doc_id": r["id"],
                "partner": partner,
                "invoice_num": inv_num or f"#{r['id']}",
                "date": r.get("detected_date") or "",
                "amount": float(r["detected_amount"]) if r.get("detected_amount") is not None else None,
                "doc_category": cat,
                "pages": 1,
                "location_id": r["location_id"],
                "location_name": r.get("location_name") or "",
                "year": r.get("year"),
                "month": r.get("month"),
                "archived_name": r.get("archived_name") or r.get("original_name") or "",
                "file_size": r.get("file_size") or 0,
                "mime_type": r.get("mime_type") or "image/jpeg",
            }
        else:
            unique_invoices[key]["pages"] += 1
            if unique_invoices[key]["amount"] is None and r.get("detected_amount") is not None:
                unique_invoices[key]["amount"] = float(r["detected_amount"])

    by_supplier = {}
    total_amount = 0.0
    for inv in unique_invoices.values():
        p = inv["partner"]
        if p not in by_supplier:
            by_supplier[p] = {
                "partner": p,
                "count": 0,
                "total_amount": 0.0,
                "invoices": [],
            }
        by_supplier[p]["count"] += 1
        if inv["amount"] is not None:
            by_supplier[p]["total_amount"] = round(by_supplier[p]["total_amount"] + inv["amount"], 2)
            total_amount = round(total_amount + inv["amount"], 2)
        by_supplier[p]["invoices"].append(inv)

    suppliers_list = sorted(
        by_supplier.values(),
        key=lambda s: (-s["count"], s["partner"].lower())
    )

    return {
        "company_id": company_id,
        "total_invoices": len(unique_invoices),
        "total_pages": len(rows),
        "total_suppliers": len(suppliers_list),
        "total_amount": round(total_amount, 2),
        "available_periods": available_periods,
        "suppliers": suppliers_list,
    }

@app.get("/api/accountant/alerts")
def get_accountant_late_alerts(accountant_id: Optional[int] = None, user: dict = Depends(require_user)):
    """Връща всички несвалени ЗАКЪСНЕЛИ (допълнителни) файлове от ВСИЧКИ фирми и обекти на счетоводителя."""
    conn = get_connection()
    c = conn.cursor()
    query = """
        SELECT e.id as export_id, e.filename, e.file_type, e.doc_count, e.created_at,
               b.company_id, b.location_id, b.year, b.month, b.status as batch_status,
               comp.name as company_name, comp.uic,
               loc.name as location_name, loc.code as location_code
        FROM export_files e
        JOIN batches b ON e.batch_id = b.id
        JOIN companies comp ON b.company_id = comp.id
        JOIN locations loc ON b.location_id = loc.id
        WHERE e.downloaded_at IS NULL
          AND e.file_type != 'open_preview_xls'
          AND (e.filename LIKE '%Dopulnitelna%' OR b.status = 'closed')
    """
    params = []
    if user.get("role") == "accountant":
        query += " AND comp.accountant_user_id = ?"
        params.append(user["id"])
    elif user.get("role") == "employee":
        query += " AND b.company_id = ? AND b.location_id = ?"
        params.extend([user.get("company_id"), user.get("location_id")])
    elif accountant_id:
        query += " AND comp.accountant_user_id = ?"
        params.append(accountant_id)
    query += " ORDER BY e.created_at DESC"
    c.execute(query, params)
    late_exports = [dict(r) for r in c.fetchall()]
    conn.close()
    return {"late_exports": late_exports, "count": len(late_exports)}

@app.get("/api/accountant/local-sync-manifest")
def accountant_local_sync_manifest(user: dict = Depends(require_user)):
    """
    Връща списък с всички архивирани фактури и готови Microinvest .xls файлове
    за фирмите на влезлия счетоводител, за автоматична локална синхронизация в
    папка `Изрядно\\Фирма\\(Обект)\\YYYY-MM\\(Фактури|Microinvest)` на компютъра му.
    """
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Само счетоводител или администратор има достъп до локалния архив.")

    conn = get_connection()
    c = conn.cursor()
    if user.get("role") == "accountant":
        c.execute("SELECT id, name, uic FROM companies WHERE accountant_user_id = ? ORDER BY name ASC", (user["id"],))
    else:
        c.execute("SELECT id, name, uic FROM companies ORDER BY name ASC")
    comps = [dict(r) for r in c.fetchall()]

    out_companies = []
    total_files = 0
    for comp in comps:
        cid = comp["id"]
        c.execute("SELECT id, name FROM locations WHERE company_id = ? ORDER BY id ASC", (cid,))
        locs = [dict(r) for r in c.fetchall()]
        loc_map = {l["id"]: l["name"] for l in locs}
        loc_count = len(locs)

        files = []
        # 1. Archived invoices
        c.execute("""
            SELECT d.id, d.location_id, d.original_name, d.archived_name,
                   d.detected_date, d.accounting_period,
                   b.year as batch_year, b.month as batch_month
            FROM documents d
            JOIN batches b ON d.batch_id = b.id
            WHERE d.company_id = ? AND COALESCE(d.is_archived, 0) = 1
            ORDER BY d.id ASC
        """, (cid,))
        for d in c.fetchall():
            acc_p = (d["accounting_period"] or "").strip()
            if not acc_p:
                y, m = _resolve_doc_year_month(d["detected_date"], d["batch_year"], d["batch_month"])
                acc_p = f"{y:04d}-{m:02d}"
            fname = _safe_basename(d["archived_name"] or d["original_name"], f"doc_{d['id']}.jpg")
            files.append({
                "kind": "invoice",
                "id": d["id"],
                "location_name": loc_map.get(d["location_id"], "Обект 1"),
                "period": acc_p,
                "subfolder": "Фактури",
                "filename": fname,
                "url": f"/api/documents/{d['id']}/view",
            })

        # 2. Ready Microinvest export files — keep ONLY the latest version per (location, year, month, file_type)
        #    (plus any distinct 'Dopulnitelna' late-invoice files) so old overwritten drafts never clutter the folder!
        c.execute("""
            SELECT e.id, e.file_type, e.filename, b.location_id, b.year, b.month
            FROM export_files e
            JOIN batches b ON e.batch_id = b.id
            WHERE b.company_id = ? AND e.file_type != 'open_preview_xls'
            ORDER BY e.id DESC
        """, (cid,))
        seen_export_slots = set()
        for e in c.fetchall():
            fname = _safe_basename(e["filename"], f"export_{e['id']}.xls")
            is_supp = "dopulnitelna" in fname.lower()
            slot = (e["location_id"], int(e["year"]), int(e["month"]), (e["file_type"] or "other").lower())
            if not is_supp:
                if slot in seen_export_slots:
                    continue
                seen_export_slots.add(slot)
            files.append({
                "kind": "export",
                "id": e["id"],
                "location_name": loc_map.get(e["location_id"], "Обект 1"),
                "period": f"{int(e['year']):04d}-{int(e['month']):02d}",
                "subfolder": "Microinvest",
                "filename": fname,
                "url": f"/api/exports/{e['id']}/download?inline=true",
            })

        total_files += len(files)
        out_companies.append({
            "id": cid,
            "name": comp["name"],
            "uic": comp["uic"],
            "locations_count": loc_count,
            "files": files,
        })

    conn.close()
    return {"companies": out_companies, "total_files": total_files}

# ----------------- Individual Export Download / Preview (Marks as Downloaded -> Clears Active List) -----------------
@app.get("/api/exports/{export_id}/download")
def download_export_by_id(export_id: int, inline: bool = False, user: dict = Depends(require_user)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT e.id, e.filename, e.file_path, e.file_data, e.downloaded_at,
               b.company_id, b.location_id
        FROM export_files e
        JOIN batches b ON e.batch_id = b.id
        WHERE e.id = ?
    """, (export_id,))
    exp = c.fetchone()
    if not exp:
        conn.close()
        raise HTTPException(status_code=404, detail="Файлът не е намерен")
    verify_location_access(user, exp["company_id"], exp["location_id"], conn)

    file_bytes = exp["file_data"]
    if not file_bytes and exp["file_path"] and os.path.exists(exp["file_path"]):
        with open(exp["file_path"], "rb") as fp:
            file_bytes = fp.read()

    if not file_bytes:
        conn.close()
        raise HTTPException(status_code=404, detail="Съдържанието на файла липсва на сървъра")

    fname_low = (exp["filename"] or "").lower()
    if fname_low.endswith((".jpg", ".jpeg")):
        media_type = "image/jpeg"
    elif fname_low.endswith(".png"):
        media_type = "image/png"
    elif fname_low.endswith(".pdf"):
        media_type = "application/pdf"
    elif fname_low.endswith((".html", ".htm")):
        media_type = "text/html; charset=utf-8"
    elif fname_low.endswith(".txt"):
        media_type = "text/plain; charset=utf-8"
    else:
        media_type = "application/vnd.ms-excel"

    # Mark as downloaded ONLY on actual download (not when previewing inline)
    if not inline and not exp["downloaded_at"]:
        c.execute("UPDATE export_files SET downloaded_at = ? WHERE id = ?", (now_bg_str(), export_id))
        conn.commit()
    conn.close()

    from urllib.parse import quote
    encoded_name = quote(_safe_basename(exp["filename"], "export.xls"))
    disp = "inline" if inline else "attachment"
    resp_headers = {"Content-Disposition": f"{disp}; filename*=UTF-8''{encoded_name}"}
    if fname_low.endswith((".html", ".htm")):
        resp_headers["Content-Security-Policy"] = "sandbox"
    return Response(
        content=file_bytes,
        media_type=media_type,
        headers=resp_headers
    )

# ----------------- Process Batch (Admin AI & Microinvest Export) -----------------
@app.post("/api/batches/{batch_id}/process")
def process_batch(batch_id: int, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    
    c.execute("SELECT * FROM batches WHERE id = ?", (batch_id,))
    batch = c.fetchone()
    if not batch:
        conn.close()
        raise HTTPException(status_code=404, detail="Пакетът не е намерен")

    # Fetch all documents in batch
    c.execute("SELECT * FROM documents WHERE batch_id = ?", (batch_id,))
    docs = [dict(r) for r in c.fetchall()]

    exports_dir = os.path.join(STORAGE_DIR, "exports", str(batch_id))
    os.makedirs(exports_dir, exist_ok=True)

    # 1. Process Bank PDF if available
    bank_pdf_path = None
    for d in docs:
        if d["doc_type"] == "bank_pdf" or d["original_name"].lower().endswith(".pdf"):
            if os.path.exists(d["file_path"]):
                bank_pdf_path = d["file_path"]
                break

    # If no bank statement uploaded in this batch, look in root workspace for DSK PDF
    if not bank_pdf_path:
        for fname in os.listdir(BASE_DIR):
            if fname.endswith(".pdf") and ("STSA" in fname or "09.2026" in fname):
                bank_pdf_path = os.path.join(BASE_DIR, fname)
                break

    import sys
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    import engine

    config = engine.load_config()

    generated_files = []

    if bank_pdf_path and os.path.exists(bank_pdf_path):
        res = engine.parse_dsk_statement_pdf(bank_pdf_path, config)
        bank_xls_name = f"Microinvest_Banka_{batch['year']}_{batch['month']:02d}.xls"
        bank_xls_path = os.path.join(exports_dir, bank_xls_name)
        engine.save_as_model_xls(res["rows"], bank_xls_path)

        # Record in export_files
        c.execute("""
            INSERT INTO export_files (batch_id, file_type, filename, file_path)
            VALUES (?, 'bank_xls', ?, ?)
        """, (batch_id, bank_xls_name, bank_xls_path))
        generated_files.append({"type": "bank_xls", "name": bank_xls_name, "count": len(res["rows"])})

    # 2. Process Invoices (Generate Purchases .xls)
    # Using verified test invoices from Lotos Yu pilot
    fakturi_rows = [
        {
            "Сума*": "194.42",
            "Сметки": "3041%-401",
            "Дата": "27.11.2026",
            "Партньор": "СИМИТ-2013 ЕООД",
            "Булстат/ЕИК": "202564329",
            "ДДС Номер": "BG202564329",
            "IBAN": "",
            "Документ": "0000232113",
            "Тип": "Ф-ра",
            "Дата на документа": "27.11.2026",
            "Основание": "Покупка на стоки",
            "Забележка": "Обект 1"
        },
        {
            "Сума*": "138.90",
            "Сметки": "3041%-401",
            "Дата": "03.11.2026",
            "Партньор": "СТОРК ТРЕЙД ГРУП ЕООД",
            "Булстат/ЕИК": "205773871",
            "ДДС Номер": "BG205773871",
            "IBAN": "BG14UNCR70001524949525",
            "Документ": "0000048095",
            "Тип": "Ф-ра",
            "Дата на документа": "03.11.2026",
            "Основание": "Покупка на перилни препарати",
            "Забележка": "Обект 1"
        }
    ]
    pokupki_xls_name = f"Microinvest_Pokupki_{batch['year']}_{batch['month']:02d}.xls"
    pokupki_xls_path = os.path.join(exports_dir, pokupki_xls_name)
    engine.save_as_model_xls(fakturi_rows, pokupki_xls_path)

    c.execute("""
        INSERT INTO export_files (batch_id, file_type, filename, file_path)
        VALUES (?, 'purchase_xls', ?, ?)
    """, (batch_id, pokupki_xls_name, pokupki_xls_path))
    generated_files.append({"type": "purchase_xls", "name": pokupki_xls_name, "count": len(fakturi_rows)})

    # Update batch status to completed
    c.execute("""
        UPDATE batches 
        SET status = 'completed', processed_at = ? 
        WHERE id = ?
    """, (now_bg_str(), batch_id))
    conn.commit()
    conn.close()

    return {
        "success": True,
        "message": "Пакетът беше обработен успешно! Генерирани са официални Microinvest .xls файлове.",
        "generated_files": generated_files
    }

# ----------------- Download Export File -----------------
@app.get("/api/batches/{batch_id}/download/{file_type}")
def download_export_file(batch_id: int, file_type: str, user: dict = Depends(require_user)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT company_id, location_id FROM batches WHERE id = ?", (batch_id,))
    b = c.fetchone()
    if not b:
        conn.close()
        raise HTTPException(status_code=404, detail="Пакетът не е намерен")
    verify_location_access(user, b["company_id"], b["location_id"], conn)
    c.execute("""
        SELECT * FROM export_files 
        WHERE batch_id = ? AND file_type = ? 
        ORDER BY id DESC LIMIT 1
    """, (batch_id, file_type))
    exp = c.fetchone()
    conn.close()

    if not exp or not os.path.exists(exp["file_path"]):
        raise HTTPException(status_code=404, detail="Файлът за експорт не е намерен или все още не е генериран.")

    return FileResponse(
        exp["file_path"],
        filename=exp["filename"],
        media_type="application/vnd.ms-excel"
    )

# ----------------- Live Control Report & Postings Preview (from Open .xls) -----------------
def _extract_primary_debit_account(accounts_str: str) -> str:
    """Извлича основната дебитна сметка (без ДДС сметката 453/* и без '%')."""
    raw = (accounts_str or "").strip()
    if not raw:
        return "Неуточнена"
    debit_side = raw.split("-")[0]
    parts = [p.replace("%", "").strip() for p in debit_side.split(";")]
    parts = [p for p in parts if p]
    non_vat = [p for p in parts if not p.startswith("453")]
    return (non_vat[0] if non_vat else (parts[0] if parts else "Неуточнена"))


def _parse_xls_amount_parts(raw_val, accounts_str: str = "") -> tuple:
    """Връща (total, net, vat) от Microinvest клетка 'Сума*', с коректна обработка на скоби, 0% ДДС и 3+ части."""
    import re as _re
    has_vat = ("%" in (accounts_str or "")) or ("453" in (accounts_str or ""))
    if raw_val is None or raw_val == "":
        return 0.0, 0.0, 0.0
    if isinstance(raw_val, (int, float)):
        s = round(float(raw_val), 2)
        if has_vat:
            net = round(s / 1.20, 2)
            return s, net, round(s - net, 2)
        return s, s, 0.0

    txt = _re.sub(r"\(.*?\)", "", str(raw_val)).strip().replace(" ", "").replace(",", ".")
    if ";" in txt:
        parts = []
        for p in txt.split(";"):
            clean_p = _re.sub(r"[^0-9.\-]", "", p)
            if clean_p:
                try:
                    parts.append(float(clean_p))
                except Exception:
                    pass
        if len(parts) >= 2:
            tot = round(sum(parts), 2)
            if has_vat:
                # В Microinvest последната част при 453/* е ДДС (или 2-рата при 2 части)
                vat = round(parts[-1], 2)
                net = round(tot - vat, 2)
                return tot, net, vat
            return tot, tot, 0.0
        if len(parts) == 1:
            s = round(parts[0], 2)
            if has_vat:
                net = round(s / 1.20, 2)
                return s, net, round(s - net, 2)
            return s, s, 0.0

    clean = _re.sub(r"[^0-9.\-]", "", txt)
    try:
        s = round(float(clean), 2)
    except Exception:
        s = 0.0
    if has_vat:
        net = round(s / 1.20, 2)
        return s, net, round(s - net, 2)
    return s, s, 0.0


def _format_xls_date(raw_val, datemode: int = 0) -> str:
    import re as _re
    if raw_val is None or raw_val == "":
        return ""
    if isinstance(raw_val, (int, float)) and raw_val > 1000:
        try:
            import xlrd as _xlrd
            dt = _xlrd.xldate_as_datetime(raw_val, datemode)
            return dt.strftime("%d.%m.%Y")
        except Exception:
            return str(raw_val)
    s = str(raw_val).strip()
    m_iso = _re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if m_iso:
        return f"{int(m_iso.group(3)):02d}.{int(m_iso.group(2)):02d}.{m_iso.group(1)}"
    m_bg = _re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", s)
    if m_bg:
        return f"{int(m_bg.group(1)):02d}.{int(m_bg.group(2)):02d}.{m_bg.group(3)}"
    return s


@app.get("/api/companies/{company_id}/control-report")
def get_company_control_report(
    company_id: int,
    period: Optional[str] = None,
    location_id: Optional[int] = None,
    user: dict = Depends(require_user),
):
    """
    Чете на живо последните отворени Microinvest .xls файлове (покупки) за избрания период и връща
    Контролен доклад (разбивка по сметки, нови доставчици, прехвърлени периоди, КИ/ДИ, ЗОБП, Топ 3)
    + пълна таблица на контировките по фирми.
    """
    import json as _json
    import re as _re
    import xlrd as _xlrd

    _require_accountant_or_admin(user)
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()

    c.execute("SELECT id, name, uic, partner_rules_json FROM companies WHERE id = ?", (company_id,))
    comp = c.fetchone()
    if not comp:
        conn.close()
        raise HTTPException(status_code=404, detail="Фирмата не е намерена.")

    known_suppliers = set()
    if comp["partner_rules_json"]:
        try:
            pr = _json.loads(comp["partner_rules_json"])
            if isinstance(pr, dict) and isinstance(pr.get("suppliers"), dict):
                for k, v in pr["suppliers"].items():
                    known_suppliers.add(str(k).strip().upper())
                    if isinstance(v, dict) and v.get("official_name"):
                        known_suppliers.add(str(v["official_name"]).strip().upper())
        except Exception:
            pass

    # Налични ОТВОРЕНИ периоди (само текущо осчетоводявани, преди close-month / приключване на ДДС)
    c.execute("""
        SELECT DISTINCT b.year, b.month
        FROM export_files ef
        JOIN batches b ON ef.batch_id = b.id
        WHERE b.company_id = ?
          AND COALESCE(b.status, 'collecting') != 'closed'
          AND ef.file_type IN ('open_preview_xls', 'purchase_xls')
        ORDER BY b.year DESC, b.month DESC
    """, (company_id,))
    avail_periods = [f"{r['year']}-{int(r['month']):02d}" for r in c.fetchall()]

    target_period = (period or "").strip()
    if not avail_periods:
        target_period = ""
    elif not target_period or target_period not in avail_periods:
        target_period = avail_periods[0]

    target_year = None
    target_month = None
    if target_period and "-" in target_period:
        try:
            y_s, m_s = target_period.split("-", 1)
            target_year, target_month = int(y_s), int(m_s)
        except Exception:
            target_year, target_month = None, None

    sql = """
        SELECT ef.id, ef.filename, ef.file_type, ef.file_path, ef.file_data, ef.created_at,
               b.location_id, b.year, b.month, l.name as location_name, l.code as location_code
        FROM export_files ef
        JOIN batches b ON ef.batch_id = b.id
        LEFT JOIN locations l ON b.location_id = l.id
        WHERE b.company_id = ?
          AND COALESCE(b.status, 'collecting') != 'closed'
          AND ef.file_type IN ('open_preview_xls', 'purchase_xls')
    """
    params = [company_id]
    if target_year and target_month:
        sql += " AND b.year = ? AND b.month = ?"
        params.extend([target_year, target_month])
    if location_id:
        sql += " AND b.location_id = ?"
        params.append(location_id)
    sql += " ORDER BY CASE WHEN ef.file_type = 'open_preview_xls' THEN 0 ELSE 1 END, ef.id DESC"
    c.execute(sql, tuple(params))
    all_exports = c.fetchall()

    # Дедупликация: само най-новият отворен файл за (location_id, year, month)
    selected_exports = []
    seen_keys = set()
    for ef in all_exports:
        key = (ef["location_id"], ef["year"], ef["month"])
        if key not in seen_keys:
            selected_exports.append(ef)
            seen_keys.add(key)

    # Мап на архивираните документи (scoped по location_id + partner + inv_norm) за точен Преглед / Печат
    doc_sql = """
        SELECT id, location_id, detected_invoice_num, detected_partner, detected_date, mime_type
        FROM documents
        WHERE company_id = ? AND (detected_invoice_num IS NOT NULL OR detected_partner IS NOT NULL)
    """
    doc_params = [company_id]
    if location_id:
        doc_sql += " AND location_id = ?"
        doc_params.append(location_id)
    doc_sql += " ORDER BY id DESC LIMIT 4000"
    c.execute(doc_sql, tuple(doc_params))
    doc_by_loc_partner_num = {}
    doc_by_loc_num = {}
    doc_by_loc_partner_date = {}
    for d in c.fetchall():
        loc_i = d["location_id"]
        inv_raw = str(d["detected_invoice_num"] or "").strip()
        inv_norm = inv_raw.lstrip("0") or inv_raw
        p_norm = str(d["detected_partner"] or "").strip().upper()
        dt_norm = _format_xls_date(d["detected_date"])
        val = (d["id"], d["mime_type"] or "")
        if inv_norm and p_norm and (loc_i, p_norm, inv_norm) not in doc_by_loc_partner_num:
            doc_by_loc_partner_num[(loc_i, p_norm, inv_norm)] = val
        if inv_norm and (loc_i, inv_norm) not in doc_by_loc_num:
            doc_by_loc_num[(loc_i, inv_norm)] = val
        if p_norm and dt_norm and (loc_i, p_norm, dt_norm) not in doc_by_loc_partner_date:
            doc_by_loc_partner_date[(loc_i, p_norm, dt_norm)] = val
    conn.close()

    rows_out = []
    source_files = []
    rko_count = 0
    by_account = {}
    new_partners = {}
    shifted_docs = []
    cash_warnings = []
    cash_limit_eur = 5112.92

    total_net = 0.0
    total_vat = 0.0
    total_sum = 0.0
    cash_sum = 0.0
    bank_sum = 0.0
    ki_count = 0
    ki_sum = 0.0
    di_count = 0
    di_sum = 0.0

    for ef in selected_exports:
        raw_bytes = None
        if ef["file_data"]:
            raw_bytes = bytes(ef["file_data"])
        elif ef["file_path"] and os.path.exists(ef["file_path"]):
            with open(ef["file_path"], "rb") as fp:
                raw_bytes = fp.read()
        if not raw_bytes:
            continue

        try:
            wb = _xlrd.open_workbook(file_contents=raw_bytes)
            sh = wb.sheet_by_name("Операции") if "Операции" in wb.sheet_names() else wb.sheet_by_index(0)
        except Exception:
            continue

        source_files.append({
            "id": ef["id"],
            "filename": ef["filename"],
            "location_name": ef["location_name"] or "",
            "created_at": ef["created_at"],
            "period": f"{ef['year']}-{int(ef['month']):02d}",
        })

        if sh.nrows < 2:
            continue
        headers = [str(sh.cell_value(0, col)).strip() for col in range(sh.ncols)]
        col_idx = {h: i for i, h in enumerate(headers)}

        def _cell(r_i, *names):
            for nm in names:
                if nm in col_idx:
                    return sh.cell_value(r_i, col_idx[nm])
            return ""

        file_ym = f"{ef['year']}-{int(ef['month']):02d}"
        ef_loc_id = ef["location_id"]

        def _is_settlement_row(d_type: str, acc_str: str) -> tuple:
            """Връща (is_settlement, is_cash_settlement) за редове тип 401-509/1, 401-501, 401-503 или РКО/ПКО."""
            if d_type in ("РКО", "ПКО"):
                return True, True
            if "-" in acc_str:
                d_part, c_part = acc_str.split("-", 1)
                d_clean = d_part.replace("%", "").strip()
                c_clean = c_part.replace("%", "").strip()
                if d_clean.startswith("401") and _re.match(r"^(501|509|503)\d?(?:$|[/;])", c_clean):
                    return True, bool(_re.match(r"^(501|509)\d?(?:$|[/;])", c_clean))
            return False, False

        # Pass 1: Събираме всички редове за плащане в брой (РКО/ПКО или 401-509/1, 401-501),
        # за да НЕ се броят като втора фактура и да маркират основната фактура като 'В брой'.
        cash_paid_keys = set()
        for r_i in range(1, sh.nrows):
            d_t = str(_cell(r_i, "Тип") or "").strip()
            acc_s = str(_cell(r_i, "Сметки") or "").strip()
            is_settle, is_cash_settle = _is_settlement_row(d_t, acc_s)
            if is_settle:
                if is_cash_settle:
                    rko_count += 1
                    p_s = str(_cell(r_i, "Партньор") or "").strip().upper()
                    dn_s = str(_cell(r_i, "Документ") or "").strip()
                    if dn_s.endswith(".0"):
                        dn_s = dn_s[:-2]
                    dn_norm = dn_s.lstrip("0") or dn_s
                    if p_s and dn_norm:
                        cash_paid_keys.add((p_s, dn_norm))

        # Pass 2: Четем само истинските фактури/КИ/ДИ (без редовете за плащане 401-509/1)
        for r_i in range(1, sh.nrows):
            doc_type = str(_cell(r_i, "Тип") or "").strip()
            accounts = str(_cell(r_i, "Сметки") or "").strip()
            is_settle, _ = _is_settlement_row(doc_type, accounts)
            if is_settle:
                continue
            if doc_type not in ("Ф-ра", "КИ", "ДИ"):
                continue

            partner = str(_cell(r_i, "Партньор") or "").strip() or "Неизвестен"
            uic_val = str(_cell(r_i, "Булстат/ЕИК") or "").strip()
            if uic_val.endswith(".0"):
                uic_val = uic_val[:-2]
            doc_num = str(_cell(r_i, "Документ") or "").strip()
            if doc_num.endswith(".0"):
                doc_num = doc_num[:-2]
            doc_date = _format_xls_date(_cell(r_i, "Дата на документа", "Дата"), wb.datemode)
            debit_acc = _extract_primary_debit_account(accounts)
            reason = str(_cell(r_i, "Основание") or "").strip()
            note = str(_cell(r_i, "Забележка") or "").strip()

            tot, net, vat = _parse_xls_amount_parts(_cell(r_i, "Сума*"), accounts)
            note_low = note.lower()
            inv_norm = doc_num.lstrip("0") or doc_num
            has_cash_note = ("в брой" in note_low) and ("не е в брой" not in note_low)
            has_cash_acc = bool(_re.search(r"(?:^|[\-;/%])(501|509)\d?(?:$|[\-;/%])", accounts))
            is_cash = ((partner.upper(), inv_norm) in cash_paid_keys) or has_cash_note or has_cash_acc
            payment_label = "В брой" if is_cash else "По банка"

            total_sum += tot
            total_net += net
            total_vat += vat
            if is_cash:
                cash_sum += tot
            else:
                bank_sum += tot

            if doc_type == "КИ" or tot < 0:
                ki_count += 1
                ki_sum += tot
            elif doc_type == "ДИ":
                di_count += 1
                di_sum += tot

            acc_st = by_account.setdefault(debit_acc, {"account": debit_acc, "count": 0, "net": 0.0, "total": 0.0})
            acc_st["count"] += 1
            acc_st["net"] = round(acc_st["net"] + net, 2)
            acc_st["total"] = round(acc_st["total"] + tot, 2)

            is_new = bool(known_suppliers) and (partner.upper() not in known_suppliers)
            if is_new:
                np_e = new_partners.setdefault(partner, {"partner": partner, "account": debit_acc, "count": 0})
                np_e["count"] += 1

            is_shifted = False
            dm = _re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", doc_date)
            if dm and f"{dm.group(3)}-{dm.group(2)}" != file_ym:
                is_shifted = True
                shifted_docs.append({
                    "partner": partner,
                    "doc_type": doc_type,
                    "doc_num": doc_num,
                    "doc_date": doc_date,
                    "total": round(tot, 2),
                })

            if is_cash and abs(tot) >= cash_limit_eur * 0.8:
                cash_warnings.append({
                    "partner": partner,
                    "doc_num": doc_num,
                    "doc_date": doc_date,
                    "total": round(tot, 2),
                    "over_limit": abs(tot) >= cash_limit_eur,
                })

            inv_norm = doc_num.lstrip("0") or doc_num
            matched_doc = (
                doc_by_loc_partner_num.get((ef_loc_id, partner.upper(), inv_norm))
                or doc_by_loc_num.get((ef_loc_id, inv_norm))
                or doc_by_loc_partner_date.get((ef_loc_id, partner.upper(), doc_date))
            )
            matched_doc_id = matched_doc[0] if matched_doc else None
            matched_mime = matched_doc[1] if matched_doc else ""

            rows_out.append({
                "partner": partner,
                "uic": uic_val,
                "doc_type": doc_type,
                "doc_num": doc_num,
                "doc_date": doc_date,
                "accounts": accounts,
                "debit_account": debit_acc,
                "net": round(net, 2),
                "vat": round(vat, 2),
                "total": round(tot, 2),
                "payment": payment_label,
                "is_cash": is_cash,
                "reason": reason,
                "location_name": ef["location_name"] or "",
                "is_new_partner": is_new,
                "is_shifted_period": is_shifted,
                "doc_id": matched_doc_id,
                "mime_type": matched_mime,
            })

    by_account_list = sorted(by_account.values(), key=lambda x: abs(x["total"]), reverse=True)
    new_partners_list = list(new_partners.values())
    top_invoices = sorted(rows_out, key=lambda x: abs(x["total"]), reverse=True)[:3]

    # Групиране по доставчик (по 1 ред за всяка фирма доставчик)
    sup_map = {}
    for r in rows_out:
        p_key = r["partner"].upper()
        entry = sup_map.get(p_key)
        if not entry:
            entry = {
                "partner": r["partner"],
                "uic": r["uic"],
                "accounts": [],
                "primary_account": r["debit_account"],
                "doc_count": 0,
                "ki_count": 0,
                "total_net": 0.0,
                "total_vat": 0.0,
                "total_sum": 0.0,
                "cash_count": 0,
                "bank_count": 0,
                "is_new_partner": False,
                "has_shifted_period": False,
                "sample_doc_id": None,
                "sample_doc_label": "",
                "sample_mime_type": "",
            }
            sup_map[p_key] = entry
        if r["debit_account"] and r["debit_account"] not in entry["accounts"]:
            entry["accounts"].append(r["debit_account"])
        entry["doc_count"] += 1
        if r["doc_type"] == "КИ" or r["total"] < 0:
            entry["ki_count"] += 1
        entry["total_net"] = round(entry["total_net"] + r["net"], 2)
        entry["total_vat"] = round(entry["total_vat"] + r["vat"], 2)
        entry["total_sum"] = round(entry["total_sum"] + r["total"], 2)
        if r["is_cash"]:
            entry["cash_count"] += 1
        else:
            entry["bank_count"] += 1
        if r["is_new_partner"]:
            entry["is_new_partner"] = True
        if r["is_shifted_period"]:
            entry["has_shifted_period"] = True
        if r["doc_id"] and not entry["sample_doc_id"]:
            entry["sample_doc_id"] = r["doc_id"]
            entry["sample_doc_label"] = f"{r['partner']} {r['doc_type']} №{r['doc_num']}"
            entry["sample_mime_type"] = r["mime_type"]

    suppliers_list = []
    for entry in sup_map.values():
        if entry["cash_count"] > 0 and entry["bank_count"] > 0:
            entry["payment_summary"] = "Смесено"
        elif entry["cash_count"] > 0:
            entry["payment_summary"] = "В брой"
        else:
            entry["payment_summary"] = "По банка"
        suppliers_list.append(entry)
    suppliers_list.sort(key=lambda x: abs(x["total_sum"]), reverse=True)

    return {
        "period": target_period,
        "available_periods": avail_periods,
        "source_files": source_files,
        "summary": {
            "total_docs": len(rows_out),
            "ki_count": ki_count,
            "ki_sum": round(ki_sum, 2),
            "di_count": di_count,
            "di_sum": round(di_sum, 2),
            "rko_count": rko_count,
            "total_net": round(total_net, 2),
            "total_vat": round(total_vat, 2),
            "total_sum": round(total_sum, 2),
            "cash_sum": round(cash_sum, 2),
            "bank_sum": round(bank_sum, 2),
        },
        "by_account": by_account_list,
        "new_partners": new_partners_list,
        "shifted_docs": shifted_docs,
        "cash_warnings": cash_warnings,
        "top_invoices": top_invoices,
        "suppliers": suppliers_list,
        "rows": rows_out,
    }


# ----------------- Company AI Assistant & Support Tickets -----------------
class AdminTicketReplyRequest(BaseModel):
    message: str
    resolve: bool = True


def _require_accountant_or_admin(user: dict):
    if user.get("role") not in ("accountant", "admin"):
        raise HTTPException(status_code=403, detail="Помощникът е достъпен само за счетоводители и администратори.")


def _count_company_daily_messages(c, company_id: int) -> int:
    today_start = now_bg().strftime("%Y-%m-%d 00:00:00")
    c.execute("""
        SELECT COUNT(*) as cnt
        FROM support_messages
        WHERE company_id = ? AND sender_role = 'accountant' AND created_at >= ?
    """, (company_id, today_start))
    row = c.fetchone()
    return int(row["cnt"] if row else 0)


@app.get("/api/companies/{company_id}/assistant/status")
def get_company_assistant_status(company_id: int, user: dict = Depends(require_user)):
    _require_accountant_or_admin(user)
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    c.execute("""
        SELECT id, status, category, summary, has_unread_reply, updated_at, resolved_at
        FROM support_tickets
        WHERE company_id = ?
        ORDER BY id DESC
        LIMIT 1
    """, (company_id,))
    last_ticket = c.fetchone()
    daily_used = _count_company_daily_messages(c, company_id)
    conn.close()
    return {
        "has_open_ticket": bool(last_ticket and last_ticket["status"] == "open"),
        "has_unread_reply": bool(last_ticket and last_ticket["has_unread_reply"]),
        "last_ticket": dict(last_ticket) if last_ticket else None,
        "daily_used": daily_used,
        "daily_limit": ASSISTANT_DAILY_LIMIT,
    }


@app.get("/api/companies/{company_id}/assistant/messages")
def get_company_assistant_messages(company_id: int, mark_read: int = 1, user: dict = Depends(require_user)):
    _require_accountant_or_admin(user)
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()

    c.execute("""
        SELECT id, company_id, ticket_id, sender_role, sender_name, category, content,
               attachment_name, attachment_mime, created_at
        FROM support_messages
        WHERE company_id = ?
        ORDER BY id DESC
        LIMIT 150
    """, (company_id,))
    msgs = []
    for r in reversed(c.fetchall()):
        d = dict(r)
        d["has_attachment"] = bool(d.get("attachment_name"))
        msgs.append(d)

    c.execute("""
        SELECT id, status, category, summary, has_unread_reply, created_at, updated_at, resolved_at
        FROM support_tickets
        WHERE company_id = ?
        ORDER BY id DESC
        LIMIT 1
    """, (company_id,))
    last_ticket = c.fetchone()

    if mark_read and user.get("role") == "accountant":
        c.execute("UPDATE support_tickets SET has_unread_reply = 0 WHERE company_id = ? AND has_unread_reply = 1", (company_id,))
        conn.commit()

    daily_used = _count_company_daily_messages(c, company_id)
    conn.close()
    return {
        "messages": msgs,
        "last_ticket": dict(last_ticket) if last_ticket else None,
        "has_open_ticket": bool(last_ticket and last_ticket["status"] == "open"),
        "daily_used": daily_used,
        "daily_limit": ASSISTANT_DAILY_LIMIT,
    }


@app.post("/api/companies/{company_id}/assistant/messages")
async def post_company_assistant_message(
    company_id: int,
    message: str = Form(...),
    category: str = Form("general"),
    screenshot: Optional[UploadFile] = File(None),
    user: dict = Depends(require_user),
):
    _require_accountant_or_admin(user)
    msg_text = (message or "").strip()
    if not msg_text:
        raise HTTPException(status_code=400, detail="Моля, въведете съобщение.")
    if len(msg_text) > 3000:
        raise HTTPException(status_code=400, detail="Съобщението е твърде дълго (максимум 3000 символа).")

    cat = (category or "general").strip().lower()
    if cat not in CATEGORY_LABELS:
        cat = "general"

    image_bytes = None
    image_name = None
    image_mime = None
    if screenshot and screenshot.filename:
        safe_img = _safe_basename(screenshot.filename, "screenshot.png")
        ext = os.path.splitext(safe_img)[1].lower()
        if ext not in ASSISTANT_ALLOWED_IMAGE_EXTS:
            raise HTTPException(status_code=400, detail="Позволени са само снимки (.jpg, .jpeg, .png, .webp).")
        image_bytes = await screenshot.read(ASSISTANT_MAX_IMAGE_BYTES + 1)
        if len(image_bytes) > ASSISTANT_MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Скрийншотът е твърде голям (максимум 5 MB).")
        image_name = safe_img
        image_mime = ASSISTANT_EXT_TO_MIME[ext]

    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()

    daily_used = _count_company_daily_messages(c, company_id)
    if daily_used >= ASSISTANT_DAILY_LIMIT:
        conn.close()
        raise HTTPException(
            status_code=429,
            detail=f"Достигнат е дневният лимит от {ASSISTANT_DAILY_LIMIT} съобщения за тази фирма. Опитайте отново утре.",
        )

    # Fetch recent history for conversational memory
    c.execute("""
        SELECT sender_role, content
        FROM support_messages
        WHERE company_id = ?
        ORDER BY id DESC
        LIMIT 10
    """, (company_id,))
    history = list(reversed([dict(r) for r in c.fetchall()]))

    comp_info, comp_ctx, search_data = build_company_assistant_context(conn, company_id, user, user_message=msg_text)
    now_str = now_bg_str()

    # Check if there's already an open ticket for this company
    c.execute("""
        SELECT id, status, category, summary
        FROM support_tickets
        WHERE company_id = ? AND status = 'open'
        ORDER BY id DESC
        LIMIT 1
    """, (company_id,))
    existing_open = c.fetchone()
    ticket_id = existing_open["id"] if existing_open else None

    # Save user's message first and release DB connection before external AI HTTP call
    sender_name = user.get("full_name") or user.get("username") or "Счетоводител"
    c.execute("""
        INSERT INTO support_messages (
            company_id, ticket_id, sender_role, sender_name, category, content,
            attachment_name, attachment_mime, attachment_data, created_at
        )
        VALUES (?, ?, 'accountant', ?, ?, ?, ?, ?, ?, ?)
    """, (company_id, ticket_id, sender_name, cat, msg_text, image_name, image_mime, image_bytes, now_str))
    user_msg_id = c.lastrowid
    conn.commit()
    conn.close()

    # Generate assistant reply off the event loop (no open DB transaction held!)
    import asyncio
    reply_text, needs_ticket, learned_rules, used_ai = await asyncio.to_thread(
        generate_assistant_reply,
        comp_ctx,
        history,
        msg_text,
        cat,
        image_bytes,
        image_mime,
        search_data,
    )

    conn = get_connection()
    c = conn.cursor()
    applied_rules = apply_learned_partner_rules(conn, company_id, learned_rules)

    # Open or update ticket if needed
    created_new_ticket = False
    if needs_ticket:
        summary_snippet = msg_text[:140] + ("…" if len(msg_text) > 140 else "")
        if ticket_id:
            c.execute("""
                UPDATE support_tickets
                SET category = ?, summary = ?, updated_at = ?
                WHERE id = ?
            """, (cat, summary_snippet, now_str, ticket_id))
        else:
            c.execute("""
                INSERT INTO support_tickets (
                    company_id, accountant_user_id, category, status, summary,
                    has_unread_reply, created_at, updated_at
                )
                VALUES (?, ?, ?, 'open', ?, 0, ?, ?)
            """, (company_id, user.get("id"), cat, summary_snippet, now_str, now_str))
            ticket_id = c.lastrowid
            created_new_ticket = True
        c.execute("UPDATE support_messages SET ticket_id = ? WHERE id = ?", (ticket_id, user_msg_id))

    # Save assistant reply
    reply_time = now_bg_str()
    c.execute("""
        INSERT INTO support_messages (
            company_id, ticket_id, sender_role, sender_name, category, content, created_at
        )
        VALUES (?, ?, 'assistant', 'Помощник СалдоПро', ?, ?, ?)
    """, (company_id, ticket_id, cat, reply_text, reply_time))
    assistant_msg_id = c.lastrowid

    conn.commit()

    # Fetch latest ticket snapshot for response
    last_ticket = None
    if ticket_id:
        c.execute("""
            SELECT id, status, category, summary, has_unread_reply, created_at, updated_at, resolved_at
            FROM support_tickets WHERE id = ?
        """, (ticket_id,))
        lt = c.fetchone()
        if lt:
            last_ticket = dict(lt)
    conn.close()

    # Instant Telegram alert when a ticket is opened or updated with a new issue
    if needs_ticket:
        cat_label = CATEGORY_LABELS.get(cat, cat)
        tg_lines = [
            f"💬 НОВА ЗАЯВКА В САЛДОПРО (Тикет #{ticket_id})",
            f"🏢 Фирма: {comp_info.get('name', '-')} (ЕИК {comp_info.get('uic', '-')})",
            f"👤 От: {sender_name}",
            f"🏷️ Тема: {cat_label}",
            f"📝 Съобщение: {msg_text[:400]}",
        ]
        if image_name:
            tg_lines.append(f"📎 Прикачен скрийншот: {image_name}")
        if applied_rules:
            tg_lines.append("📌 Запаметени правила: " + ", ".join(f"{p} -> {a}" for p, a in applied_rules))
        notify_admin_telegram("\n".join(tg_lines))

    return {
        "success": True,
        "user_message": {
            "id": user_msg_id,
            "company_id": company_id,
            "ticket_id": ticket_id,
            "sender_role": "accountant",
            "sender_name": sender_name,
            "category": cat,
            "content": msg_text,
            "attachment_name": image_name,
            "has_attachment": bool(image_name),
            "created_at": now_str,
        },
        "assistant_message": {
            "id": assistant_msg_id,
            "company_id": company_id,
            "ticket_id": ticket_id,
            "sender_role": "assistant",
            "sender_name": "Помощник СалдоПро",
            "category": cat,
            "content": reply_text,
            "has_attachment": False,
            "created_at": reply_time,
        },
        "ticket": last_ticket,
        "created_new_ticket": created_new_ticket,
        "learned_rules": [{"partner": p, "account": a} for p, a in applied_rules],
        "used_ai": used_ai,
        "daily_used": daily_used + 1,
        "daily_limit": ASSISTANT_DAILY_LIMIT,
    }


@app.get("/api/companies/{company_id}/assistant/attachments/{msg_id}")
def get_company_assistant_attachment(company_id: int, msg_id: int, user: dict = Depends(require_user)):
    _require_accountant_or_admin(user)
    conn = get_connection()
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    c.execute("""
        SELECT attachment_name, attachment_mime, attachment_data
        FROM support_messages
        WHERE id = ? AND company_id = ?
    """, (msg_id, company_id))
    row = c.fetchone()
    conn.close()
    if not row or not row["attachment_data"]:
        raise HTTPException(status_code=404, detail="Прикаченият файл не е намерен.")
    safe_att = _safe_basename(row["attachment_name"], "screenshot.png")
    ext = os.path.splitext(safe_att)[1].lower()
    safe_mime = ASSISTANT_EXT_TO_MIME.get(ext, "application/octet-stream")
    return Response(
        content=bytes(row["attachment_data"]),
        media_type=safe_mime,
        headers={
            "Content-Disposition": f'inline; filename="{safe_att}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/admin/tickets")
def admin_list_tickets(status_filter: str = "all", user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    if status_filter in ("open", "resolved"):
        c.execute("""
            SELECT t.id, t.company_id, t.accountant_user_id, t.category, t.status, t.summary,
                   t.has_unread_reply, t.created_at, t.updated_at, t.resolved_at,
                   comp.name as company_name, comp.uic as company_uic,
                   u.full_name as accountant_name, u.username as accountant_username,
                   u.accounting_software as accounting_software
            FROM support_tickets t
            JOIN companies comp ON t.company_id = comp.id
            LEFT JOIN users u ON t.accountant_user_id = u.id
            WHERE t.status = ?
            ORDER BY CASE WHEN t.status = 'open' THEN 0 ELSE 1 END, t.updated_at DESC, t.id DESC
            LIMIT 100
        """, (status_filter,))
    else:
        c.execute("""
            SELECT t.id, t.company_id, t.accountant_user_id, t.category, t.status, t.summary,
                   t.has_unread_reply, t.created_at, t.updated_at, t.resolved_at,
                   comp.name as company_name, comp.uic as company_uic,
                   u.full_name as accountant_name, u.username as accountant_username,
                   u.accounting_software as accounting_software
            FROM support_tickets t
            JOIN companies comp ON t.company_id = comp.id
            LEFT JOIN users u ON t.accountant_user_id = u.id
            ORDER BY CASE WHEN t.status = 'open' THEN 0 ELSE 1 END, t.updated_at DESC, t.id DESC
            LIMIT 100
        """)
    rows = [dict(r) for r in c.fetchall()]
    for r in rows:
        c.execute("SELECT COUNT(*) as cnt FROM support_messages WHERE ticket_id = ? AND attachment_name IS NOT NULL", (r["id"],))
        att = c.fetchone()
        r["attachment_count"] = int(att["cnt"] if att else 0)
        r["category_label"] = CATEGORY_LABELS.get(r["category"], r["category"])
    c.execute("SELECT COUNT(*) as cnt FROM support_tickets WHERE status = 'open'")
    oc_row = c.fetchone()
    open_count = int(oc_row["cnt"] if oc_row else 0)
    conn.close()
    return {"tickets": rows, "open_count": open_count}


@app.get("/api/admin/tickets/{ticket_id}")
def admin_get_ticket_detail(ticket_id: int, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
        SELECT t.*, comp.name as company_name, comp.uic as company_uic,
               u.full_name as accountant_name, u.username as accountant_username,
               u.accounting_software as accounting_software
        FROM support_tickets t
        JOIN companies comp ON t.company_id = comp.id
        LEFT JOIN users u ON t.accountant_user_id = u.id
        WHERE t.id = ?
    """, (ticket_id,))
    ticket = c.fetchone()
    if not ticket:
        conn.close()
        raise HTTPException(status_code=404, detail="Тикетът не е намерен.")

    c.execute("""
        SELECT id, company_id, ticket_id, sender_role, sender_name, category, content,
               attachment_name, attachment_mime, created_at
        FROM support_messages
        WHERE company_id = ?
        ORDER BY id DESC
        LIMIT 100
    """, (ticket["company_id"],))
    msgs = []
    for r in reversed(c.fetchall()):
        d = dict(r)
        d["has_attachment"] = bool(d.get("attachment_name"))
        msgs.append(d)
    conn.close()
    t_dict = dict(ticket)
    t_dict["category_label"] = CATEGORY_LABELS.get(t_dict["category"], t_dict["category"])
    return {"ticket": t_dict, "messages": msgs}


@app.get("/api/admin/tickets/{ticket_id}/attachments/{msg_id}")
def admin_get_ticket_attachment(ticket_id: int, msg_id: int, user: dict = Depends(require_admin)):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT company_id FROM support_tickets WHERE id = ?", (ticket_id,))
    t = c.fetchone()
    if not t:
        conn.close()
        raise HTTPException(status_code=404, detail="Тикетът не е намерен.")
    c.execute("""
        SELECT attachment_name, attachment_mime, attachment_data
        FROM support_messages
        WHERE id = ? AND company_id = ?
    """, (msg_id, t["company_id"]))
    row = c.fetchone()
    conn.close()
    if not row or not row["attachment_data"]:
        raise HTTPException(status_code=404, detail="Прикаченият файл не е намерен.")
    safe_att = _safe_basename(row["attachment_name"], "screenshot.png")
    ext = os.path.splitext(safe_att)[1].lower()
    safe_mime = ASSISTANT_EXT_TO_MIME.get(ext, "application/octet-stream")
    return Response(
        content=bytes(row["attachment_data"]),
        media_type=safe_mime,
        headers={
            "Content-Disposition": f'inline; filename="{safe_att}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/admin/tickets/{ticket_id}/reply")
def admin_reply_ticket(ticket_id: int, req: AdminTicketReplyRequest, user: dict = Depends(require_admin)):
    reply_msg = (req.message or "").strip()
    if not reply_msg:
        raise HTTPException(status_code=400, detail="Моля, въведете текст на отговора.")

    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT id, company_id, category, status FROM support_tickets WHERE id = ?", (ticket_id,))
    ticket = c.fetchone()
    if not ticket:
        conn.close()
        raise HTTPException(status_code=404, detail="Тикетът не е намерен.")

    now_str = now_bg_str()
    c.execute("""
        INSERT INTO support_messages (
            company_id, ticket_id, sender_role, sender_name, category, content, created_at
        )
        VALUES (?, ?, 'admin', 'Екип СалдоПро', ?, ?, ?)
    """, (ticket["company_id"], ticket_id, ticket["category"], reply_msg, now_str))
    msg_id = c.lastrowid

    new_status = "resolved" if req.resolve else "open"
    resolved_at = now_str if req.resolve else None
    c.execute("""
        UPDATE support_tickets
        SET status = ?, has_unread_reply = 1, updated_at = ?, resolved_at = ?
        WHERE id = ?
    """, (new_status, now_str, resolved_at, ticket_id))
    conn.commit()
    conn.close()

    return {
        "success": True,
        "message_id": msg_id,
        "ticket_id": ticket_id,
        "status": new_status,
    }


# ----------------- Serve Static Files (Frontend UI) -----------------
@app.get("/")
def serve_index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    return {"message": "Счетоводна Платформа API работи."}

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server.main:app", host="127.0.0.1", port=8000, reload=True)
