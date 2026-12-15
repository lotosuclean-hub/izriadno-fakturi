r"""
Изрядно — Модул за тройна кръстосана верификация (0 лв. AI разход):
  1. Декодиране и 1:1 сверка с QR кода върху фактурите (Microinvest / odx.bg стандарт)
  2. Кръстосано засичане на фактурите с Банковото извлечение (+ списък с ЛИПСВАЩИ фактури)
  3. Генериране на Контролен протокол за 5-секундна сверка от счетоводителя
"""
import base64
import os
import re
from urllib.parse import urlparse, parse_qs


def _parse_amount(val) -> float:
    if val is None:
        return 0.0
    s = str(val).strip()
    if ";" in s:
        parts = [re.sub(r"\(.*?\)", "", p).strip() for p in s.split(";")]
        return round(sum(float(p.replace(",", ".").replace(" ", "")) for p in parts if p), 2)
    clean = re.sub(r"\(.*?\)", "", s).strip().replace(",", ".").replace(" ", "")
    try:
        return round(float(clean), 2)
    except ValueError:
        return 0.0


# ==================== 1. QR CODE DECODER & VERIFIER ====================
def decode_invoice_qr(image_path: str):
    """
    Чете QR кода от снимка на фактура (Microinvest / odx.bg Base64 стандарт).
    Връща dict с 100% машинни данни или None, ако на снимката няма QR код.
    """
    if not image_path or not os.path.exists(image_path):
        return None
    try:
        import zxingcpp
        from PIL import Image, ImageOps
    except ImportError:
        return None

    try:
        im = Image.open(image_path)
        im = ImageOps.exif_transpose(im)
        barcodes = zxingcpp.read_barcodes(im)
    except Exception:
        return None

    for bc in barcodes:
        txt = (bc.text or "").strip()
        if not txt:
            continue

        # Microinvest / odx.bg format: https://odx.bg/?Doc=<base64>
        if "odx.bg" in txt.lower() and "doc=" in txt.lower():
            qs = parse_qs(urlparse(txt).query)
            b64_val = (qs.get("Doc") or qs.get("doc") or [""])[0].strip()
            # Some generators append a trailing char or omit padding
            for trim in (0, 1, 2):
                candidate = b64_val[: len(b64_val) - trim] if trim else b64_val
                pad = "=" * ((4 - len(candidate) % 4) % 4)
                try:
                    raw = base64.b64decode(candidate + pad)
                    decoded = raw.decode("cp1251", errors="strict")
                    if "D:" in decoded and "F:" in decoded:
                        return _parse_odx_kv(decoded, raw_qr=txt)
                except Exception:
                    continue

        # Fallback: direct key:value text
        if "D:" in txt and "F:" in txt:
            return _parse_odx_kv(txt, raw_qr=txt)

    return None


def _parse_odx_kv(text: str, raw_qr: str = "") -> dict:
    kv = {}
    for line in text.splitlines():
        line = line.strip()
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip().upper()] = v.strip()

    pay_code = kv.get("N", "")
    payment_method = "cash" if pay_code == "1" else ("bank" if pay_code in ("2", "3") else "unknown")

    return {
        "source": "odx_qr",
        "doc_num": kv.get("D", ""),
        "date": kv.get("E", ""),
        "supplier_eik": re.sub(r"\s+", "", kv.get("F", "")),
        "buyer_eik": re.sub(r"\s+", "", kv.get("G", "")),
        "total": _parse_amount(kv.get("H") or kv.get("O")),
        "net": _parse_amount(kv.get("I")),
        "vat": _parse_amount(kv.get("J")),
        "payment_method": payment_method,
        "iban": re.sub(r"\s+", "", kv.get("P", "")).upper(),
        "supplier_name": kv.get("R", "").strip('" '),
        "supplier_vat": re.sub(r"\s+", "", kv.get("S", "")).upper(),
        "raw_qr": raw_qr,
    }


def verify_row_with_qr(row: dict, image_path: str) -> dict:
    """Сверява 1:1 разчетения ред от фактура с машинния QR код върху снимката."""
    qr = decode_invoice_qr(image_path)
    if not qr:
        return {"has_qr": False, "ok": True, "mismatches": [], "qr_data": None}

    mismatches = []
    r_doc = str(row.get("Документ", "")).strip()
    r_eik = re.sub(r"\s+", "", str(row.get("Булстат/ЕИК", "")))
    r_date = str(row.get("Дата", "")).strip()
    r_total = _parse_amount(row.get("Сума*"))

    if qr["doc_num"] and r_doc and qr["doc_num"] != r_doc:
        mismatches.append(f"Номер ф-ра: ред '{r_doc}' != QR '{qr['doc_num']}'")
    if qr["supplier_eik"] and r_eik and qr["supplier_eik"] != r_eik:
        mismatches.append(f"ЕИК: ред '{r_eik}' != QR '{qr['supplier_eik']}'")
    if qr["date"] and r_date and qr["date"] != r_date:
        mismatches.append(f"Дата: ред '{r_date}' != QR '{qr['date']}'")
    if qr["total"] > 0 and r_total > 0 and abs(qr["total"] - r_total) > 0.02:
        mismatches.append(f"Сума: ред {r_total:.2f} != QR {qr['total']:.2f}")

    return {
        "has_qr": True,
        "ok": len(mismatches) == 0,
        "mismatches": mismatches,
        "qr_data": qr,
    }


