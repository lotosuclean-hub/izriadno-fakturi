"""
Автономен обработчик на фактури чрез Gemini API (резервен режим, когато Antigravity е без лимит).
Работи 100% самостоятелно:
  1. Сваля всички нови снимки от izriadno.com (`sync.cmd_pull_daily`)
  2. Разчита всяка фактура чрез Gemini Vision API (`gemini-2.5-flash`) в структуриран JSON
  3. Прилага счетоводната памет на фирмата (`config/memory_<ЕИК>.json`) и `vat_cutoff_day`
  4. Натрупва без дубликати в отворения месечен регистър (`otvoreni\...`) и обновява `.xls`
  5. Пуска задължителния одит `engine.audit_microinvest_xls()`
  6. Архивира и преименува снимките в Дигиталния Архив на izriadno.com
"""
import argparse
import base64
import datetime
import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import engine
import ledger
import sync


def load_dotenv(env_path: str = None):
    path = env_path or os.path.join(BASE_DIR, ".env")
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and "SLOZHI_TVOYA" not in v:
                os.environ[k] = v


INVOICE_PROMPT = """Ти си експертен български счетоводител. Разчети внимателно тази снимка на български счетоводен документ (фактура или кредитно известие).
Нашата фирма (клиентът на системата) е: {own_name}, ЕИК: {own_uic}.

Върни САМО валиден JSON обект със следните точни полета (без markdown, без обяснения):
{{
  "is_readable": true,
  "is_invoice": true,
  "direction": "purchase" или "sale" ("purchase" ако нашата фирма {own_uic} е ПОЛУЧАТЕЛ, "sale" ако нашата фирма {own_uic} е ДОСТАВЧИК/ИЗДАТЕЛ),
  "doc_type": "Ф-ра" или "КИ" (ако е Кредитно известие) или "ДИ",
  "partner_name": "Точно име на контрагента (НЕ на нашата фирма)",
  "partner_eik": "9 или 13 цифри ЕИК на контрагента (без BG)",
  "partner_vat": "BG + ЕИК ако е регистриран по ДДС, иначе празен низ",
  "partner_iban": "IBAN на доставчика ако се вижда, иначе празен низ",
  "invoice_num": "10-цифрен номер на документа (допълнен с водещи нули отляво ако е по-къс)",
  "date": "DD.MM.YYYY",
  "net_amount": 0.00,
  "vat_amount": 0.00,
  "total_amount": 0.00,
  "payment_method": "cash" или "bank" ("cash" ако пише В брой / Каса / Брой / Карта ПОС, "bank" ако пише По сметка / Банков превод / Банка),
  "category_hint": "stock" или "consumables" или "services" ("stock" за стоки за препродажба, "consumables" за ток/вода/пликове/консумативи, "services" за услуги/наем/поддръжка),
  "notes": "кратка забележка ако има нещо неясно или многостранична фактура без обща сума"
}}

ВАЖНИ ПРАВИЛА:
- При Кредитно известие (КИ), net_amount, vat_amount и total_amount трябва да са ОТРИЦАТЕЛНИ числа (с минус отпред, напр. -17.08).
- Провери математиката: net_amount + vat_amount трябва да е равно на total_amount (с точност до 0.02).
- Ако снимката НЕ е фактура (напр. Z-отчет, касов бон без фактура или е напълно нечетлива), задай "is_invoice": false и обясни в "notes".
"""


def call_gemini_vision(image_path: str, own_name: str, own_uic: str, api_key: str, model: str) -> dict:
    with open(image_path, "rb") as f:
        img_bytes = f.read()
    mime_type = mimetypes.guess_type(image_path)[0] or "image/jpeg"
    b64_img = base64.b64encode(img_bytes).decode("ascii")

    prompt = INVOICE_PROMPT.format(own_name=own_name, own_uic=own_uic)
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime_type, "data": b64_img}},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"Gemini API HTTP {e.code}: {err_body[:400]}")

    candidates = raw.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Празен отговор от Gemini API: {raw}")
    text = candidates[0]["content"]["parts"][0]["text"].strip()
    # Strip optional code fences if model ever wraps JSON
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    return json.loads(text)


