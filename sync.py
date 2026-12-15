r"""
Изрядно — Синхронизация между живия сървър (izriadno.com) и локалните папки:
  - za obrabotka\   (свалени пратки с фактури + manifest.json паспорт)
  - gotovi\         (обработени Microinvest .xls файлове + manifest.json)
  - arhiv\          (вече върнати и приключени пратки)

Употреба:
  python sync.py pull            # Сваля всички нови (submitted) пратки от izriadno.com
  python sync.py push            # Качва готовите .xls файлове от gotovi\ обратно (с тройна проверка!)
  python sync.py status          # Показва списък с пратките на сървъра
"""
import argparse
import io
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
import uuid
import zipfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIR_INBOX = os.path.join(BASE_DIR, "za obrabotka")
DIR_READY = os.path.join(BASE_DIR, "gotovi")
DIR_ARCHIVE = os.path.join(BASE_DIR, "arhiv")

DEFAULT_SERVER = "https://izriadno-fakturi.onrender.com"
ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "izriadno-admin-sync-8027-key")

def admin_headers(extra: dict = None) -> dict:
    h = {"X-Admin-Key": ADMIN_API_KEY}
    if extra:
        h.update(extra)
    return h

TRANSLIT = {
    'а':'a','б':'b','в':'v','г':'g','д':'d','е':'e','ж':'zh','з':'z','и':'i','й':'y',
    'к':'k','л':'l','м':'m','н':'n','о':'o','п':'p','р':'r','с':'s','т':'t','у':'u',
    'ф':'f','х':'h','ц':'ts','ч':'ch','ш':'sh','щ':'sht','ъ':'a','ь':'','ю':'yu','я':'ya'
}

def safe_slug(text: str, max_len: int = 36) -> str:
    s = (text or "").strip().lower()
    out = "".join(TRANSLIT.get(ch, ch) for ch in s)
    out = re.sub(r"[^a-z0-9]+", "_", out).strip("_")
    return (out[:max_len] or "item")

def ensure_dirs():
    for d in (DIR_INBOX, DIR_READY, DIR_ARCHIVE):
        os.makedirs(d, exist_ok=True)

def build_relative_path(manifest: dict) -> str:
    acc = safe_slug(manifest.get("accountant_username") or manifest.get("accountant_name") or "kantora")
    comp = f"{manifest['uic']}_{safe_slug(manifest['company_name'])}"
    loc = f"{safe_slug(manifest.get('location_code') or 'o1').upper()}_{safe_slug(manifest['location_name'])}"
    pkg = f"{manifest['year']}-{int(manifest['month']):02d}__PRATKA-{manifest['package_number']}__PKG-{manifest['package_id']}"
    return os.path.join(acc, comp, loc, pkg)

def cmd_status(server: str):
    url = f"{server.rstrip('/')}/api/admin/packages"
    req = urllib.request.Request(url, headers=admin_headers())
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    pkgs = data.get("packages", [])
    if not pkgs:
        print("Няма пратки на сървъра.")
        return
    for p in pkgs:
        print(
            f"[PKG-{p['id']}] {p['status'].upper():10s} | "
            f"{p['accountant_username']} / {p['company_uic']} {p['company_name']} / "
            f"{p['location_code']} {p['location_name']} | "
            f"{p['year']}-{int(p['month']):02d} Пратка №{p['package_number']} ({p['doc_count']} ф-ри)"
        )

def cmd_pull(server: str):
    ensure_dirs()
    url = f"{server.rstrip('/')}/api/admin/packages?status=submitted"
    req = urllib.request.Request(url, headers=admin_headers())
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    pkgs = data.get("packages", [])
    if not pkgs:
        print("Няма нови пратки за сваляне.")
        return

    for p in pkgs:
        pkg_id = p["id"]
        zip_url = f"{server.rstrip('/')}/api/admin/packages/{pkg_id}/download-zip"
        print(f"Сваляне на Пратка №{p['package_number']} (PKG-{pkg_id}): {p['company_name']} (ЕИК {p['company_uic']}) — {p['location_name']}...")
        zip_req = urllib.request.Request(zip_url, headers=admin_headers())
        with urllib.request.urlopen(zip_req, timeout=60) as r:
            zip_bytes = r.read()

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            rel_path = build_relative_path(manifest)
            inbox_dir = os.path.join(DIR_INBOX, rel_path)
            ready_dir = os.path.join(DIR_READY, rel_path)
            os.makedirs(inbox_dir, exist_ok=True)
            os.makedirs(ready_dir, exist_ok=True)
            zf.extractall(inbox_dir)
            # Copy manifest.json passport into gotovi\ folder as well for guaranteed routing
            with open(os.path.join(ready_dir, "manifest.json"), "w", encoding="utf-8") as mf:
                json.dump(manifest, mf, ensure_ascii=False, indent=2)

        print(f"  -> Записана в: {inbox_dir}")
        print(f"  -> Папка за готов .xls: {ready_dir}")