# ==================== 2. BANK STATEMENT CROSS-RECONCILIATION ====================
def reconcile_with_bank(invoice_rows: list, bank_rows: list) -> dict:
    """
    Кръстосано засичане между фактурите за покупки (по банка) и изходящите преводи към доставчици
    от банковото извлечение (ДСК / ЦКБ).
    Хваща:
      - 100% потвърдени по банка фактури
      - Разминавания в сума за един и същ номер на фактура
      - ЛИПСВАЩИ фактури (платено по банка, но няма качена снимка на фактура!)
    """
    # Filter purchase invoices
    invoices = [r for r in invoice_rows if str(r.get("Тип", "")).strip() == "Ф-ра"]

    # Filter outgoing supplier payments from bank rows (401-... or outgoing transfer to supplier)
    supplier_payments = []
    for b in bank_rows:
        acc = str(b.get("Сметки", "")).strip()
        if acc.startswith("401-") or acc.startswith("401/"):
            supplier_payments.append(b)

    matched = []
    amount_mismatches = []
    used_bank_indices = set()
    matched_invoice_indices = set()

    # Pass 1: Match by exact invoice number inside bank description / document
    for inv_idx, inv in enumerate(invoices):
        inv_num = str(inv.get("Документ", "")).strip()
        inv_num_short = inv_num.lstrip("0")
        inv_total = _parse_amount(inv.get("Сума*"))
        if not inv_num_short or len(inv_num_short) < 4:
            continue

        for b_idx, b in enumerate(supplier_payments):
            if b_idx in used_bank_indices:
                continue
            b_text = f"{b.get('Документ', '')} {b.get('Основание', '')} {b.get('Забележка', '')}"
            if inv_num in b_text or re.search(rf"\b0*{re.escape(inv_num_short)}\b", b_text):
                b_amt = _parse_amount(b.get("Сума*"))
                used_bank_indices.add(b_idx)
                matched_invoice_indices.add(inv_idx)
                if abs(inv_total - b_amt) <= 0.02:
                    matched.append({
                        "invoice_num": inv_num,
                        "partner": inv.get("Партньор", ""),
                        "amount": inv_total,
                        "bank_date": b.get("Дата", ""),
                        "match_type": "exact_invoice_num",
                    })
                else:
                    amount_mismatches.append({
                        "invoice_num": inv_num,
                        "partner": inv.get("Партньор", ""),
                        "invoice_amount": inv_total,
                        "bank_amount": b_amt,
                        "diff": round(inv_total - b_amt, 2),
                        "bank_date": b.get("Дата", ""),
                    })
                break

    # Pass 2: Match remaining by Partner name fragment + exact Amount (within 0.02)
    for inv_idx, inv in enumerate(invoices):
        if inv_idx in matched_invoice_indices:
            continue
        inv_total = _parse_amount(inv.get("Сума*"))
        inv_partner_words = [w for w in re.split(r"\W+", str(inv.get("Партньор", "")).upper()) if len(w) >= 4]
        for b_idx, b in enumerate(supplier_payments):
            if b_idx in used_bank_indices:
                continue
            b_amt = _parse_amount(b.get("Сума*"))
            if abs(inv_total - b_amt) <= 0.02:
                b_partner = f"{b.get('Партньор', '')} {b.get('Основание', '')}".upper()
                if any(w in b_partner for w in inv_partner_words):
                    used_bank_indices.add(b_idx)
                    matched_invoice_indices.add(inv_idx)
                    matched.append({
                        "invoice_num": str(inv.get("Документ", "")),
                        "partner": inv.get("Партньор", ""),
                        "amount": inv_total,
                        "bank_date": b.get("Дата", ""),
                        "match_type": "partner_and_amount",
                    })
                    break

    # Missing invoices: supplier bank payments with NO matching invoice photo!
    missing_invoices = []
    for b_idx, b in enumerate(supplier_payments):
        if b_idx not in used_bank_indices:
            missing_invoices.append({
                "bank_date": b.get("Дата", ""),
                "partner": b.get("Партньор", ""),
                "amount": _parse_amount(b.get("Сума*")),
                "reason": b.get("Основание", ""),
            })

    return {
        "ok": len(amount_mismatches) == 0,
        "matched": matched,
        "amount_mismatches": amount_mismatches,
        "missing_invoices": missing_invoices,
        "total_bank_supplier_payments": len(supplier_payments),
    }