def build_microinvest_rows(parsed: dict, manifest: dict, memory: dict, target_period: str) -> tuple:
    """Връща (file_type, doc_category, rows_list) по счетоводната памет на фирмата и обекта."""
    direction = (parsed.get("direction") or "purchase").strip().lower()
    doc_type = (parsed.get("doc_type") or "Ф-ра").strip()
    if doc_type not in ("Ф-ра", "КИ", "ДИ"):
        doc_type = "Ф-ра"

    net = float(parsed.get("net_amount") or 0.0)
    vat = float(parsed.get("vat_amount") or 0.0)
    total = float(parsed.get("total_amount") or round(net + vat, 2))
    if doc_type == "КИ":
        net = -abs(net)
        vat = -abs(vat)
        total = -abs(total)

    pay = (parsed.get("payment_method") or "cash").strip().lower()
    partner_raw = (parsed.get("partner_name") or "Неразпознат").strip()
    eik = re.sub(r"\D", "", str(parsed.get("partner_eik") or ""))
    vat_num = (parsed.get("partner_vat") or (f"BG{eik}" if eik else "")).strip()
    iban = (parsed.get("partner_iban") or "").strip()
    doc_num = re.sub(r"\D", "", str(parsed.get("invoice_num") or "")).zfill(10) if parsed.get("invoice_num") else ""
    date_str = (parsed.get("date") or "").strip()
    loc_name = manifest.get("location_name") or "Обект 1"
    loc_code = (manifest.get("location_code") or "O1").upper()

    # Determine accounts for this location (Druzhba O1 vs Slavyanska O2 vs generic)
    exp_rules = memory.get("expense_rules_by_location", {}).get("O1_druzhba" if loc_code == "O1" else "", {})
    stock_acc = exp_rules.get("stock", {}).get("account") or manifest.get("stock_account") or "304/1/1"
    vat_purch_acc = exp_rules.get("vat_purchase") or ("453/1/2" if loc_code == "O1" and manifest.get("uic") == "131333961" else manifest.get("vat_purchase_account") or "453/1")
    vat_sale_acc = exp_rules.get("vat_sale") or ("453/2/2" if loc_code == "O1" and manifest.get("uic") == "131333961" else "453/2")
    rev_acc = manifest.get("revenue_account") or "702/1/1"
    cash_acc = exp_rules.get("cash_account", {}).get("account") or "509/1"

    export_month_str = f"01.{target_period[5:7]}.{target_period[:4]}"
    rows = []

    if direction == "sale":
        file_type = "sale_xls"
        doc_category = "sale"
        resolved = engine.resolve_partner_accounting(memory, partner_raw, vat_account=vat_sale_acc, fallback_account=rev_acc, side="sale")
        partner = resolved["official_name"]
        cr_acc = resolved["account"] or rev_acc
        is_mat = cr_acc.startswith("304/") or cr_acc == "702/1/1"
        sum_main = f"{net:.2f}(1|{net:.2f});{vat:.2f}" if is_mat else f"{net:.2f};{vat:.2f}"
        rows.append({
            "Сума*": sum_main,
            "Сметки": f"411-{cr_acc};{vat_sale_acc}",
            "Дата": date_str,
            "Партньор": partner,
            "Булстат/ЕИК": eik,
            "ДДС Номер": vat_num,
            "IBAN": iban,
            "Документ": doc_num,
            "Тип": doc_type,
            "Дата на документа": date_str,
            "Основание": resolved.get("reason") or "продажба",
            "Забележка": loc_name,
            "Втора забележка": pay,
            "Вид сделка": "7 - Облагаеми доставки с 20% ДДС",
            "VIES": 1,
            "Месец за експорт": export_month_str,
        })
        if pay == "cash":
            rows.append({
                "Сума*": f"{total:.2f} ({total:.2f}|1|1)",
                "Сметки": f"{cash_acc}-411",
                "Дата": date_str,
                "Партньор": partner,
                "Булстат/ЕИК": eik,
                "ДДС Номер": vat_num,
                "IBAN": iban,
                "Документ": doc_num,
                "Тип": doc_type,
                "Дата на документа": date_str,
                "Основание": "Разплащане по документ",
                "Забележка": loc_name,
                "Втора забележка": "В брой",
                "Вид сделка": "1 - Вътрешен оборот",
                "VIES": 1,
                "Месец за експорт": export_month_str,
            })
        return file_type, doc_category, partner, total, rows

    # Purchase or Credit Note
    file_type = "purchase_xls"
    doc_category = "credit_note" if doc_type == "КИ" else "purchase"
    cat_hint = (parsed.get("category_hint") or "stock").lower()
    fallback_dt = stock_acc
    if cat_hint == "consumables":
        fallback_dt = exp_rules.get("consumables_and_electricity", {}).get("account") or "601/2"
    elif cat_hint == "services":
        fallback_dt = exp_rules.get("services", {}).get("account") or "602/5/2"

    resolved = engine.resolve_partner_accounting(memory, partner_raw, vat_account=vat_purch_acc, fallback_account=fallback_dt, side="purchase")
    partner = resolved["official_name"]
    dt_acc = resolved["account"] or fallback_dt
    reason = "сторно стока" if doc_type == "КИ" else (resolved.get("reason") or "стока")
    is_mat = dt_acc.startswith("304/")
    sum_main = f"{net:.2f}(1|{net:.2f});{vat:.2f}" if is_mat else f"{net:.2f};{vat:.2f}"

    rows.append({
        "Сума*": sum_main,
        "Сметки": f"{dt_acc};{vat_purch_acc}-401",
        "Дата": date_str,
        "Партньор": partner,
        "Булстат/ЕИК": eik,
        "ДДС Номер": vat_num,
        "IBAN": iban,
        "Документ": doc_num,
        "Тип": doc_type,
        "Дата на документа": date_str,
        "Основание": reason,
        "Забележка": loc_name,
        "Втора забележка": pay,
        "Вид сделка": "2 - Получени доставки, ВОП с право на ПДК",
        "VIES": 1,
        "Месец за експорт": export_month_str,
    })
    if pay == "cash":
        rows.append({
            "Сума*": f"{total:.2f} ({total:.2f}|1|1)",
            "Сметки": f"401-{cash_acc}",
            "Дата": date_str,
            "Партньор": partner,
            "Булстат/ЕИК": eik,
            "ДДС Номер": vat_num,
            "IBAN": iban,
            "Документ": doc_num,
            "Тип": doc_type,
            "Дата на документа": date_str,
            "Основание": "Разплащане по документ",
            "Забележка": loc_name,
            "Втора забележка": "В брой",
            "Вид сделка": "1 - Вътрешен оборот",
            "VIES": 1,
            "Месец за експорт": export_month_str,
        })
    return file_type, doc_category, partner, total, rows


