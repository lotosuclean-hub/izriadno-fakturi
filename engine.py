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

        # 4. Номер на фактура & Дубликати (игнорираме касовите разплащания 401-509/*, 401-501, 509/*-411, 501-411)
        acc_expr_chk = str(r.get("Сметки", "")).strip()
        is_cash_settlement_row = (
            acc_expr_chk.startswith("401-509")
            or acc_expr_chk.startswith("401-501")
            or acc_expr_chk.endswith("-411") and (acc_expr_chk.startswith("509") or acc_expr_chk.startswith("501"))
        )
        if doc_type in ("Ф-ра", "ДИ", "КИ") and not is_cash_settlement_row:
            if not (doc_num.isdigit() and len(doc_num) == 10):
                warnings.append(f"[НОМЕР Ф-РА] {label}: Номерът '{doc_num}' не е стандартни 10 цифри — проверете!")
            key = (eik, doc_num)
            if eik and doc_num:
                if key in seen_keys:
                    errors.append(f"[ДУБЛИКАТ] {label}: Фактура №{doc_num} от ЕИК {eik} присъства повече от веднъж!")
                seen_keys.add(key)

        # 5. Дата (+ контрол за подозрителна дата > 60 дни назад или в бъдещето)
        dt_parsed = _parse_bg_date(date_str)
        if not dt_parsed:
            errors.append(f"[ДАТА ГРЕШКА] {label}: Невалидна дата '{date_str}'!")
        else:
            doc_dt_str = str(r.get("Дата на документа", "")).strip() or date_str
            doc_dt = _parse_bg_date(doc_dt_str) or dt_parsed
            today_d = datetime.now().date()
            if (doc_dt - today_d).days > 3:
                warnings.append(f"[БЪДЕЩА ДАТА] {label}: Дата на документа '{doc_dt_str}' е в бъдещето — проверете!")
            elif (today_d - doc_dt).days > 90:
                warnings.append(f"[СТАРА ДАТА] {label}: Дата на документа '{doc_dt_str}' е по-стара от 90 дни — проверете годината!")

        # 6. Проверка срещу качения индивидуален Сметкоплан на фирмата (цепи по '-' и ';')
        if valid_accounts is not None:
            for part in re.split(r"[-;]", acc_expr_chk):
                acc_code = part.replace("%", "").strip()
                if acc_code and acc_code not in valid_accounts:
                    errors.append(f"[СМЕТКОПЛАН ГРЕШКА] {label}: Сметка '{acc_code}' (от '{acc_expr_chk}') НЕ съществува в качения сметкоплан на фирмата!")

    ok = len(errors) == 0
    return {
        "ok": ok,
        "checked_count": len(rows),
        "errors": errors,
        "warnings": warnings,
        "summary": f"{'✅ ВСИЧКИ ПРОВЕРКИ МИНАХА' if ok else '❌ ОТКРИТИ ГРЕШКИ'}: {len(rows)} фактури | {len(errors)} грешки | {len(warnings)} предупреждения"
    }


