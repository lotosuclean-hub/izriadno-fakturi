r"""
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
import shutil
import sys
import time
import urllib.error
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import engine
import jev_advisor
import ledger
import sync


def _atomic_write_json(path: str, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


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
- Текущата година е 2026 г. — двуцифрени години като 07/12/26 или 07.12.26 ОЗНАЧАВАТ 07.12.2026 (НИКОГА не ги променяй на 2024!).
- При Кредитно известие (КИ), net_amount, vat_amount и total_amount трябва да са ОТРИЦАТЕЛНИ числа (с минус отпред, напр. -17.08).
- Провери математиката: net_amount + vat_amount трябва да е равно на total_amount (с точност до 0.02).
- Ако снимката НЕ е фактура (напр. Z-отчет, касов бон без фактура или е напълно нечетлива), задай "is_invoice": false и обясни в "notes".
"""


def call_gemini_vision(image_path: str, own_name: str, own_uic: str, api_key: str, model: str, extra_audit_hint: str = "") -> dict:
    with open(image_path, "rb") as f:
        img_bytes = f.read()
    mime_type = mimetypes.guess_type(image_path)[0] or "image/jpeg"
    b64_img = base64.b64encode(img_bytes).decode("ascii")

    prompt = INVOICE_PROMPT.format(own_name=own_name, own_uic=own_uic)
    if extra_audit_hint:
        prompt += "\n\n" + extra_audit_hint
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
    last_err = None
    raw = None
    for attempt in range(3):
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            last_err = RuntimeError(f"Gemini API HTTP {e.code}: {err_body[:400]}")
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise last_err
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise last_err

    candidates = (raw or {}).get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Празен отговор от Gemini API: {raw}")
    text = candidates[0]["content"]["parts"][0]["text"].strip()
    # Strip optional code fences if model ever wraps JSON
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    parsed = json.loads(text)
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Gemini върна невалиден JSON тип ({type(parsed).__name__})")
    return parsed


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
    # NEVER fabricate BG{eik} when supplier is not VAT-registered (vat == 0 and partner_vat empty)!
    raw_vat_num = (parsed.get("partner_vat") or "").strip()
    vat_num = raw_vat_num if raw_vat_num else (f"BG{eik}" if (eik and abs(vat) >= 0.005) else "")
    iban = (parsed.get("partner_iban") or "").strip()
    doc_num = re.sub(r"\D", "", str(parsed.get("invoice_num") or "")).zfill(10) if parsed.get("invoice_num") else ""
    date_str = (parsed.get("date") or "").strip()
    loc_name = manifest.get("location_name") or "Обект 1"
    loc_code = (manifest.get("location_code") or "O1").upper()

    # Determine accounts for this location dynamically (supports O1 Druzhba, O2 Slavyanska, and any other company)
    loc_rules_map = memory.get("expense_rules_by_location", {})
    exp_rules = {}
    for rk, rv in loc_rules_map.items():
        if rk.upper().startswith(loc_code + "_") or rk.upper() == loc_code:
            exp_rules = rv
            break

    stock_acc = exp_rules.get("stock", {}).get("account") or manifest.get("stock_account") or "304/1/1"
    vat_purch_acc = exp_rules.get("vat_purchase") or manifest.get("vat_purchase_account") or ("453/1/2" if loc_code == "O1" and manifest.get("uic") == "131333961" else "453/1")
    vat_sale_acc = exp_rules.get("vat_sale") or ("453/2/2" if loc_code == "O1" and manifest.get("uic") == "131333961" else ("453/2/1" if loc_code == "O2" and manifest.get("uic") == "131333961" else "453/2"))
    rev_acc = manifest.get("revenue_account") or "702/1/1"
    cash_acc = exp_rules.get("cash_account", {}).get("account") or ("509/1" if manifest.get("uic") == "131333961" else "501")
    cash_is_currency = cash_acc.startswith("509/")
    cash_sum_str = f"{total:.2f} ({total:.2f}|1|1)" if cash_is_currency else f"{total:.2f}"
    has_vat = abs(vat) >= 0.005

    export_month_str = f"01.{target_period[5:7]}.{target_period[:4]}"
    rows = []

    if direction == "sale":
        file_type = "sale_xls"
        doc_category = "credit_note" if doc_type == "КИ" else "sale"
        resolved = engine.resolve_partner_accounting(memory, partner_raw, vat_account=vat_sale_acc, fallback_account=rev_acc, side="sale")
        partner = resolved["official_name"]
        cr_acc = resolved["account"] or rev_acc
        is_mat = cr_acc.startswith("304/") or cr_acc == "702/1/1"
        if has_vat:
            sum_main = f"{net:.2f}(1|{net:.2f});{vat:.2f}" if is_mat else f"{net:.2f};{vat:.2f}"
            acc_main = f"411-{cr_acc};{vat_sale_acc}"
            deal_main = "7 - Облагаеми доставки с 20% ДДС"
        else:
            sum_main = f"{total:.2f}(1|{total:.2f})" if is_mat else f"{total:.2f}"
            acc_main = f"411-{cr_acc}"
            deal_main = "1 - Вътрешен оборот"
        rows.append({
            "Сума*": sum_main,
            "Сметки": acc_main,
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
            "Вид сделка": deal_main,
            "VIES": 1,
            "Месец за експорт": export_month_str,
        })
        if pay == "cash":
            rows.append({
                "Сума*": cash_sum_str,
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
        fallback_dt = exp_rules.get("consumables_and_electricity", {}).get("account") or ("601/1" if loc_code == "O2" else "601/2")
    elif cat_hint == "services":
        fallback_dt = exp_rules.get("services", {}).get("account") or ("602/5/1" if loc_code == "O2" else "602/5/2")

    resolved = engine.resolve_partner_accounting(memory, partner_raw, vat_account=vat_purch_acc, fallback_account=fallback_dt, side="purchase")
    partner = resolved["official_name"]
    dt_acc = resolved["account"] or fallback_dt
    reason = "сторно стока" if doc_type == "КИ" else (resolved.get("reason") or "стока")
    is_mat = dt_acc.startswith("304/")
    if has_vat:
        sum_main = f"{net:.2f}(1|{net:.2f});{vat:.2f}" if is_mat else f"{net:.2f};{vat:.2f}"
        acc_main = f"{dt_acc};{vat_purch_acc}-401"
        deal_main = "2 - Получени доставки, ВОП с право на ПДК"
    else:
        sum_main = f"{total:.2f}(1|{total:.2f})" if is_mat else f"{total:.2f}"
        acc_main = f"{dt_acc}-401"
        deal_main = "1 - Вътрешен оборот"

    rows.append({
        "Сума*": sum_main,
        "Сметки": acc_main,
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
        "Вид сделка": deal_main,
        "VIES": 1,
        "Месец за експорт": export_month_str,
    })
    if pay == "cash":
        rows.append({
            "Сума*": cash_sum_str,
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
                print(f"  [!] ВНИМАНИЕ: {doc_type} ({direction}) от {date_str} след ДДС срок ({cutoff}-то число) -> остава в {y}-{m:02d} за решение от счетоводителя!")
            else:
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
    if coa and not memory.get("expense_rules_by_location"):
        memory = engine.auto_bootstrap_memory_from_coa(str(manifest["uic"]), manifest["company_name"], coa)
        if memory.get("inferred_accounts"):
            print(f"  [AUTO-COA] Създаден автоматичен счетоводен профил от ОВ/Сметкоплан: {memory['inferred_accounts']}")
    pr_path = os.path.join(pkg_dir, "partner_rules.json")
    if os.path.exists(pr_path):
        try:
            learned_pr = json.load(open(pr_path, "r", encoding="utf-8"))
            memory = engine.merge_learned_partners_into_memory(str(manifest["uic"]), manifest["company_name"], learned_pr, coa=coa)
            print(f"  [AUTO-PARTNERS] Синхронизирани обучени контрагенти ({len(memory.get('suppliers') or {})} доставчици, {len(memory.get('clients') or {})} клиенти)")
        except Exception as pe:
            print(f"  [!] Предупреждение при partner_rules.json: {pe}")

    docs_meta = manifest.get("documents") or []
    grouped_rows = {}  # (period, file_type) -> list of rows
    to_archive = []
    skipped = []

    for dmeta in docs_meta:
        zip_fn = dmeta.get("zip_filename") or dmeta.get("original_name")
        img_path = os.path.join(pkg_dir, zip_fn)
        if not os.path.exists(img_path):
            continue
        if not zip_fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".pdf")):
            print(f"  [Пропуснат неподдържан формат] {zip_fn}")
            skipped.append((zip_fn, "Неподдържан файлов формат"))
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

        # === СЧЕТОВОДЕН AUTO-AUDITOR (Слой 1: Твърди правила + Слой 2: Автоматичен 2-ри поглед) ===
        audit = engine.audit_parsed_invoice(parsed, own_uic=str(manifest["uic"]))
        if not audit["ok"]:
            print(f"  [AUTO-AUDITOR Слой 1] {zip_fn}: {' | '.join(audit['errors'])}")
            print(f"  -> Пускам Слой 2 (автоматична втора проверка върху снимката за полета: {', '.join(audit['recheck_fields'])})...")
            recheck_hint = (
                "ВНИМАНИЕ — ВТОРА ОДИТОРСКА ПРОВЕРКА! При първото разчитане бяха открити следните критични проблеми:\n"
                + "\n".join(f"- {err}" for err in audit["errors"])
                + f"\nПървоначално прочетен JSON: {json.dumps(parsed, ensure_ascii=False)}\n"
                + "Погледни снимката ИЗКЛЮЧИТЕЛНО внимателно (особено годината на датата, цифрите на ЕИК и сумите ДО/ДДС/Общо) "
                + "и върни коригирания JSON!"
            )
            try:
                parsed2 = call_gemini_vision(img_path, manifest["company_name"], str(manifest["uic"]), api_key, model, extra_audit_hint=recheck_hint)
                audit2 = engine.audit_parsed_invoice(parsed2, own_uic=str(manifest["uic"]))
                if audit2["ok"]:
                    print(f"  [AUTO-AUDITOR Слой 2 ПОПРАВИ] {zip_fn}: Дата={parsed2.get('date')}, ЕИК={parsed2.get('partner_eik')}, Общо={parsed2.get('total_amount')}")
                    parsed = parsed2
                    audit = audit2
                else:
                    reason = " | ".join(audit2["errors"])
                    print(f"  [AUTO-AUDITOR БЛОКИРА] {zip_fn}: Остават грешки след 2-ра проверка -> {reason}")
                    skipped.append((zip_fn, f"AUTO-AUDITOR БЛОКИРА: {reason}"))
                    review_path = os.path.join(pkg_dir, "audit_review_needed.json")
                    review_items = json.load(open(review_path, "r", encoding="utf-8")) if os.path.exists(review_path) else []
                    review_items.append({
                        "doc_id": dmeta["doc_id"],
                        "filename": zip_fn,
                        "errors": audit2["errors"],
                        "warnings": audit2["warnings"],
                        "parsed": parsed2,
                    })
                    with open(review_path, "w", encoding="utf-8") as rf:
                        json.dump(review_items, rf, ensure_ascii=False, indent=2)
                    continue
            except Exception as re_err:
                reason = " | ".join(audit["errors"])
                print(f"  [AUTO-AUDITOR БЛОКИРА] {zip_fn}: Слой 2 неуспешен ({re_err}) -> {reason}")
                skipped.append((zip_fn, f"AUTO-AUDITOR БЛОКИРА: {reason}"))
                continue

        for w in audit.get("warnings") or []:
            print(f"  [AUTO-AUDITOR Предупреждение] {zip_fn}: {w}")
        # Clear invalid OCR IBAN if present so it never blocks Microinvest import
        iban_chk = re.sub(r"\s+", "", str(parsed.get("partner_iban") or "")).upper()
        if iban_chk and not engine.is_valid_iban(iban_chk):
            parsed["partner_iban"] = ""

        target_period = resolve_target_period(parsed.get("date", ""), manifest, parsed.get("doc_type", "Ф-ра"), parsed.get("direction", "purchase"))
        file_type, doc_category, partner, total_amt, inv_rows = build_microinvest_rows(parsed, manifest, memory, target_period)
        # По желание (неактивен по подразбиране): Jev смислов одит, само ако JEV_ENABLED=true + TYPESAFE_API_KEY
        if jev_advisor.is_enabled() and inv_rows:
            jev_res = jev_advisor.audit_semantic_risk(parsed, chosen_account=inv_rows[0].get("Сметки", ""))
            if jev_res.get("needs_review"):
                print(f"  [JEV Предупреждение] {zip_fn}: {' | '.join(jev_res.get('reasons') or [])}")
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
            is_cash_row = r.get("Сметки", "").startswith(("401-509", "401-501")) or r.get("Сметки", "").endswith("-411")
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

        _atomic_write_json(ledger_file, existing)
        m_copy = dict(manifest)
        m_copy["year"], m_copy["month"] = y, m
        _atomic_write_json(os.path.join(open_dir, "manifest.json"), m_copy)
        if os.path.exists(coa_path):
            shutil.copyfile(coa_path, os.path.join(open_dir, "smetkoplan.json"))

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

    # Archive successfully processed images on izriadno.com ONLY if audit passed!
    archive_errors = 0
    if all_audited_ok:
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
                archive_errors += 1
    else:
        print("  [!] Снимките НЕ са архивирани, защото одитът откри грешки — поправете ги първо!")

    if all_audited_ok and not skipped and archive_errors == 0:
        with open(done_marker, "w", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat() + "\n")
    elif skipped or archive_errors:
        print(f"  [!] Има {len(skipped)} пропуснати/нечетливи файла и {archive_errors} грешки при архивиране — виж по-горе.")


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