# ==================== 3. ACCOUNTANT CONTROL REPORT ====================
def generate_control_report(
    invoice_rows: list,
    validation_res: dict = None,
    bank_reconcile_res: dict = None,
    qr_checks: list = None,
    company_name: str = "",
    uic: str = "",
    location_name: str = "",
    period: str = "",
    output_path: str = None,
) -> str:
    """
    Генерира Контролен протокол (за 5-секундна сверка от счетоводителя след импорт в Делта Pro).
    """
    inv_only = [r for r in invoice_rows if str(r.get("Тип", "")).strip() in ("Ф-ра", "ДИ", "КИ")]
    rko_only = [r for r in invoice_rows if str(r.get("Тип", "")).strip() in ("РКО", "ПКО")]

    total_sum = 0.0
    total_net = 0.0
    total_vat = 0.0
    cash_sum = 0.0
    bank_sum = 0.0

    for r in inv_only:
        s = _parse_amount(r.get("Сума*"))
        total_sum += s
        if "_net" in r and "_vat" in r:
            total_net += _parse_amount(r["_net"])
            total_vat += _parse_amount(r["_vat"])
        else:
            # Estimate 20% VAT breakdown if raw compound sum was given
            raw_s = str(r.get("Сума*", ""))
            if ";" in raw_s:
                parts = [re.sub(r"\(.*?\)", "", p).strip() for p in raw_s.split(";")]
                if len(parts) >= 2:
                    total_net += _parse_amount(parts[0])
                    total_vat += _parse_amount(parts[1])
            else:
                est_net = round(s / 1.20, 2)
                total_net += est_net
                total_vat += round(s - est_net, 2)

        note_low = str(r.get("Забележка", "")).lower()
        if r.get("_payment") == "cash" or "в брой" in note_low:
            cash_sum += s
        else:
            bank_sum += s

    lines = [
        "================================================================",
        "         САЛДОПРО — КОНТРОЛЕН ПРОТОКОЛ ЗА СЧЕТОВОДИТЕЛЯ          ",
        "================================================================",
        f"Фирма:   {company_name} (ЕИК: {uic})",
        f"Обект:   {location_name}",
        f"Период:  {period}",
        "----------------------------------------------------------------",
        f"Общо фактури:               {len(inv_only)} бр.",
        f"Автоматични РКО/ПКО (брой): {len(rko_only)} бр.",
        f"Данъчна основа:             {total_net:.2f} EUR",
        f"ДДС (20%):                  {total_vat:.2f} EUR",
        f"ОБЩО С ДДС:                 {total_sum:.2f} EUR",
        f"  • В брой:                 {cash_sum:.2f} EUR",
        f"  • По банка:               {bank_sum:.2f} EUR",
        "----------------------------------------------------------------",
    ]

    if validation_res:
        lines.append(f"6-СТЕПЕННА ВАЛИДАЦИЯ: {validation_res.get('summary', '')}")
        for e in validation_res.get("errors", []):
            lines.append(f"  ❌ {e}")
        for w in validation_res.get("warnings", []):
            lines.append(f"  ⚠️ {w}")

    if qr_checks:
        qr_found = [q for q in qr_checks if q.get("has_qr")]
        qr_ok = [q for q in qr_found if q.get("ok")]
        lines.append(f"QR ВЕРИФИКАЦИЯ: {len(qr_ok)}/{len(qr_found)} фактури с QR код 100% машинно потвърдени")
        for q in qr_found:
            if not q.get("ok"):
                lines.append(f"  ❌ QR разминаване: {', '.join(q.get('mismatches', []))}")

    if bank_reconcile_res:
        m = bank_reconcile_res.get("matched", [])
        mm = bank_reconcile_res.get("amount_mismatches", [])
        miss = bank_reconcile_res.get("missing_invoices", [])
        lines.append("----------------------------------------------------------------")
        lines.append(f"БАНКОВО ЗАСИЧАНЕ: {len(m)} потвърдени | {len(mm)} разминавания | {len(miss)} ЛИПСВАЩИ фактури")
        for x in mm:
            lines.append(f"  ❌ РАЗМИНАВАНЕ: Ф-ра №{x['invoice_num']} ({x['partner']}) — Фактура: {x['invoice_amount']:.2f} vs Банка: {x['bank_amount']:.2f} (разлика {x['diff']:+.2f})")
        if miss:
            lines.append("  ⚠️ ЛИПСВАЩИ ФАКТУРИ (има банков превод, но липсва снимка в папката):")
            for x in miss:
                lines.append(f"     • {x['bank_date']} | {x['partner']} | {x['amount']:.2f} EUR | {x['reason']}")

    lines.append("================================================================")
    report_text = "\n".join(lines)

    if output_path:
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(report_text + "\n")
    return report_text
