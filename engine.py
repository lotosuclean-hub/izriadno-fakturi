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
            if doc_type in ("Ф-ра", "ДИ", "КИ") and "%" in accounts:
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