def resolve_target_period(date_str: str, manifest: dict, doc_type: str, direction: str) -> str:
    """Прилага правилото vat_cutoff_day на фирмата за закъснели фактури от предходен месец."""
    today = datetime.date.today()
    cur_ym = (today.year, today.month)
    cutoff = max(1, min(14, int(manifest.get("vat_cutoff_day") or 14)))
    dt = engine._parse_bg_date(date_str)
    if not dt:
        y, m = int(manifest.get("year") or today.year), int(manifest.get("month") or today.month)
    else:
        y, m = dt.year, dt.month

    if (y, m) < cur_ym:
        months_diff = (cur_ym[0] - y) * 12 + (cur_ym[1] - m)
        if months_diff > 1 or today.day > cutoff:
            if direction == "sale" or doc_type == "КИ":
                print(f"  [!] ВНИМАНИЕ: {doc_type} ({direction}) от {date_str} след ДДС срок ({cutoff}-то число) -> проверете със счетоводителя!")
            y, m = cur_ym
    return f"{y}-{m:02d}"


def process_package_dir(pkg_dir: str, api_key: str, model: str, server: str):
    manifest_path = os.path.join(pkg_dir, "manifest.json")
    done_marker = os.path.join(pkg_dir, ".processed_gemini")
    if not os.path.exists(manifest_path) or os.path.exists(done_marker):
        return

    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)

    print(f"\n=== Обработка с Gemini ({model}): {manifest['company_name']} — {manifest['location_name']} (PKG-{manifest['package_id']}) ===")
    memory = engine.load_company_memory(str(manifest["uic"]))
    coa_path = os.path.join(pkg_dir, "smetkoplan.json")
    coa = json.load(open(coa_path, "r", encoding="utf-8")) if os.path.exists(coa_path) else None

    docs_meta = manifest.get("documents") or []
    grouped_rows = {}  # (period, file_type) -> list of rows
    to_archive = []
    skipped = []

    for dmeta in docs_meta:
        zip_fn = dmeta.get("zip_filename") or dmeta.get("original_name")
        img_path = os.path.join(pkg_dir, zip_fn)
        if not os.path.exists(img_path):
            continue
        if not zip_fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            print(f"  [Пропуснат не-изображение] {zip_fn}")
            continue

        print(f"  -> Четене на {zip_fn} (doc_id={dmeta['doc_id']})...")
        try:
            parsed = call_gemini_vision(img_path, manifest["company_name"], str(manifest["uic"]), api_key, model)
        except Exception as e:
            print(f"  [ГРЕШКА Gemini] {zip_fn}: {e}")
            skipped.append((zip_fn, str(e)))
            continue

        if not parsed.get("is_invoice", True) or not parsed.get("is_readable", True):
            print(f"  [Пропуснат] {zip_fn}: {parsed.get('notes', 'Не е фактура или е нечетлив')}")
            skipped.append((zip_fn, parsed.get("notes", "Нечетлив")))
            continue

        # Math sanity check
        net = float(parsed.get("net_amount") or 0)
        vat = float(parsed.get("vat_amount") or 0)
        tot = float(parsed.get("total_amount") or 0)
        if abs((net + vat) - tot) > 0.05:
            print(f"  [ВНИМАНИЕ математика] {zip_fn}: {net:.2f} + {vat:.2f} != {tot:.2f} — проверете ръчно!")

        target_period = resolve_target_period(parsed.get("date", ""), manifest, parsed.get("doc_type", "Ф-ра"), parsed.get("direction", "purchase"))
        file_type, doc_category, partner, total_amt, inv_rows = build_microinvest_rows(parsed, manifest, memory, target_period)
        grouped_rows.setdefault((target_period, file_type), []).extend(inv_rows)
        to_archive.append({
            "doc_id": dmeta["doc_id"],
            "partner": partner,
            "doc_num": inv_rows[0]["Документ"],
            "date": parsed.get("date") or "",
            "total": total_amt,
            "doc_category": doc_category,
            "accounting_period": target_period,
        })
        print(f"     OK: {partner} | №{inv_rows[0]['Документ']} | {parsed.get('date')} | {total_amt:.2f} € ({parsed.get('payment_method')}) -> {target_period}")

    # Write into open monthly ledgers (with deduplication + mandatory audit!)
    all_audited_ok = True
    for (period, file_type), new_rows in grouped_rows.items():
        y, m = int(period[:4]), int(period[5:7])
        open_dir = ledger._open_folder_for(manifest, y, m)
        os.makedirs(open_dir, exist_ok=True)
        ledger_file = os.path.join(open_dir, f"ledger_{file_type}.json")
        existing = json.load(open(ledger_file, "r", encoding="utf-8")) if os.path.exists(ledger_file) else []
        existing_keys = {
            (str(r.get("Булстат/ЕИК", "")).strip(), str(r.get("Документ", "")).strip())
            for r in existing if r.get("Булстат/ЕИК") and r.get("Документ")
        }

        added_docs = 0
        seen_in_batch = set()
        for r in new_rows:
            k = (str(r.get("Булстат/ЕИК", "")).strip(), str(r.get("Документ", "")).strip())
            is_cash_row = r.get("Сметки", "").startswith("401-509") or r.get("Сметки", "").endswith("-411")
            if not is_cash_row:
                if k[0] and k[1] and k in existing_keys:
                    print(f"  [ДУБЛИКАТ пропуснат] {r.get('Партньор')} №{k[1]}")
                    seen_in_batch.add(("skip", k))
                    continue
                if k[0] and k[1]:
                    existing_keys.add(k)
                added_docs += 1
            else:
                if ("skip", k) in seen_in_batch:
                    continue
            existing.append(r)

        json.dump(existing, open(ledger_file, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        m_copy = dict(manifest)
        m_copy["year"], m_copy["month"] = y, m
        json.dump(m_copy, open(os.path.join(open_dir, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)

        type_prefix = "Prodajbi" if file_type == "sale_xls" else "Pokupki"
        out_xls = os.path.join(open_dir, f"OPEN_{type_prefix}_{manifest['uic']}_{manifest['location_code']}_{period}.xls")
        engine.save_as_model_xls(existing, out_xls, export_period=period)

        aud = engine.audit_microinvest_xls(out_xls, chart_of_accounts=coa, file_type=file_type, expected_period=period)
        for w in aud.get("warnings", []):
            print(f"  [ОДИТ ПРЕДУПРЕЖДЕНИЕ] {w}")
        if not aud["ok"]:
            print(f"  [ОДИТ ГРЕШКА] {out_xls}:")
            for err in aud["errors"]:
                print(f"    - {err}")
            all_audited_ok = False
        else:
            print(f"  [ОДИТ OK] {out_xls} (+{added_docs} нови фактури, общо {len(existing)} реда, 0 грешки)")

    # Archive successfully processed images on izriadno.com
    for item in to_archive:
        try:
            resp = sync.archive_document(
                server, item["doc_id"], item["partner"], item["doc_num"],
                item["date"], item["total"], doc_category=item["doc_category"],
                accounting_period=item.get("accounting_period")
            )
            print(f"  [АРХИВИРАН] {resp.get('archived_name')}")
        except Exception as e:
            print(f"  [Грешка при архивиране doc {item['doc_id']}] {e}")

    if all_audited_ok and not skipped:
        with open(done_marker, "w", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat() + "\n")
    elif skipped:
        print(f"  [!] Има {len(skipped)} пропуснати/нечетливи файла — виж по-горе.")


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Автономна обработка на фактури с Gemini API")
    parser.add_argument("--no-pull", action="store_true", help="Не сваля нови пратки, обработва само наличните в za obrabotka\\")
    parser.add_argument("--server", default=sync.DEFAULT_SERVER, help="Адрес на сървъра")
    parser.add_argument("--model", default=os.environ.get("GEMINI_MODEL", "gemini-flash-latest"), help="Gemini модел")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or "SLOZHI_TVOYA" in api_key:
        print("===============================================================")
        print("ЛИПСВА GEMINI_API_KEY!")
        print("1. Отворете файла `.env` в папка d:\\obrabotka fakturi\\")
        print("   (или копирайте `.env.example` като `.env`).")
        print("2. Поставете вашия ключ от https://aistudio.google.com/apikey:")
        print("   GEMINI_API_KEY=AIzaSy...")
        print("===============================================================")
        sys.exit(1)

    if not args.no_pull:
        print("1. Сваляне на нови снимки от izriadno.com...")
        try:
            sync.cmd_pull_daily(args.server)
        except Exception as e:
            print(f"[Грешка при pull-daily] {e}")

    inbox = sync.DIR_INBOX
    found = 0
    for root, _, files in os.walk(inbox):
        if "manifest.json" in files and ".processed_gemini" not in files:
            # Skip already processed old packages if all docs are archived
            found += 1
            process_package_dir(root, api_key, args.model, args.server)

    if found == 0:
        print("Няма нови необработени пратки в za obrabotka\\.")
    print("\nГотово!")


if __name__ == "__main__":
    main()