def audit_parsed_invoice(parsed: dict, own_uic: str = "", reference_date=None) -> dict:
    """
    Слой 1 Счетоводен Auto-Auditor върху суровите данни, прочетени от AI (Gemini Vision),
    ПРЕДИ фактурата да влезе в регистъра и .xls файла за Microinvest.
    Проверява:
      1. Подозрителна дата (> 60 дни назад или > 3 дни в бъдещето — напр. 2024 вместо 2026)
      2. Контролна цифра на ЕИК (НАП алгоритъм) + защита срещу прочетен собствен ЕИК + ДДС №
      3. Математика (ДО + ДДС == Общо ±0.03) и реална ДДС ставка (20% / 9% / 0%)
      4. Валиден IBAN (MOD-97), ако е наличен
      5. Номер на фактура и консистентност на знаците
    """
    errors = []
    warnings = []
    recheck_fields = []
    ref_date = reference_date or datetime.now().date()
    own_clean = re.sub(r"\D", "", str(own_uic or ""))

    # 1. Дата на документа
    date_str = str(parsed.get("date") or "").strip()
    dt = _parse_bg_date(date_str)
    if not dt:
        errors.append(f"Невалидна или липсваща дата: '{date_str}' (очаква се DD.MM.YYYY)")
        recheck_fields.append("date")
    else:
        days_future = (dt - ref_date).days
        days_past = (ref_date - dt).days
        if days_future > 3:
            errors.append(f"Датата '{date_str}' е в бъдещето ({days_future} дни напред спрямо {ref_date.strftime('%d.%m.%Y')}) — провери годината/месеца!")
            recheck_fields.append("date")
        elif days_past > 60:
            errors.append(f"Подозрително стара дата '{date_str}' ({days_past} дни назад спрямо {ref_date.strftime('%d.%m.%Y')}) — провери дали годината не е сбъркана (напр. /26 -> 2026)!")
            recheck_fields.append("date")
        elif days_past > 35:
            warnings.append(f"Дата от предходен период '{date_str}' ({days_past} дни назад)")

    # 2. ЕИК и ДДС номер на контрагента
    eik = re.sub(r"\D", "", str(parsed.get("partner_eik") or ""))
    vat_num = re.sub(r"\s+", "", str(parsed.get("partner_vat") or "")).upper()
    if not eik:
        errors.append("Липсва ЕИК/Булстат на контрагента")
        recheck_fields.append("partner_eik")
    else:
        if own_clean and eik == own_clean:
            errors.append(f"Прочетен е собственият ЕИК ({eik}) вместо ЕИК на контрагента!")
            recheck_fields.append("partner_eik")
        elif len(eik) in (9, 13) and not is_valid_bg_eik(eik):
            errors.append(f"Невалидна НАП контролна цифра на ЕИК '{eik}' (вероятна OCR грешка в цифра)")
            recheck_fields.append("partner_eik")
        if vat_num and vat_num.startswith("BG") and vat_num != f"BG{eik}":
            errors.append(f"ДДС номер '{vat_num}' не съвпада с ЕИК '{eik}'")
            recheck_fields.append("partner_eik")

    # 3. Суми и ДДС математика
    try:
        net = float(parsed.get("net_amount") or 0.0)
        vat = float(parsed.get("vat_amount") or 0.0)
        tot = float(parsed.get("total_amount") or 0.0)
    except (TypeError, ValueError):
        errors.append("Невалидни числови стойности за ДО/ДДС/Общо")
        recheck_fields.append("amounts")
        net = vat = tot = 0.0

    if abs(tot) < 0.01:
        errors.append("Нулева обща сума (вероятно междинна страница без тотал)")
        recheck_fields.append("amounts")
    else:
        if (net > 0 and vat < -0.01) or (net < 0 and vat > 0.01):
            errors.append(f"Смесени знаци на ДО ({net:.2f}) и ДДС ({vat:.2f})")
            recheck_fields.append("amounts")
        if abs((net + vat) - tot) > 0.03:
            errors.append(f"Математическо разминаване: ДО ({net:.2f}) + ДДС ({vat:.2f}) != Общо ({tot:.2f})")
            recheck_fields.append("amounts")
        elif abs(net) >= 0.50 and abs(vat) >= 0.01:
            rate = abs(vat / net)
            if not (abs(rate - 0.20) <= 0.018 or abs(rate - 0.09) <= 0.012):
                msg = f"Нестандартна ДДС ставка {rate * 100:.1f}% (ДО={net:.2f}, ДДС={vat:.2f})"
                if rate > 0.24:
                    errors.append(msg)
                    recheck_fields.append("amounts")
                else:
                    warnings.append(msg)

    # 4. IBAN (ако е прочетен)
    iban = re.sub(r"\s+", "", str(parsed.get("partner_iban") or "")).upper()
    if iban and not is_valid_iban(iban):
        warnings.append(f"Невалиден IBAN '{iban}' (MOD-97) — ще бъде изчистен, за да не блокира импорта")

    # 5. Номер на фактура
    inv_num = re.sub(r"\D", "", str(parsed.get("invoice_num") or ""))
    if not inv_num:
        errors.append("Липсва номер на фактурата")
        recheck_fields.append("invoice_num")
    elif len(eik) in (9, 13) and len(inv_num) > 10:
        warnings.append(f"Номерът на фактура '{inv_num}' е над 10 цифри ({len(inv_num)} цифри)")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "recheck_fields": sorted(set(recheck_fields)),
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


def save_as_model_xls(rows, output_path, export_period: str = None):
    """
    Записва редовете в истински Excel файл (.xls) 1:1 по официалния шаблон Model.xls
    на Microinvest Делта Pro с истински Excel числа, дати, ДДС колони (N, O, P)
    и пълни настройки в 'Настройка Операции'.
    Ако export_period ('YYYY-MM') е подаден или се съдържа в името на файла,
    всички ДДС документи (вкл. закъснели фактури/КИ от предходен месец) получават
    'Месец за експорт' = отчетния месец и счетоводна 'Дата' >= 1-во число на отчетния месец,
    докато 'Дата на документа' пази оригиналната дата на фактурата.
    """
    target_month_start = None
    period_str = export_period
    if not period_str:
        m_per = re.search(r"(20\d{2})-(\d{2})", os.path.basename(output_path))
        if m_per:
            period_str = f"{m_per.group(1)}-{m_per.group(2)}"
    if period_str and re.match(r"^20\d{2}-\d{2}$", period_str):
        py, pm = int(period_str[:4]), int(period_str[5:7])
        if 1 <= pm <= 12:
            target_month_start = datetime(py, pm, 1).date()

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

        # If a prior-month invoice/credit note (and its paired cash settlement row) is included in an open target accounting month,
        # keep 'Дата на документа' as the original invoice date, but post 'Дата' on the 1st of the target month
        # and set 'Месец за експорт' to the target month so Microinvest places it in the active VAT journal!
        if target_month_start and doc_type in ("Ф-ра", "ДИ", "КИ", "РКО", "ПКО") and parsed_date and parsed_date < target_month_start:
            parsed_date = target_month_start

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
        if not export_month and doc_type in ("Ф-ра", "ДИ", "КИ"):
            if target_month_start:
                export_month = target_month_start
            elif parsed_date:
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


