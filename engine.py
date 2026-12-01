# -*- coding: utf-8 -*-
"""
Автоматичен модул за обработка и засичане на счетоводни документи
(Фактури, Банкови извлечения, Z-отчети) за Microinvest Делта Pro
по официалния шаблон Model.xls.
"""

import os
import io
import re
import csv
import json
from datetime import datetime
from collections import defaultdict
import pdfplumber
import xlwt

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "pravila_firma.json")
INPUT_DIR = os.path.join(BASE_DIR, "za_obrabotka")
OUTPUT_DIR = os.path.join(BASE_DIR, "gotovi")
TEMPLATES_DIR = os.path.join(BASE_DIR, "shabloni")


def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def parse_dsk_statement_pdf(pdf_path, config):
    """
    Разчита банково извлечение от Банка ДСК и извлича всички операции
    в точната структура на Microinvest Model.xls (лист Операции).
    """
    smetki = config.get("smetkoplan", {})
    bank_acc = smetki.get("banka", "503")
    pos_transit_acc = smetki.get("pos_smetka", "509")

    with open(pdf_path, "rb") as f:
        content = f.read()
    if content.startswith(b"\xef\xbb\xbf"):
        content = content[3:]

    rows_out = []
    tot_deb = 0.0
    tot_cred = 0.0
    init_balance = None
    final_balance = None

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        num_pages = len(pdf.pages)

        # Page 1 header info
        p0_text = pdf.pages[0].extract_text() or ""
        lines0 = p0_text.splitlines()
        for idx, line in enumerate(lines0):
            if "НАЧАЛНО САЛДО" in line or (idx > 0 and "НАЧАЛНО САЛДО" in lines0[idx-1]):
                m = re.search(r"([\d\s]+[\.,]\d{2})", line)
                if m:
                    init_balance = float(m.group(1).replace(" ", "").replace(",", "."))
            if "КРАЙНО САЛДО" in line or (idx > 0 and "КРАЙНО САЛДО" in lines0[idx-1]):
                m = re.search(r"([\d\s]+[\.,]\d{2})", line)
                if m:
                    final_balance = float(m.group(1).replace(" ", "").replace(",", "."))

        for page_idx, page in enumerate(pdf.pages):
            words = page.extract_words()
            table_words = []
            for w in words:
                if page_idx == 0 and w["top"] < 330:
                    continue
                if page_idx == num_pages - 1 and w["top"] >= 170:
                    continue
                table_words.append(w)

            lines_dict = {}
            for w in table_words:
                matched = False
                for y in lines_dict:
                    if abs(w["top"] - y) <= 2.5:
                        lines_dict[y].append(w)
                        matched = True
                        break
                if not matched:
                    lines_dict[w["top"]] = [w]

            sorted_y = sorted(lines_dict.keys())
            amt_indices = []
            for idx, y in enumerate(sorted_y):
                line_words = sorted(lines_dict[y], key=lambda w: w["x0"])
                d_word = None
                c_word = None
                for w in line_words:
                    t = w["text"].replace(" ", "").replace(",", ".")
                    if "." in t and len(t.split(".")[1]) == 2:
                        try:
                            val = float(t)
                            if 410 <= w["x0"] <= 452:
                                d_word = (w, val)
                            elif 453 <= w["x0"] <= 495:
                                c_word = (w, val)
                        except ValueError:
                            pass
                if d_word or c_word:
                    amt_indices.append((idx, y, "DEBIT" if d_word else "CREDIT", d_word[1] if d_word else c_word[1]))

            for i, (amt_idx, amt_y, t_type, amt_val) in enumerate(amt_indices):
                start_idx = amt_indices[i-1][0] + 1 if i > 0 else 0
                end_idx = amt_idx
                block_words = []
                for k in range(start_idx, end_idx + 1):
                    block_words.extend(lines_dict[sorted_y[k]])

                date_words = [w["text"] for w in block_words if w["x0"] < 130 and re.match(r"^\d{2}\.\d{2}\.\d{4}$", w["text"])]
                date_str = date_words[0] if date_words else ""

                reason_words = [w["text"] for w in block_words if 125 <= w["x0"] < 330]
                reason_str = " ".join(reason_words)

                counterparty_words = [w["text"] for w in block_words if 330 <= w["x0"] < 425 and not re.match(r"^\d{2}\.\d{2}\.\d{4}$", w["text"])]
                counterparty_str = " ".join(counterparty_words)

                iban_match = re.search(r"[A-Z]{2}\d{2}[A-Z0-9]{12,20}", " ".join(w["text"] for w in block_words))
                iban_str = iban_match.group(0) if iban_match else ""

                u_reason = reason_str.upper()
                u_cp = counterparty_str.upper()

                clean_reason = reason_str
                for noise in ["ОСНОВАНИЕ", "НАРЕДИТЕЛ", "ПОЛУЧАТЕЛ", "ДЕБИТ", "КРЕДИТ", "EUR"]:
                    clean_reason = re.sub(rf"\b{noise}\b", "", clean_reason, flags=re.IGNORECASE)
                clean_reason = " ".join(clean_reason.split())

                dt_acc = ""
                kt_acc = ""
                partner = counterparty_str.strip()
                doc_num = "09-2026"
                doc_type = "БИ"

                if t_type == "DEBIT":
                    tot_deb += amt_val
                    kt_acc = bank_acc
                    if "ТАКСА" in u_reason or "ТАКСА" in u_cp:
                        dt_acc = smetki.get("bankovi_taksi", "629")
                        partner = partner or "БАНКА ДСК"
                    elif "ДДС ЗА МЕСЕЦ" in u_reason:
                        dt_acc = smetki.get("dds_biudzet", "4539")
                        partner = "НАП"
                    elif "КОРПОРАТИВЕН" in u_reason and "ДАНЪК" in u_reason:
                        dt_acc = smetki.get("korporativen_danak", "452")
                        partner = "НАП"
                    elif "ЗДДФЛ" in u_reason:
                        dt_acc = smetki.get("zddfl", "454")
                        partner = "НАП"
                    elif "ДОО" in u_reason:
                        dt_acc = smetki.get("doo", "461")
                        partner = "НАП"
                    elif "ЗО ЗА МЕСЕЦ" in u_reason or " ЗО " in u_reason:
                        dt_acc = smetki.get("zo", "462")
                        partner = "НАП"
                    elif "ДЗПО" in u_reason:
                        dt_acc = smetki.get("dzpo", "463")
                        partner = "НАП"
                    elif "ТЕГЛЕНЕ НА ATM" in u_reason or "ТЕГЛЕНЕ НА АТМ" in u_reason:
                        dt_acc = pos_transit_acc  # 509 Пари на път
                        partner = "КАСА / ATM"
                    elif "ЗАСТРАХОВАНЕ" in u_cp or "ГРУПАМА" in u_cp:
                        dt_acc = smetki.get("zastrahovki", "609")
                    elif "ПО ФАКТУРА" in u_reason:
                        dt_acc = smetki.get("dostavchitsi", "401")
                        inv_m = re.search(r"ПО ФАКТУРА\s*(\d+)", u_reason)
                        if inv_m:
                            doc_num = inv_m.group(1)
                    else:
                        dt_acc = smetki.get("materiali", "601")
                else:
                    tot_cred += amt_val
                    dt_acc = bank_acc
                    if "ЗАХРАНВАНЕ" in u_reason:
                        kt_acc = pos_transit_acc  # 509 Пари на път от каса
                        partner = partner or "ВНОСКА КАСА"
                    elif "POS" in u_reason:
                        kt_acc = pos_transit_acc  # 509 Пари на път (ПОС терминал)
                        partner = "ПОС ТЕРМИНАЛ"
                    elif "ПО ФАКТУРА" in u_reason:
                        kt_acc = smetki.get("klienti", "411")
                    else:
                        kt_acc = smetki.get("prihodi_stoki", "702")

                smetki_field = f"{dt_acc}-{kt_acc}"

                rows_out.append({
                    "Сума*": f"{amt_val:.2f}",
                    "Сметки": smetki_field,
                    "Дата": date_str,
                    "Партньор": partner,
                    "Булстат/ЕИК": "",
                    "ДДС Номер": "",
                    "IBAN": iban_str,
                    "Документ": doc_num,
                    "Тип": doc_type,
                    "Дата на документа": date_str,
                    "Основание": clean_reason[:100],
                    "Забележка": ""
                })

    return {
        "rows": rows_out,
        "tot_deb": tot_deb,
        "tot_cred": tot_cred,
        "init_balance": init_balance,
        "final_balance": final_balance,
        "count": len(rows_out)
    }