def encode_multipart(fields: dict, file_field: str, filename: str, file_bytes: bytes):
    boundary = f"----IzriadnoBoundary{uuid.uuid4().hex}"
    body = io.BytesIO()
    for k, v in fields.items():
        if v is None:
            continue
        body.write(f"--{boundary}\r\n".encode("utf-8"))
        body.write(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        body.write(f"{v}\r\n".encode("utf-8"))

    body.write(f"--{boundary}\r\n".encode("utf-8"))
    body.write(f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode("utf-8"))
    body.write(b"Content-Type: application/vnd.ms-excel\r\n\r\n")
    body.write(file_bytes)
    body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, body.getvalue()

def cmd_push(server: str):
    ensure_dirs()
    uploaded_any = False

    for root, _, files in os.walk(DIR_READY):
        if "manifest.json" not in files:
            continue
        if ".uploaded" in files:
            continue

        result_files = [
            f for f in files
            if f.lower().endswith((".xls", ".xlsx", ".csv", ".jpg", ".jpeg", ".png", ".pdf", ".html", ".txt"))
            and f != "manifest.json"
        ]
        if not result_files:
            continue

        with open(os.path.join(root, "manifest.json"), "r", encoding="utf-8") as mf:
            manifest = json.load(mf)

        pkg_id = manifest["package_id"]
        uic = str(manifest["uic"])
        company_id = manifest["company_id"]
        location_id = manifest["location_id"]
        doc_count = manifest.get("doc_count", 0)

        all_ok = True
        # Load company chart of accounts if present for mandatory Pre-Upload XLS audit
        coa = None
        rel_path_check = os.path.relpath(root, DIR_READY)
        coa_path = os.path.join(DIR_INBOX, rel_path_check, "smetkoplan.json")
        if os.path.exists(coa_path):
            try:
                with open(coa_path, "r", encoding="utf-8") as cf:
                    coa = json.load(cf)
            except Exception:
                coa = None

        for fname in result_files:
            fpath = os.path.join(root, fname)
            low = fname.lower()
            if "doklad" in low or "kontrol" in low or "report" in low or low.endswith((".html", ".txt")):
                file_type = "control_report"
            elif "z_otchet" in low or "z-otchet" in low or "zreport" in low or low.endswith((".jpg", ".jpeg", ".png")):
                file_type = "z_report"
            elif "bank" in low:
                file_type = "bank_xls"
            elif "prodajb" in low or "sale" in low:
                file_type = "sale_xls"
            else:
                file_type = "purchase_xls"

            # Mandatory Pre-Upload Audit for EVERY Microinvest .xls file (purchases, sales, bank)!
            if low.endswith(".xls"):
                import engine
                audit = engine.audit_microinvest_xls(fpath, chart_of_accounts=coa, file_type=file_type)
                for w in audit.get("warnings", [])[:10]:
                    print(f"[AUDIT WARNING] {fname}: {w}")
                if not audit["ok"]:
                    print(f"[BLOCKED BY AUDIT] {fname} ({file_type}) НЕ е качен заради грешки:")
                    for err in audit["errors"][:15]:
                        print(f"   - {err}")
                    all_ok = False
                    continue

            with open(fpath, "rb") as fp:
                file_bytes = fp.read()
            fields = {
                "file_type": file_type,
                "doc_count": doc_count,
                "expected_uic": uic,
                "expected_company_id": company_id,
                "expected_location_id": location_id,
            }
            boundary, payload = encode_multipart(fields, "file", fname, file_bytes)
            url = f"{server.rstrip('/')}/api/admin/packages/{pkg_id}/upload-result"
            req = urllib.request.Request(
                url,
                data=payload,
                headers=admin_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    resp = json.loads(r.read().decode("utf-8"))
                    print(f"[OK] {resp.get('message')}")
                    uploaded_any = True
            except urllib.error.HTTPError as e:
                print(f"[BLOCKED/ERROR] PKG-{pkg_id} ({fname}): HTTP {e.code} {e.read().decode('utf-8')}")
                all_ok = False

        if all_ok:
            # Mark as uploaded and move source folder from za obrabotka\ to arhiv\
            with open(os.path.join(root, ".uploaded"), "w", encoding="utf-8") as uf:
                uf.write("uploaded\n")
            rel_path = os.path.relpath(root, DIR_READY)
            src_inbox = os.path.join(DIR_INBOX, rel_path)
            dst_archive = os.path.join(DIR_ARCHIVE, rel_path)
            if os.path.exists(src_inbox):
                os.makedirs(os.path.dirname(dst_archive), exist_ok=True)
                if os.path.exists(dst_archive):
                    shutil.rmtree(dst_archive)
                shutil.move(src_inbox, dst_archive)
                print(f"  -> Преместено в архив: {dst_archive}")

    if not uploaded_any:
        print("Няма нови готови .xls файлове за качване в папка gotovi\\.")

def archive_document(server: str, doc_id: int, partner: str, doc_num: str, date_str: str, amount: float = None, page_num: int = None, doc_category: str = None, accounting_period: str = None) -> dict:
    """Преименува обработената фактура и я премества от общата папка в Дигиталния Архив на фирмата."""
    url = f"{server.rstrip('/')}/api/admin/documents/{doc_id}/archive"
    body = json.dumps({
        "detected_partner": partner,
        "detected_invoice_num": doc_num,
        "detected_date": date_str,
        "detected_amount": amount,
        "page_num": page_num,
        "doc_category": doc_category,
        "accounting_period": accounting_period,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers=admin_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))

def cmd_pull_daily(server: str):
    """Автоматично събира ВСИЧКИ нови снимки от края на деня (без счетоводителят да е цъкал Изпрати) и ги сваля."""
    url = f"{server.rstrip('/')}/api/admin/daily-pull"
    req = urllib.request.Request(url, data=b"", headers=admin_headers(), method="POST")
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(r.read().decode("utf-8"))
    print(data.get("message", "Дневното събиране приключи."))
    cmd_pull(server)


def cmd_tickets(server: str, status_filter: str = "open"):
    """Показва отворените (или всички) заявки от Помощник в СалдоПро."""
    url = f"{server.rstrip('/')}/api/admin/tickets?status_filter={status_filter}"
    req = urllib.request.Request(url, headers=admin_headers())
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    tickets = data.get("tickets", [])
    if not tickets:
        print("Няма отворени заявки от счетоводители.")
        return
    for t in tickets:
        att = f" [📎 {t['attachment_count']} сн.]" if t.get("attachment_count") else ""
        print(
            f"[TICKET #{t['id']}] {t['status'].upper():8s} | {t['company_name']} (ЕИК {t['company_uic']}) | "
            f"{t.get('category_label', t['category'])}{att}\n"
            f"   От: {t.get('accountant_name') or t.get('accountant_username') or '-'} ({t.get('accounting_software') or '-'})\n"
            f"   Резюме: {t.get('summary') or ''}\n"
            f"   Обновен: {t.get('updated_at')}"
        )


def cmd_ticket_view(server: str, ticket_id: int):
    """Показва пълния разговор за тикет и сваля прикачените скрийншоти в za obrabotka\\_tickets\\."""
    url = f"{server.rstrip('/')}/api/admin/tickets/{ticket_id}"
    req = urllib.request.Request(url, headers=admin_headers())
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    t = data["ticket"]
    print(f"=== TICKET #{t['id']} ({t['status'].upper()}) ===")
    print(f"Фирма: {t['company_name']} (ЕИК {t['company_uic']}) | Програма: {t.get('accounting_software') or '-'}")
    print(f"Тема: {t.get('category_label', t['category'])} | Обновен: {t.get('updated_at')}")
    print("-" * 60)
    tickets_dir = os.path.join(DIR_INBOX, "_tickets")
    for m in data.get("messages", []):
        role_tag = {"accountant": "СЧЕТОВОДИТЕЛ", "assistant": "ПОМОЩНИК", "admin": "ЕКИП"}.get(m["sender_role"], m["sender_role"])
        print(f"[{m['created_at']}] {role_tag} ({m.get('sender_name') or ''}):")
        print(f"  {m['content']}")
        if m.get("has_attachment"):
            os.makedirs(tickets_dir, exist_ok=True)
            att_url = f"{server.rstrip('/')}/api/admin/tickets/{ticket_id}/attachments/{m['id']}"
            att_req = urllib.request.Request(att_url, headers=admin_headers())
            with urllib.request.urlopen(att_req, timeout=30) as ar:
                att_bytes = ar.read()
            raw_att = os.path.basename(str(m.get("attachment_name") or "screenshot.png").replace("\\", "/"))
            safe_att = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_att).strip(" .") or "screenshot.png"
            out_path = os.path.join(tickets_dir, f"ticket_{ticket_id}_msg_{m['id']}_{safe_att}")
            with open(out_path, "wb") as fp:
                fp.write(att_bytes)
            print(f"  📎 Скрийншот свален в: {out_path}")


def cmd_ticket_reply(server: str, ticket_id: int, message: str, resolve: bool = True):
    """Изпраща отговор директно в чата на фирмата и маркира тикета като решен."""
    url = f"{server.rstrip('/')}/api/admin/tickets/{ticket_id}/reply"
    body = json.dumps({"message": message, "resolve": resolve}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers=admin_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    print(f"✅ Отговорът по Ticket #{ticket_id} е изпратен (статус: {data.get('status')}).")


def main():
    parser = argparse.ArgumentParser(description="Синхронизация на СалдоПро с локалните папки")
    parser.add_argument(
        "action",
        choices=["pull", "pull-daily", "push", "status", "close-month", "tickets", "ticket-view", "ticket-reply"],
        help="Действие",
    )
    parser.add_argument("arg1", nargs="?", help="Период YYYY-MM (за close-month) или Ticket ID (за ticket-view/ticket-reply)")
    parser.add_argument("arg2", nargs="?", help="Текст на отговора (за ticket-reply)")
    parser.add_argument("--all", action="store_true", help="Показва и решените тикети (за tickets)")
    parser.add_argument("--keep-open", action="store_true", help="Оставя тикета отворен след отговор (за ticket-reply)")
    parser.add_argument("--server", default=DEFAULT_SERVER, help="Адрес на сървъра")
    args = parser.parse_args()

    if args.action == "status":
        cmd_status(args.server)
    elif args.action == "pull":
        cmd_pull(args.server)
    elif args.action == "pull-daily":
        cmd_pull_daily(args.server)
    elif args.action == "push":
        cmd_push(args.server)
    elif args.action == "close-month":
        if not args.arg1 or "-" not in args.arg1:
            print("Моля, посочете период във формат YYYY-MM, напр.: python sync.py close-month 2026-11")
            sys.exit(1)
        y_str, m_str = args.arg1.split("-", 1)
        import ledger
        ledger.close_month_all(int(y_str), int(m_str), args.server)
    elif args.action == "tickets":
        cmd_tickets(args.server, "all" if args.all else "open")
    elif args.action == "ticket-view":
        if not args.arg1 or not args.arg1.isdigit():
            print("Употреба: python sync.py ticket-view <TICKET_ID>")
            sys.exit(1)
        cmd_ticket_view(args.server, int(args.arg1))
    elif args.action == "ticket-reply":
        if not args.arg1 or not args.arg1.isdigit() or not args.arg2:
            print('Употреба: python sync.py ticket-reply <TICKET_ID> "Текст на отговора"')
            sys.exit(1)
        cmd_ticket_reply(args.server, int(args.arg1), args.arg2, resolve=not args.keep_open)

if __name__ == "__main__":
    main()
