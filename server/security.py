"""
Изрядно — Сървърна сигурност (HMAC-SHA256 подписани HttpOnly сесии + Admin API ключ + изолация по кантори и фирми).
"""
import base64
import hashlib
import hmac
import json
import os
import time
from fastapi import HTTPException, Request, Response

COOKIE_NAME = "izriadno_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days


def _get_session_secret() -> bytes:
    secret = os.environ.get("SESSION_SECRET", "").strip()
    if not secret:
        # Fallback derived from DATABASE_URL or built-in secret (recommend setting SESSION_SECRET in Render Env)
        seed = os.environ.get("DATABASE_URL", "izriadno-2026-default-session-key-change-in-render")
        secret = hashlib.sha256(f"izriadno_sess::{seed}".encode("utf-8")).hexdigest()
    return secret.encode("utf-8")


def get_admin_api_key() -> str:
    key = os.environ.get("ADMIN_API_KEY", "").strip()
    if not key:
        key = "izriadno-admin-sync-8027-key"
    return key


def create_session_token(user_dict: dict) -> str:
    payload = {
        "id": user_dict.get("id"),
        "username": user_dict.get("username"),
        "role": user_dict.get("role"),
        "full_name": user_dict.get("full_name"),
        "company_id": user_dict.get("company_id"),
        "company_name": user_dict.get("company_name"),
        "location_id": user_dict.get("location_id"),
        "location_name": user_dict.get("location_name"),
        "pin_sig": user_dict.get("pin_sig"),
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(_get_session_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_token(token: str):
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(_get_session_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def set_session_cookie(response: Response, user_dict: dict, request: Request = None):
    token = create_session_token(user_dict)
    is_https = False
    if request is not None:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        is_https = (proto == "https")
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def clear_session_cookie(response: Response, request: Request = None):
    is_https = False
    if request is not None:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        is_https = (proto == "https")
    response.set_cookie(
        key=COOKIE_NAME,
        value="",
        max_age=0,
        expires=0,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


# In-memory sliding-window rate limiter (protects /api/auth/login and /api/auth/pin-login from brute-force)
_RATE_BUCKETS = {}


def check_rate_limit(key: str, max_attempts: int = 12, window_seconds: int = 300, detail_msg: str = None):
    now = time.time()
    bucket = [t for t in _RATE_BUCKETS.get(key, []) if now - t < window_seconds]
    if len(bucket) >= max_attempts:
        raise HTTPException(
            status_code=429,
            detail=detail_msg or "Твърде много опити за вход. Моля, изчакайте 5 минути и опитайте отново.",
        )
    bucket.append(now)
    _RATE_BUCKETS[key] = bucket


def get_current_user_optional(request: Request):
    # 1. Check X-Admin-Key header (for sync.py / ledger.py CLI automation)
    admin_hdr = request.headers.get("x-admin-key", "").strip()
    if admin_hdr and hmac.compare_digest(admin_hdr, get_admin_api_key()):
        return {
            "id": 1,
            "username": "admin_cli",
            "role": "admin",
            "full_name": "Администратор (Sync)",
            "company_id": None,
            "location_id": None,
        }

    # 2. Check signed HttpOnly cookie
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    return verify_session_token(token)


def require_user(request: Request) -> dict:
    user = get_current_user_optional(request)
    if not user:
        raise HTTPException(status_code=401, detail="Изисква се вход в системата (невалидна или изтекла сесия).")
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Достъпът е разрешен само за Главен Администратор.")
    return user


def verify_company_access(user: dict, company_id: int, conn):
    """Гарантира, че Счетоводител А или Служител на Фирма А НИКОГА не може да достъпи Фирма Б."""
    def _deny(code: int, msg: str):
        try:
            conn.close()
        except Exception:
            pass
        raise HTTPException(status_code=code, detail=msg)

    role = user.get("role")
    if role == "admin":
        return True
    if role == "employee":
        if int(user.get("company_id") or 0) != int(company_id):
            _deny(403, "Нямате достъп до тази фирма.")
        return True
    if role == "accountant":
        c = conn.cursor()
        c.execute("SELECT accountant_user_id FROM companies WHERE id = ?", (company_id,))
        row = c.fetchone()
        if not row:
            _deny(404, "Фирмата не е намерена.")
        owner_id = row["accountant_user_id"]
        if owner_id is None or int(owner_id) != int(user.get("id") or 0):
            _deny(403, "Нямате достъп до фирма на друга счетоводна кантора.")
        return True
    _deny(403, "Неоторизиран достъп.")


def verify_location_access(user: dict, company_id: int, location_id: int, conn):
    verify_company_access(user, company_id, conn)
    c = conn.cursor()
    c.execute("SELECT id FROM locations WHERE id = ? AND company_id = ?", (location_id, company_id))
    if not c.fetchone():
        try:
            conn.close()
        except Exception:
            pass
        raise HTTPException(status_code=404, detail="Обектът не принадлежи към тази фирма.")
    if user.get("role") == "employee":
        if int(user.get("location_id") or 0) != int(location_id):
            try:
                conn.close()
            except Exception:
                pass
            raise HTTPException(status_code=403, detail="Нямате достъп до друг обект.")
    return True