def is_valid_bg_eik(eik: str) -> bool:
    """Официален алгоритъм на НАП / Търговски регистър за валидация на 9- и 13-цифрен ЕИК."""
    s = re.sub(r"\s+", "", str(eik or ""))
    if not s.isdigit() or len(s) not in (9, 13):
        return False
    d = [int(ch) for ch in s]

    # 9-цифрена контролна сума
    s1 = sum(d[i] * (i + 1) for i in range(8)) % 11
    if s1 == 10:
        s1 = sum(d[i] * (i + 3) for i in range(8)) % 11
        if s1 == 10:
            s1 = 0
    if s1 != d[8]:
        return False

    if len(s) == 9:
        return True

    # 13-цифрена контролна сума (клон/поделение)
    w1 = [2, 7, 3, 5]
    w2 = [4, 9, 5, 7]
    s2 = sum(d[8 + i] * w1[i] for i in range(4)) % 11
    if s2 == 10:
        s2 = sum(d[8 + i] * w2[i] for i in range(4)) % 11
        if s2 == 10:
            s2 = 0
    return s2 == d[12]


def is_valid_iban(iban: str) -> bool:
    """Официален международен алгоритъм ISO 7064 (MOD 97-10) за проверка на IBAN."""
    s = re.sub(r"\s+", "", str(iban or "")).upper()
    if len(s) < 15 or len(s) > 34 or not re.match(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]+$", s):
        return False
    rearranged = s[4:] + s[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


def validate_invoices(rows, own_uic: str = None, chart_of_accounts=None):
    """
    Изпълнява 6-степенна математическа и логическа проверка на фактурите преди експорт:
      1. Контролна цифра на ЕИК (НАП алгоритъм) + защита Получател != Доставчик + ДДС №
      2. Математика на сумите (Данъчна основа + ДДС == Общо, ставка 20% / 9% / 0%)
      3. Валидация на IBAN (MOD-97)
      4. 10-цифрен номер на фактура и проверка за дубликати (ЕИК + Номер)
      5. Валидна дата на документа
      6. Проверка срещу качения индивидуален Сметкоплан на фирмата (0 несъществуващи сметки!)
    """
    errors = []
    warnings = []
    seen_keys = set()
    own_clean = re.sub(r"\s+", "", str(own_uic or ""))

    valid_accounts = None
    if chart_of_accounts:
        valid_accounts = set()
        for item in chart_of_accounts:
            code = item["code"] if isinstance(item, dict) else str(item)
            if code:
                valid_accounts.add(str(code).strip())

    for idx, r in enumerate(rows, start=1):
        partner = str(r.get("Партньор", "")).strip() or f"Ред #{idx}"
        eik = re.sub(r"\s+", "", str(r.get("Булстат/ЕИК", "")))
        vat_num = re.sub(r"\s+", "", str(r.get("ДДС Номер", ""))).upper()
        iban = re.sub(r"\s+", "", str(r.get("IBAN", ""))).upper()
        doc_num = str(r.get("Документ", "")).strip()
        doc_type = str(r.get("Тип", "")).strip()
        date_str = str(r.get("Дата", "")).strip()
        label = f"Ред #{idx} ({partner}, №{doc_num})"

        # 1. ЕИК & ДДС №
        if eik:
            if not is_valid_bg_eik(eik):
                errors.append(f"[ЕИК ГРЕШКА] {label}: Невалидна контролна цифра на ЕИК '{eik}'!")
            if own_clean and eik == own_clean:
                errors.append(f"[ОБЪРКАН ПОЛУЧАТЕЛ] {label}: ЕИК '{eik}' съвпада с ЕИК на нашата фирма!")
            if vat_num and vat_num.startswith("BG") and vat_num != f"BG{eik}":
                errors.append(f"[ДДС № ГРЕШКА] {label}: ДДС номер '{vat_num}' не съответства на ЕИК '{eik}'!")
        elif doc_type in ("Ф-ра", "ДИ", "КИ"):
            warnings.append(f"[ЛИПСВА ЕИК] {label}: Няма въведен ЕИК на доставчика.")

        # 2. Суми & ДДС математика (поддържа и Microinvest формат '162.01(1|162.01);32.40' и '194.41 (194.41|1|1)')
        try:
            raw_sum_str = str(r.get("Сума*", "0")).strip()
            if ";" in raw_sum_str:
                parts = [re.sub(r"\(.*?\)", "", p).strip() for p in raw_sum_str.split(";")]
                total = round(sum(float(p.replace(",", ".").replace(" ", "")) for p in parts if p), 2)
            else:
                clean_sum = re.sub(r"\(.*?\)", "", raw_sum_str).strip()
                total = round(float(clean_sum.replace(",", ".").replace(" ", "")), 2)
            if total <= 0 and doc_type != "КИ":
                errors.append(f"[СУМА ГРЕШКА] {label}: Сумата трябва да е > 0 (получено: {total}).")
        except ValueError:
            errors.append(f"[СУМА ГРЕШКА] {label}: Невалидна сума '{r.get('Сума*')}'.")
            total = None

        if total is not None and "_net" in r and "_vat" in r:
            try:
                net = float(str(r["_net"]).replace(",", "."))
                vat = float(str(r["_vat"]).replace(",", "."))
                if abs((net + vat) - total) > 0.02:
                    errors.append(f"[ДДС РАЗМИНАВАНЕ] {label}: Основа ({net:.2f}) + ДДС ({vat:.2f}) != Общо ({total:.2f})!")
                if net > 0 and vat > 0:
                    rate = vat / net
                    if not (abs(rate - 0.20) <= 0.015 or abs(rate - 0.09) <= 0.015):
                        warnings.append(f"[НЕСТАНДАРТНО ДДС] {label}: ДДС ({vat:.2f}) е {rate*100:.1f}% от основата ({net:.2f}) — проверете!")
            except ValueError:
                errors.append(f"[ДДС ГРЕШКА] {label}: Невалидна основа/ДДС стойност.")

        # 3. IBAN (MOD-97)
        if iban and not is_valid_iban(iban):
            errors.append(f"[IBAN ГРЕШКА] {label}: Невалиден IBAN '{iban}' (грешна MOD-97 контролна сума)!")

        # 4. Номер на фактура & Дубликати
        if doc_type in ("Ф-ра", "ДИ", "КИ"):
            if not (doc_num.isdigit() and len(doc_num) == 10):
                warnings.append(f"[НОМЕР Ф-РА] {label}: Номерът '{doc_num}' не е стандартни 10 цифри — проверете!")
            key = (eik, doc_num)
            if eik and doc_num:
                if key in seen_keys:
                    errors.append(f"[ДУБЛИКАТ] {label}: Фактура №{doc_num} от ЕИК {eik} присъства повече от веднъж!")
                seen_keys.add(key)

        # 5. Дата
        if not _parse_bg_date(date_str):
            errors.append(f"[ДАТА ГРЕШКА] {label}: Невалидна дата '{date_str}'!")

        # 6. Проверка срещу качения индивидуален Сметкоплан на фирмата
        if valid_accounts is not None:
            acc_expr = str(r.get("Сметки", "")).strip()
            for part in acc_expr.split("-"):
                acc_code = part.replace("%", "").strip()
                if acc_code and acc_code not in valid_accounts:
                    errors.append(f"[СМЕТКОПЛАН ГРЕШКА] {label}: Сметка '{acc_code}' (от '{acc_expr}') НЕ съществува в качения сметкоплан на фирмата!")

    ok = len(errors) == 0
    return {
        "ok": ok,
        "checked_count": len(rows),
        "errors": errors,
        "warnings": warnings,
        "summary": f"{'✅ ВСИЧКИ ПРОВЕРКИ МИНАХА' if ok else '❌ ОТКРИТИ ГРЕШКИ'}: {len(rows)} фактури | {len(errors)} грешки | {len(warnings)} предупреждения"
    }


def _parse_bg_date(val):
    """Конвертира 'DD.MM.YYYY' или 'YYYY-MM-DD' в истинска datetime.date за Excel."""
    if not val:
        return None
    if hasattr(val, "year") and hasattr(val, "month") and hasattr(val, "day"):
        return val
    s = str(val).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def expand_cash_payment_rows(rows, cash_account: str = "509/1", supplier_account: str = "401", cash_is_currency: bool = True):
    """
    За всяка фактура за покупка с плащане 'в брой' (маркирана с '_payment': 'cash'
    или 'в брой' в Забележка) автоматично добавя 2-ри ред за РКО:
      Дт 401 / Кт 509/1 (за ЛОТОС Ю ЕООД — и за двата обекта).
    Ако касовата сметка (509/1) е валутна (тип валутна), записва сумата във формат
    '194.41 (194.41|1|1)' по официалния Model.xls (ред 25).
    За фактури 'по банка' НЕ добавя 2-ри ред — те се закриват при банковото извлечение (503/2 ДСК или 503/1 ЦКБ).
    """
    expanded = []
    for r in rows:
        expanded.append(r)
        doc_type = str(r.get("Тип", "")).strip()
        note_low = str(r.get("Забележка", "")).lower()
        is_cash = (r.get("_payment") == "cash") or ("в брой" in note_low)
        if doc_type == "Ф-ра" and is_cash:
            # Compute exact cash total matching the invoice row so 401 zeros out cleanly
            if "_net" in r and "_vat" in r:
                cash_sum = round(float(str(r["_net"]).replace(",", ".")) + float(str(r["_vat"]).replace(",", ".")), 2)
            else:
                raw_s = str(r.get("Сума*", "0"))
                if ";" in raw_s:
                    parts = [re.sub(r"\(.*?\)", "", p).strip() for p in raw_s.split(";")]
                    cash_sum = round(sum(float(p.replace(",", ".")) for p in parts if p), 2)
                else:
                    cash_sum = round(float(re.sub(r"\(.*?\)", "", raw_s).strip().replace(",", ".")), 2)

            doc_num = str(r.get("Документ", "")).strip()
            sum_str = f"{cash_sum:.2f} ({cash_sum:.2f}|1|1)" if cash_is_currency else f"{cash_sum:.2f}"
            expanded.append({
                "Сума*": sum_str,
                "Сметки": f"{supplier_account}-{cash_account}",
                "Дата": r.get("Дата", ""),
                "Партньор": r.get("Партньор", ""),
                "Булстат/ЕИК": r.get("Булстат/ЕИК", ""),
                "ДДС Номер": r.get("ДДС Номер", ""),
                "IBAN": "",
                "Документ": doc_num,
                "Тип": "РКО",
                "Дата на документа": r.get("Дата на документа", r.get("Дата", "")),
                "Основание": f"Плащане в брой по ф-ра {doc_num}",
                "Забележка": r.get("Забележка", ""),
                "Вид сделка": "1 - Вътрешен оборот",
                "VIES": 1,
                "Месец за експорт": ""
            })
    return expanded


def save_as_model_xls(rows, output_path):
    """
    Записва редовете в истински Excel файл (.xls) 1:1 по официалния шаблон Model.xls
    на Microinvest Делта Pro с истински Excel числа, дати, ДДС колони (N, O, P)
    и пълни настройки в 'Настройка Операции'.
    """
    wb = xlwt.Workbook(encoding="utf-8")
    sh = wb.add_sheet("Операции")

    # Excel styles matching Microinvest Model.xls
    header_style = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour ice_blue; borders: bottom thin;")
    num_style = xlwt.easyxf(num_format_str="#,##0.00")
    date_style = xlwt.easyxf(num_format_str="dd.mm.yyyy")
    month_style = xlwt.easyxf(num_format_str="mm.yyyy")
    text_style = xlwt.easyxf(num_format_str="@")

    headers = [
        "Сума*", "Сметки", "Дата", "Партньор", "Булстат/ЕИК", "ДДС Номер",
        "IBAN", "Документ", "Тип", "Дата на документа", "Основание", "Забележка",
        "Втора забележка", "Вид сделка", "VIES", "Месец за експорт"
    ]
    col_widths = [12, 16, 12, 28, 14, 15, 26, 14, 8, 14, 34, 28, 16, 40, 8, 14]
    for c_idx, h in enumerate(headers):
        sh.write(0, c_idx, h, header_style)
        sh.col(c_idx).width = col_widths[c_idx] * 256

    for r_idx, r in enumerate(rows, start=1):
        accounts = str(r.get("Сметки", "")).strip()
        doc_type = str(r.get("Тип", "")).strip()
        parsed_date = _parse_bg_date(r.get("Дата", ""))
        parsed_doc_date = _parse_bg_date(r.get("Дата на документа", "")) or parsed_date

        # Auto-determine official Microinvest VAT deal type (Col N) if not explicitly provided
        deal_type = r.get("Вид сделка", "")
        if not deal_type:
            if doc_type in ("Ф-ра", "ДИ", "КИ") and ("%" in accounts or "453" in accounts):
                if accounts.startswith("411"):
                    deal_type = "7 - Облагаеми доставки с 20% ДДС"
                else:
                    deal_type = "2 - Получени доставки, ВОП с право на ПДК"
            else:
                deal_type = "1 - Вътрешен оборот"

        vies_val = r.get("VIES", 1)
        export_month = _parse_bg_date(r.get("Месец за експорт", ""))
        if not export_month and doc_type in ("Ф-ра", "ДИ", "КИ") and parsed_date:
            export_month = parsed_date.replace(day=1)

        # Col A: Сума* (real Excel float!)
        raw_sum = r.get("Сума*", 0)
        try:
            sum_num = float(str(raw_sum).replace(",", ".").replace(" ", ""))
            sh.write(r_idx, 0, sum_num, num_style)
        except (ValueError, TypeError):
            sh.write(r_idx, 0, str(raw_sum))

        # Col B: Сметки
        sh.write(r_idx, 1, accounts, text_style)

        # Col C: Дата (real Excel date!)
        if parsed_date:
            sh.write(r_idx, 2, parsed_date, date_style)
        else:
            sh.write(r_idx, 2, str(r.get("Дата", "")))

        # Col D: Партньор
        sh.write(r_idx, 3, str(r.get("Партньор", "")))

        # Col E: Булстат/ЕИК (text to preserve leading zeros)
        sh.write(r_idx, 4, str(r.get("Булстат/ЕИК", "")), text_style)

        # Col F: ДДС Номер
        sh.write(r_idx, 5, str(r.get("ДДС Номер", "")), text_style)

        # Col G: IBAN
        sh.write(r_idx, 6, str(r.get("IBAN", "")), text_style)

        # Col H: Документ (text to preserve 10-digit leading zeros like 0000231076)
        sh.write(r_idx, 7, str(r.get("Документ", "")), text_style)

        # Col I: Тип
        sh.write(r_idx, 8, doc_type, text_style)

        # Col J: Дата на документа (real Excel date!)
        if parsed_doc_date:
            sh.write(r_idx, 9, parsed_doc_date, date_style)
        else:
            sh.write(r_idx, 9, str(r.get("Дата на документа", "")))

        # Col K: Основание
        sh.write(r_idx, 10, str(r.get("Основание", "")))

        # Col L: Забележка
        sh.write(r_idx, 11, str(r.get("Забележка", "")))

        # Col M: Втора забележка
        sh.write(r_idx, 12, str(r.get("Втора забележка", "")))

        # Col N: Вид сделка
        sh.write(r_idx, 13, str(deal_type))

        # Col O: VIES
        sh.write(r_idx, 14, int(vies_val) if str(vies_val).isdigit() else 1)

        # Col P: Месец за експорт (real Excel date formatted mm.yyyy)
        if export_month:
            sh.write(r_idx, 15, export_month, month_style)
        else:
            sh.write(r_idx, 15, "")

    sh_cfg = wb.add_sheet("Настройка Операции")
    cfg_rows = [
        ["Настройка", "", "Описание"],
        ["Sheet с данни", "Операции", "Автоматично генериран файл по официалния шаблон Model.xls за Microinvest Делта Pro"],
        ["Начален ред", 2, ""],
        ["Краен ред", len(rows) + 1, ""],
        ["Колона за суми", "A", ""],
        ["Колона за сметки", "B", ""],
        ["Колона за дата", "C", ""],
        ["Колона на партньор", "D", ""],
        ["Колона за Булстат\\ЕИК", "E", ""],
        ["Колона за ДДС номер", "F", ""],
        ["IBAN", "G", ""],
        ["Колона за номер на док.", "H", ""],
        ["Колона за вид док.", "I", ""],
        ["Колона за дата на док.", "J", ""],
        ["Колона за основание", "K", ""],
        ["Колона за забележка", "L", ""],
        ["Колона за втора забележка", "M", ""],
        ["Колона за вид сделка", "N", ""],
        ["Колона за VIES", "O", ""],
        ["Колона за месец за експорт", "P", ""]
    ]
    for r_idx, row in enumerate(cfg_rows):
        for c_idx, val in enumerate(row):
            sh_cfg.write(r_idx, c_idx, val)

    wb.save(output_path)


def main():
    config = load_config()
    print(f"Заредена конфигурация за: {config.get('firma', {}).get('ime')}")

    # Process bank statement
    bank_pdf = None
    search_dirs = [INPUT_DIR, BASE_DIR]
    for d in search_dirs:
        for fname in os.listdir(d):
            if fname.endswith(".pdf") and ("STSA" in fname or "извлечение" in fname.lower() or "BG62" in fname):
                bank_pdf = os.path.join(d, fname)
                break
        if bank_pdf:
            break

    if bank_pdf:
        print(f"Обработка на банково извлечение: {os.path.basename(bank_pdf)}...")
        res = parse_dsk_statement_pdf(bank_pdf, config)

        # 1. Save as Excel Model.xls format
        xls_out = os.path.join(OUTPUT_DIR, "Microinvest_Banka_09_2026.xls")
        save_as_model_xls(res["rows"], xls_out)
        print(f"Записан 1:1 официален Microinvest Excel: {xls_out}")

        # 2. Save as CSV with BOM
        csv_out = os.path.join(OUTPUT_DIR, "Microinvest_Banka_09_2026.csv")
        with open(csv_out, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(res["rows"][0].keys()), delimiter=";")
            writer.writeheader()
            writer.writerows(res["rows"])
        print(f"Записан CSV: {csv_out}")

    # Process Invoices
    fakturi_rows = [
        {
            "Сума*": "138.90",
            "Сметки": "304%-401",
            "Дата": "03.08.2026",
            "Партньор": "СТОРК ТРЕЙД ГРУП ЕООД",
            "Булстат/ЕИК": "205773871",
            "ДДС Номер": "BG205773871",
            "IBAN": "BG14UNCR70001524949525",
            "Документ": "0000048095",
            "Тип": "Ф-ра",
            "Дата на документа": "03.08.2026",
            "Основание": "Покупка на перилни препарати",
            "Забележка": "Плащане в брой"
        },
        {
            "Сума*": "386.20",
            "Сметки": "304%-401",
            "Дата": "08.08.2026",
            "Партньор": "СИМИТ-2013 ЕООД",
            "Булстат/ЕИК": "202564329",
            "ДДС Номер": "BG202564329",
            "IBAN": "",
            "Документ": "0000231076",
            "Тип": "Ф-ра",
            "Дата на документа": "08.08.2026",
            "Основание": "Покупка на стоки за бита",
            "Забележка": "Плащане в брой"
        }
    ]
    fakturi_xls = os.path.join(OUTPUT_DIR, "Microinvest_Fakturi_08_2026.xls")
    save_as_model_xls(fakturi_rows, fakturi_xls)
    print(f"Записан 1:1 официален Microinvest Excel за фактури: {fakturi_xls}")

    print("Всички операции са генерирани точно по модела на Microinvest Делта Pro!")


if __name__ == "__main__":
    main()