def audit_microinvest_xls(
    xls_path: str,
    chart_of_accounts: list = None,
    file_type: str = None,
    material_accounts: set = None,
    expected_period: str = None,
) -> dict:
    """
    Задължителна насрещна проверка на готовия Microinvest .xls файл ПРЕДИ качване към счетоводителя
    — покрива и трите вида файлове: Фактури покупки (purchase_xls), Фактури продажби (sale_xls) и Банкови извлечения (bank_xls).
      1. Проверява листовете 'Операции' и 'Настройка Операции' + 'Краен ред'.
      2. Проверява всяка сметка дали съществува в сметкоплана и дали НЕ е родителска с подсметки.
      3. Проверява материалния формат (кол|цена) за 304/* и 702/1/1 (и подадени material_accounts).
      4. Проверява валутния формат (сума|1|1) за 509/* И правилната страна (Дебит: отляво, Кредит: отдясно).
      5. Блокира запетаи вместо точки в сумите и празни дати.
      6. Специализирани одитни проверки според вида на файла (покупки / продажби / банка).
    """
    import xlrd
    import datetime as _dt

    errors = []
    warnings = []
    if not os.path.exists(xls_path):
        return {"ok": False, "file_type": file_type or "unknown", "errors": [f"Файлът не съществува: {xls_path}"], "warnings": [], "rows": 0}

    # Auto-detect file_type & expected_period from filename if not explicitly passed
    if not file_type:
        low = os.path.basename(xls_path).lower()
        if "bank" in low:
            file_type = "bank_xls"
        elif "prodajb" in low or "sale" in low:
            file_type = "sale_xls"
        else:
            file_type = "purchase_xls"
    if not expected_period:
        m_per = re.search(r"(20\d{2})-(\d{2})", os.path.basename(xls_path))
        if m_per:
            expected_period = f"{m_per.group(1)}-{m_per.group(2)}"

    wb = xlrd.open_workbook(xls_path)
    if "Операции" not in wb.sheet_names() or "Настройка Операции" not in wb.sheet_names():
        return {"ok": False, "file_type": file_type, "errors": ["Липсва лист 'Операции' или 'Настройка Операции'"], "warnings": [], "rows": 0}

    sh = wb.sheet_by_name("Операции")
    cfg = wb.sheet_by_name("Настройка Операции")

    expected_end = int(cfg.cell_value(3, 1)) if cfg.nrows > 3 else -1
    if expected_end != sh.nrows:
        errors.append(f"Краен ред в 'Настройка Операции' ({expected_end}) не съвпада с редовете ({sh.nrows})")

    valid_accs = set()
    parent_accs = set()
    if chart_of_accounts:
        for item in chart_of_accounts:
            code = str(item.get("code") if isinstance(item, dict) else item).strip()
            if code:
                valid_accs.add(code)
        for a in valid_accs:
            parts = a.split("/")
            for i in range(1, len(parts)):
                parent_accs.add("/".join(parts[:i]))

    mat_accs = set(material_accounts or {"702/1/1"})
    excel_base = _dt.date(1899, 12, 30)

    def _to_date(val):
        if isinstance(val, (int, float)) and val > 1000:
            return excel_base + _dt.timedelta(days=int(val))
        return _parse_bg_date(str(val))

    def _is_material(code: str) -> bool:
        return code.startswith("304/") or code in mat_accs

    def _first_float(s: str):
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        return float(m.group(0)) if m else None

    seen_docs = set()
    bank_in = 0.0
    bank_out = 0.0
    row_months = {}

    for r in range(1, sh.nrows):
        sum_s = str(sh.cell_value(r, 0)).strip()
        acc_s = str(sh.cell_value(r, 1)).strip()
        dt_val = sh.cell_value(r, 2)
        partner = str(sh.cell_value(r, 3)).strip() if sh.ncols > 3 else ""
        doc_num = str(sh.cell_value(r, 7)).strip() if sh.ncols > 7 else ""
        doc_type = str(sh.cell_value(r, 8)).strip() if sh.ncols > 8 else ""
        doc_dt_val = sh.cell_value(r, 9) if sh.ncols > 9 else ""
        deal_type = str(sh.cell_value(r, 13)).strip() if sh.ncols > 13 else ""
        exp_month_val = sh.cell_value(r, 15) if sh.ncols > 15 else ""

        if not sum_s:
            errors.append(f"Ред {r+1}: Празна сума")
        if "," in sum_s:
            errors.append(f"Ред {r+1}: Запетая вместо точка в сумата ({sum_s})")
        if not acc_s or "-" not in acc_s:
            errors.append(f"Ред {r+1}: Невалидна сметна кореспонденция ({acc_s})")
            continue
        if dt_val in ("", None):
            errors.append(f"Ред {r+1}: Липсва дата")

        dt_obj = _to_date(dt_val)
        doc_dt_obj = _to_date(doc_dt_val) or dt_obj
        if dt_obj:
            ym = f"{dt_obj.year}-{dt_obj.month:02d}"
            row_months[ym] = row_months.get(ym, 0) + 1

        dt_side, cr_side = acc_s.split("-", 1)
        dt_codes = [c.strip().rstrip("%") for c in dt_side.split(";") if c.strip()]
        cr_codes = [c.strip().rstrip("%") for c in cr_side.split(";") if c.strip()]
        all_codes = dt_codes + cr_codes

        if valid_accs:
            for code in all_codes:
                if code not in valid_accs:
                    errors.append(f"Ред {r+1}: Сметка '{code}' не съществува в сметкоплана ({acc_s})")
                if code in parent_accs:
                    errors.append(f"Ред {r+1}: Сметка '{code}' е родителска с подсметки ({acc_s})")

        # Material accounts check (304/*, 702/1/1, etc.)
        mat_hit = [c for c in all_codes if _is_material(c)]
        if mat_hit and "(" not in sum_s:
            errors.append(f"Ред {r+1}: Материална сметка {','.join(mat_hit)} ({acc_s}) без (кол|цена) в сумата: {sum_s}")

        # Currency accounts check (509/*) — per official Model.xls R20 & R26, ALWAYS 'сума (валута|курс|фиксинг)' regardless of Debit/Credit side!
        dt_has_509 = any(c.startswith("509/") for c in dt_codes)
        cr_has_509 = any(c.startswith("509/") for c in cr_codes)
        if dt_has_509 or cr_has_509:
            if "|1|1)" not in sum_s:
                errors.append(f"Ред {r+1}: Валутна сметка {acc_s} без 'сума (сума|1|1)' в сумата: {sum_s}")
            elif sum_s.startswith("("):
                errors.append(f"Ред {r+1}: Валутна сметка ({acc_s}) винаги е във формат 'сума (сума|1|1)', НЕ може да започва с '(': {sum_s}")

        # --- Specialized audit by file_type ---
        if file_type in ("purchase_xls", "sale_xls") and expected_period and doc_type in ("Ф-ра", "ДИ", "КИ"):
            exp_dt = _to_date(exp_month_val)
            if exp_dt:
                exp_ym = f"{exp_dt.year}-{exp_dt.month:02d}"
                if exp_ym != expected_period:
                    errors.append(
                        f"Ред {r+1}: {doc_type} №{doc_num} ({partner}) има 'Месец за експорт'={exp_ym} "
                        f"вместо отчетния период {expected_period} (ще отиде в грешен ДДС дневник!)"
                    )

        if file_type == "purchase_xls":
            if any(c == "411" or c.startswith("453/2") for c in all_codes):
                errors.append(f"Ред {r+1}: Сметка за ПРОДАЖБИ ({acc_s}) попаднала във файл за ПОКУПКИ")
            cr_has_cash = cr_has_509 or any(c == "501" or c.startswith("501/") for c in cr_codes)
            is_cash_settlement = ("401" in dt_codes and cr_has_cash)
            if not is_cash_settlement and doc_num:
                dkey = (normalize_partner_key(partner), doc_num.lstrip("0") or doc_num)
                if dkey in seen_docs:
                    errors.append(f"Ред {r+1}: Дублирана фактура №{doc_num} за {partner}")
                seen_docs.add(dkey)
            if doc_type == "КИ":
                for sp in sum_s.split(";"):
                    vn = _first_float(sp)
                    if vn is not None and vn > 0:
                        errors.append(f"Ред {r+1}: Кредитно известие (КИ №{doc_num}) съдържа положителна сума ({sum_s}) вместо минус")
                        break
                exp_dt = _to_date(exp_month_val)
                if expected_period and doc_dt_obj:
                    doc_ym = f"{doc_dt_obj.year}-{doc_dt_obj.month:02d}"
                    if doc_ym < expected_period:
                        exp_ym = f"{exp_dt.year}-{exp_dt.month:02d}" if exp_dt else "няма"
                        warnings.append(
                            f"Ред {r+1}: КИ №{doc_num} ({partner}) е с дата {doc_dt_obj.strftime('%d.%m.%Y')} "
                            f"(предходен период спрямо {expected_period}, Месец за експорт={exp_ym})"
                        )

        elif file_type == "sale_xls":
            if any(c == "401" or c.startswith("453/1") for c in all_codes):
                errors.append(f"Ред {r+1}: Сметка за ПОКУПКИ ({acc_s}) попаднала във файл за ПРОДАЖБИ")
            if any(c.startswith("453/2") for c in all_codes) and deal_type and not deal_type.startswith("7"):
                warnings.append(f"Ред {r+1}: Необичаен 'Вид сделка' за продажба с ДДС: '{deal_type}'")
            if doc_type == "КИ":
                for sp in sum_s.split(";"):
                    vn = _first_float(sp)
                    if vn is not None and vn > 0:
                        errors.append(f"Ред {r+1}: Кредитно известие за продажба (КИ №{doc_num}) съдържа положителна сума ({sum_s}) вместо минус")
                        break
            dt_has_cash = dt_has_509 or any(c == "501" or c.startswith("501/") for c in dt_codes)
            is_cash_receipt = (dt_has_cash and "411" in cr_codes)
            if not is_cash_receipt and doc_num:
                dkey = (normalize_partner_key(partner), doc_num.lstrip("0") or doc_num)
                if dkey in seen_docs:
                    errors.append(f"Ред {r+1}: Дублирана фактура за продажба №{doc_num} за {partner}")
                seen_docs.add(dkey)

        elif file_type == "bank_xls":
            dt_has_bank = any(c.startswith("503/") for c in dt_codes)
            cr_has_bank = any(c.startswith("503/") for c in cr_codes)
            if not (dt_has_bank or cr_has_bank):
                errors.append(f"Ред {r+1}: Банков ред без банкова сметка 503/* ({acc_s})")
            if any(c.startswith("453/1") or c.startswith("453/2") for c in all_codes):
                errors.append(f"Ред {r+1}: ДДС сметка за фактури ({acc_s}) в банково извлечение (допустимо е само 453/9/* за плащане към НАП)")
            val_num = _first_float(sum_s)
            if val_num is None or val_num <= 0:
                errors.append(f"Ред {r+1}: Невалидна или отрицателна сума в банково извлечение ({sum_s})")
            else:
                if dt_has_bank and not cr_has_bank:
                    bank_in += val_num
                elif cr_has_bank and not dt_has_bank:
                    bank_out += val_num

    # Cross-check prior-month credit notes when expected_period wasn't explicitly provided
    if file_type == "purchase_xls" and not expected_period and len(row_months) > 1:
        dominant_ym = max(row_months.items(), key=lambda kv: kv[1])[0]
        for r in range(1, sh.nrows):
            doc_type = str(sh.cell_value(r, 8)).strip() if sh.ncols > 8 else ""
            if doc_type == "КИ":
                doc_dt_obj = _to_date(sh.cell_value(r, 9) if sh.ncols > 9 else sh.cell_value(r, 2))
                if doc_dt_obj:
                    doc_ym = f"{doc_dt_obj.year}-{doc_dt_obj.month:02d}"
                    if doc_ym < dominant_ym:
                        partner = str(sh.cell_value(r, 3)).strip() if sh.ncols > 3 else ""
                        doc_num = str(sh.cell_value(r, 7)).strip() if sh.ncols > 7 else ""
                        warnings.append(
                            f"Ред {r+1}: КИ №{doc_num} ({partner}) е с дата {doc_dt_obj.strftime('%d.%m.%Y')} "
                            f"(предходен месец спрямо {dominant_ym}) — проверете със счетоводителя периода за ДДС"
                        )

    res = {
        "ok": len(errors) == 0,
        "file_type": file_type,
        "errors": errors,
        "warnings": warnings,
        "rows": max(0, sh.nrows - 1),
    }
    if file_type == "bank_xls":
        res["bank_summary"] = {
            "total_in": round(bank_in, 2),
            "total_out": round(bank_out, 2),
            "net_change": round(bank_in - bank_out, 2),
        }
    return res


# =========================================================================
# COMPANY ACCOUNTING MEMORY (Trained from Microinvest 401 & 411 Registers)
# =========================================================================
def normalize_partner_key(name: str) -> str:
    s = (name or "").upper().strip()
    s = re.sub(r'["„“\'`.,\-–—()]+', " ", s)
    for legal in (" ЕООД", " ООД", " ЕАД", " АД", " ЕТ", " СД", " КД", " ФОНДАЦИЯ"):
        s = re.sub(rf"{legal}\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def learn_from_microinvest_registers(uic: str, pdf_paths: list, output_json: str = None) -> dict:
    """
    Обучава счетоводната памет на фирмата директно от Аналитични регистри (401 Доставчици и 411 Клиенти)
    от Microinvest Делта Pro:
      - Точното име на всеки доставчик/клиент в Microinvest
      - Дебитната/кредитната сметка по обект (напр. 304/1/1 vs 601/2 vs 602/5/2 за Дружба; 304/4 vs 304/3 vs 601/1 vs 602/5/1 за Славянска)
      - Основанието (стока, консуматив, услуга, ел.енергия, продажба)
      - Обичайния начин на плащане (cash 509/1 vs bank 503/1 / 503/2)
    """
    from collections import Counter, defaultdict

    line_re = re.compile(
        r"^(\d{10})\s+(\d{2}\.\d{2}\.\d{4})\s+([\d/]+)\s+([\d/]+)\s+(-?[\d\s]+\.\d{2})\s+(.+?)\s+"
        r"(Ф-ра|КИ|ДИ|БИ|ПКО|РКО|Прот|Мемо)\s+(\d{2}\.\d{2}\.\d{4})\s+(\S+)\s*(.*)$"
    )

    # Group rows by (file, kontirane_id) so we can pair each 304/601/602/702/703 line with its VAT account (453/1/2 vs 453/1/1)
    suppliers = defaultdict(lambda: {
        "official_names": Counter(),
        "by_vat": defaultdict(Counter),       # vat_acc -> Counter(expense_or_stock_acc)
        "all_accounts": Counter(),
        "reasons": Counter(),
        "payments": Counter(),                # 'cash' | 'bank'
    })
    clients = defaultdict(lambda: {
        "official_names": Counter(),
        "by_vat": defaultdict(Counter),
        "all_accounts": Counter(),
        "reasons": Counter(),
        "payments": Counter(),
    })

    for pdf_path in pdf_paths:
        if not os.path.exists(pdf_path):
            continue
        entries = defaultdict(list)
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                txt = page.extract_text() or ""
                for line in txt.splitlines():
                    m = line_re.match(line.strip())
                    if not m:
                        continue
                    kont_id, dt_str, dt_acc, cr_acc, amt_s, partner, dtype, doc_dt, doc_num, reason = m.groups()
                    entries[kont_id].append({
                        "dt": dt_acc.strip(),
                        "cr": cr_acc.strip(),
                        "partner": partner.strip(),
                        "dtype": dtype.strip(),
                        "doc_num": doc_num.strip(),
                        "reason": reason.strip(),
                    })

        for kont_id, rows in entries.items():
            # Identify VAT subaccount in this kontirane (e.g. 453/1/2, 453/1/1, 453/2/2, 453/2/1)
            vat_acc = None
            for r in rows:
                if r["dt"].startswith("453/"):
                    vat_acc = r["dt"]
                    break
                if r["cr"].startswith("453/"):
                    vat_acc = r["cr"]
                    break

            for r in rows:
                pkey = normalize_partner_key(r["partner"])
                if not pkey:
                    continue
                dt, cr = r["dt"], r["cr"]

                # --- Purchases (401) ---
                if cr == "401" and not dt.startswith("453") and not dt.startswith("50"):
                    rec = suppliers[pkey]
                    rec["official_names"][r["partner"]] += 1
                    rec["all_accounts"][dt] += 1
                    if vat_acc:
                        rec["by_vat"][vat_acc][dt] += 1
                    if r["reason"]:
                        rec["reasons"][r["reason"]] += 1
                elif dt == "401" and cr.startswith("509"):
                    suppliers[pkey]["payments"]["cash"] += 1
                    suppliers[pkey]["official_names"][r["partner"]] += 1
                elif dt == "401" and cr.startswith("503"):
                    suppliers[pkey]["payments"]["bank"] += 1
                    suppliers[pkey]["official_names"][r["partner"]] += 1

                # --- Sales (411) ---
                if dt == "411" and not cr.startswith("453") and not cr.startswith("50"):
                    rec = clients[pkey]
                    rec["official_names"][r["partner"]] += 1
                    rec["all_accounts"][cr] += 1
                    if vat_acc:
                        rec["by_vat"][vat_acc][cr] += 1
                    if r["reason"]:
                        rec["reasons"][r["reason"]] += 1
                elif cr == "411" and dt.startswith("509"):
                    clients[pkey]["payments"]["cash"] += 1
                    clients[pkey]["official_names"][r["partner"]] += 1
                elif cr == "411" and dt.startswith("503"):
                    clients[pkey]["payments"]["bank"] += 1
                    clients[pkey]["official_names"][r["partner"]] += 1

    def _serialize(bucket):
        out = {}
        for pkey, rec in sorted(bucket.items()):
            if not rec["official_names"]:
                continue
            official_name = rec["official_names"].most_common(1)[0][0]
            default_acc = rec["all_accounts"].most_common(1)[0][0] if rec["all_accounts"] else None
            by_vat_clean = {v: cnt.most_common(1)[0][0] for v, cnt in rec["by_vat"].items() if cnt}
            default_reason = rec["reasons"].most_common(1)[0][0] if rec["reasons"] else ""
            default_payment = rec["payments"].most_common(1)[0][0] if rec["payments"] else "unknown"
            out[pkey] = {
                "official_name": official_name,
                "default_account": default_acc,
                "account_by_vat": by_vat_clean,
                "default_reason": default_reason,
                "default_payment": default_payment,
                "seen_count": sum(rec["all_accounts"].values()) or sum(rec["payments"].values()),
            }
        return out

    memory = {
        "uic": str(uic),
        "trained_from": [os.path.basename(p) for p in pdf_paths if os.path.exists(p)],
        "suppliers": _serialize(suppliers),
        "clients": _serialize(clients),
    }

    if output_json is None:
        cfg_dir = os.path.join(BASE_DIR, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        output_json = os.path.join(cfg_dir, f"memory_{uic}.json")
    with open(output_json, "w", encoding="utf-8") as f:
        json.dump(memory, f, ensure_ascii=False, indent=2)

    return memory


def load_company_memory(uic: str) -> dict:
    path = os.path.join(BASE_DIR, "config", f"memory_{uic}.json")
    if not os.path.exists(path):
        return {"uic": str(uic), "suppliers": {}, "clients": {}}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def infer_accounts_from_coa(coa: list) -> dict:
    """
    Разпознава автоматично ключовите работни сметки на фирмата от качения
    Сметкоплан или Оборотна ведомост (`smetkoplan.json`).
    Винаги предпочита аналитичните сметки с реален оборот (`has_turnover=True`),
    за да игнорира старите/нулеви сметки в Microinvest.
    """
    if not coa:
        return {}
    items = [a for a in coa if isinstance(a, dict) and a.get("code")]
    codes_all = {str(a["code"]).strip() for a in items}

    def _is_leaf(code: str) -> bool:
        prefix = code + "/"
        return not any(c.startswith(prefix) for c in codes_all)

    def _pick(prefixes, name_keywords=None, exclude_keywords=None):
        cands = []
        for a in items:
            code = str(a["code"]).strip()
            name_l = str(a.get("name") or "").lower()
            if not any(code == p or code.startswith(p + "/") for p in prefixes):
                continue
            if exclude_keywords and any(ek in name_l for ek in exclude_keywords):
                continue
            has_t = a.get("has_turnover")
            kw_match = bool(name_keywords and any(kw in name_l for kw in name_keywords))
            leaf = _is_leaf(code)
            # Score: active turnover > leaf analytical > keyword match > deeper code
            score = (
                (100 if has_t is True else (0 if has_t is False else 50))
                + (30 if leaf else 0)
                + (15 if kw_match else 0)
                + min(code.count("/"), 3) * 3
            )
            cands.append((score, code, a.get("name") or ""))
        if not cands:
            return None
        cands.sort(key=lambda x: (-x[0], x[1]))
        return cands[0][1]

    inferred = {
        "cash_account": _pick(["509", "501"], name_keywords=["каса", "евро", "eur", "брой"]),
        "bank_account": _pick(["503"], name_keywords=["разплащателн", "банка", "евро", "eur", "дск", "обб", "уникредит"]),
        "vat_purchase": _pick(["453/1", "4531"], name_keywords=["покупк"]),
        "vat_sale": _pick(["453/2", "4532"], name_keywords=["продажб"]),
        "vat_payable": _pick(["453/9", "4539"], name_keywords=["внасяне"]),
        "stock": _pick(["304"], name_keywords=["стоки"]),
        "revenue": _pick(["702", "703"], name_keywords=["продажб", "стоки", "услуг"]),
        "services": _pick(["602"], name_keywords=["външн", "услуг"]),
        "materials": _pick(["601"], name_keywords=["материал", "енерг", "горив"]),
        "bank_fees": _pick(["629"], name_keywords=["такс", "банков", "финансов"]),
        "dod": _pick(["454"], name_keywords=["доход", "дод", "зддфл"]),
        "doo": _pick(["455/1", "4551"], name_keywords=["доо", "обществен"]),
        "zo": _pick(["455/2", "4552"], name_keywords=["здравно", "зо"]),
        "dzpo": _pick(["455/3", "4553"], name_keywords=["дзпо", "пенсион"]),
        "corp_tax": _pick(["452"], name_keywords=["печалб", "корпоратив"]),
        "salaries": _pick(["421"], name_keywords=["персонал", "заплат"]),
    }
    return {k: v for k, v in inferred.items() if v}


def auto_bootstrap_memory_from_coa(uic: str, company_name: str, coa: list, force: bool = False) -> dict:
    """
    Ако фирмата е НОВА и все още няма `config/memory_<ЕИК>.json`, автоматично създава
    стартов профил по активните сметки от качената Оборотна ведомост / Сметкоплан.
    Никога не презаписва вече настроен `memory_<ЕИК>.json` (освен при `force=True`).
    """
    uic_clean = re.sub(r"\D", "", str(uic or ""))
    if not uic_clean:
        return {"uic": str(uic), "suppliers": {}, "clients": {}}
    cfg_dir = os.path.join(BASE_DIR, "config")
    os.makedirs(cfg_dir, exist_ok=True)
    path = os.path.join(cfg_dir, f"memory_{uic_clean}.json")
    if os.path.exists(path) and not force:
        return load_company_memory(uic_clean)

    inferred = infer_accounts_from_coa(coa)
    if not inferred:
        return {"uic": uic_clean, "suppliers": {}, "clients": {}}

    active_codes = [a["code"] for a in coa if isinstance(a, dict) and a.get("has_turnover") is True]
    cash_acc = inferred.get("cash_account", "501")
    memory = {
        "company_name": company_name,
        "uic": uic_clean,
        "auto_bootstrapped_from_coa": True,
        "auto_bootstrapped_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "inferred_accounts": inferred,
        "active_accounts_count": len(active_codes) if active_codes else len(coa),
        "expense_rules_by_location": {
            "O1": {
                "stock": {"account": inferred.get("stock", "304/1/1")},
                "services": {"account": inferred.get("services", "602/1")},
                "materials": {"account": inferred.get("materials", "601/1")},
                "vat_purchase": inferred.get("vat_purchase", "453/1"),
                "vat_sale": inferred.get("vat_sale", "453/2"),
                "cash_account": {"account": cash_acc},
            }
        },
        "bank_rules": {
            "bank_account": inferred.get("bank_account", "503/1"),
            "bank_fees": inferred.get("bank_fees", "629"),
            "vat_payable": inferred.get("vat_payable", "453/9"),
            "dod": inferred.get("dod", "454"),
            "doo": inferred.get("doo", "455/1"),
            "zo": inferred.get("zo", "455/2"),
            "dzpo": inferred.get("dzpo", "455/3"),
            "corp_tax": inferred.get("corp_tax", "452"),
            "salaries": inferred.get("salaries", "421"),
        },
        "suppliers": {},
        "clients": {},
    }
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(memory, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
    return memory


def learn_partners_from_rows(rows_matrix: list) -> dict:
    """
    Обучава автоматично постоянните доставчици (`suppliers`) и клиенти (`clients`) на фирмата
    от качен Хронологичен регистър или стар Microinvest експорт (`.xls` / `.xlsx` / `.csv`).
    Поддържа двата формата:
      A) Model.xls формат: колона `Сметки` (`304/1/1;453/1/2-401`, `411-702/1/1;453/2/2`)
      B) Хронологичен регистър: отделни колони `Дебит` и `Кредит`
    """
    from collections import Counter

    if not rows_matrix or len(rows_matrix) < 2:
        return {"suppliers": {}, "clients": {}, "rows_scanned": 0}

    def _find_col(headers, keywords, exclude=None):
        for idx, h in enumerate(headers):
            if exclude and idx in exclude:
                continue
            for kw in keywords:
                if kw in h:
                    return idx
        return None

    hdr_idx = 0
    col_partner = col_eik = col_reason = col_expr = col_dt = col_kt = None
    for r_i, raw_row in enumerate(rows_matrix[:20]):
        hl = [str(x or "").strip().lower() for x in raw_row]
        cp = _find_col(hl, ["партньор", "контрагент", "доставчик", "клиент", "partner"])
        ce = _find_col(hl, ["сметки", "контировка", "accounts"])
        cdt = _find_col(hl, ["дебит", "дт", "debit"])
        ckt = _find_col(hl, ["кредит", "кт", "credit"], exclude={cdt} if cdt is not None else None)
        if cp is not None and (ce is not None or (cdt is not None and ckt is not None)):
            hdr_idx = r_i
            col_partner = cp
            col_expr = ce
            col_dt = cdt
            col_kt = ckt
            col_eik = _find_col(hl, ["булстат", "еик", "uic", "eik"])
            col_reason = _find_col(hl, ["основание", "забележка", "reason", "описание"])
            break

    if col_partner is None:
        return {"suppliers": {}, "clients": {}, "rows_scanned": 0}

    def _clean_acc(val) -> str:
        s = str(val or "").strip().replace(" ", "").replace("%", "")
        if re.match(r"^\d+\.0$", s):
            s = s[:-2]
        return s

    def _norm_key(name: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[\"'„“«»]", "", name.lower())).strip()

    # Counters: norm_key -> {"names": Counter, "eiks": Counter, "accounts": Counter, "reasons": Counter}
    sup_stats = {}
    cli_stats = {}
    rows_scanned = 0

    def _record(bucket, p_name, eik, acc, reason):
        k = _norm_key(p_name)
        if not k or len(k) < 2:
            return
        st = bucket.setdefault(k, {"names": Counter(), "eiks": Counter(), "accounts": Counter(), "reasons": Counter()})
        st["names"][p_name] += 1
        if eik:
            st["eiks"][eik] += 1
        st["accounts"][acc] += 1
        if reason:
            st["reasons"][reason] += 1

    expense_prefixes = ("304", "302", "301", "601", "602", "609", "629", "20", "21", "402")
    revenue_prefixes = ("701", "702", "703", "709", "704")

    for row in rows_matrix[hdr_idx + 1:]:
        if not row or col_partner >= len(row):
            continue
        p_name = str(row[col_partner] or "").strip()
        if not p_name or p_name.lower() in ("общо", "всичко", "total", "партньор", "контрагент"):
            continue
        eik = re.sub(r"\D", "", str(row[col_eik] or "")) if (col_eik is not None and col_eik < len(row)) else ""
        reason = str(row[col_reason] or "").strip() if (col_reason is not None and col_reason < len(row)) else ""

        dt_accs = []
        kt_accs = []
        if col_expr is not None and col_expr < len(row):
            expr = str(row[col_expr] or "").strip()
            if "-" in expr:
                left, right = expr.split("-", 1)
                dt_accs = [_clean_acc(a) for a in left.split(";") if _clean_acc(a)]
                kt_accs = [_clean_acc(a) for a in right.split(";") if _clean_acc(a)]
        elif col_dt is not None and col_kt is not None:
            if col_dt < len(row) and col_kt < len(row):
                da = _clean_acc(row[col_dt])
                ka = _clean_acc(row[col_kt])
                if da:
                    dt_accs = [da]
                if ka:
                    kt_accs = [ka]

        if not dt_accs or not kt_accs:
            continue
        rows_scanned += 1

        # Purchase leg: Credit is 401* and Debit has expense/stock account (ignore 453* VAT and 501/503/509 settlements)
        if any(ka == "401" or ka.startswith("401/") for ka in kt_accs):
            for da in dt_accs:
                if da.startswith("453") or da.startswith(("501", "503", "509")):
                    continue
                if da.startswith(expense_prefixes):
                    _record(sup_stats, p_name, eik, da, reason)
                    break

        # Sale leg: Debit is 411* and Credit has revenue account
        elif any(da == "411" or da.startswith("411/") for da in dt_accs):
            for ka in kt_accs:
                if ka.startswith("453") or ka.startswith(("501", "503", "509")):
                    continue
                if ka.startswith(revenue_prefixes):
                    _record(cli_stats, p_name, eik, ka, reason)
                    break

    def _finalize(stats_dict):
        out = {}
        for k, st in stats_dict.items():
            best_name = st["names"].most_common(1)[0][0]
            best_acc = st["accounts"].most_common(1)[0][0]
            best_eik = st["eiks"].most_common(1)[0][0] if st["eiks"] else ""
            best_reason = st["reasons"].most_common(1)[0][0] if st["reasons"] else ""
            entry = {
                "official_name": best_name,
                "account": best_acc,
                "seen_count": sum(st["accounts"].values()),
            }
            if best_eik:
                entry["eik"] = best_eik
            if best_reason:
                entry["reason"] = best_reason
            out[best_name] = entry
        return out

    return {
        "suppliers": _finalize(sup_stats),
        "clients": _finalize(cli_stats),
        "rows_scanned": rows_scanned,
    }


def merge_learned_partners_into_memory(uic: str, company_name: str, learned: dict, coa: list = None) -> dict:
    """
    Обединява обучените доставчици и клиенти в `config/memory_<ЕИК>.json`,
    без да презаписва ръчно настроени правила.
    """
    uic_clean = re.sub(r"\D", "", str(uic or ""))
    if not uic_clean:
        return load_company_memory(uic)
    memory = load_company_memory(uic_clean)
    if coa and not memory.get("expense_rules_by_location"):
        memory = auto_bootstrap_memory_from_coa(uic_clean, company_name, coa)
    memory.setdefault("company_name", company_name)
    memory.setdefault("uic", uic_clean)
    sups = memory.setdefault("suppliers", {})
    clis = memory.setdefault("clients", {})

    existing_sup_keys = {k.lower().strip() for k in sups.keys()}
    added_s = 0
    for name, info in (learned.get("suppliers") or {}).items():
        if name.lower().strip() not in existing_sup_keys:
            sups[name] = info
            existing_sup_keys.add(name.lower().strip())
            added_s += 1

    existing_cli_keys = {k.lower().strip() for k in clis.keys()}
    added_c = 0
    for name, info in (learned.get("clients") or {}).items():
        if name.lower().strip() not in existing_cli_keys:
            clis[name] = info
            existing_cli_keys.add(name.lower().strip())
            added_c += 1

    if added_s or added_c:
        cfg_dir = os.path.join(BASE_DIR, "config")
        os.makedirs(cfg_dir, exist_ok=True)
        path = os.path.join(cfg_dir, f"memory_{uic_clean}.json")
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(memory, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    return memory


def resolve_partner_accounting(
    memory: dict,
    partner_name: str,
    vat_account: str = "453/1/2",
    fallback_account: str = "304/1/1",
    side: str = "purchase",
) -> dict:
    """
    Връща научената сметка, точното име в Microinvest и основанието за даден партньор и обект (по ДДС сметка).
    """
    pkey = normalize_partner_key(partner_name)
    bucket = memory.get("clients" if side == "sale" else "suppliers", {})
    rec = bucket.get(pkey)
    if not rec and pkey:
        # Substring fallback match (e.g. "СИМИТ 2013" vs "СИМИТ 2013")
        for k, v in bucket.items():
            if len(k) >= 5 and (k in pkey or pkey in k):
                rec = v
                break

    if not rec:
        return {
            "matched": False,
            "official_name": partner_name,
            "account": fallback_account,
            "reason": "продажба" if side == "sale" else "стока",
            "expected_payment": "unknown",
        }

    acc = rec.get("account_by_vat", {}).get(vat_account) or rec.get("default_account") or fallback_account
    return {
        "matched": True,
        "official_name": rec.get("official_name") or partner_name,
        "account": acc,
        "reason": rec.get("default_reason") or ("продажба" if side == "sale" else "стока"),
        "expected_payment": rec.get("default_payment", "unknown"),
    }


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
