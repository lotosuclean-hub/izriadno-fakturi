r"""
Изрядно — Умен месечен регистър с автоматично маршрутизиране по ДАТА НА ФАКТУРАТА:
  - Фактури с дата от ОТВОРЕН месец -> натрупват се в otvoreni\<Кантора>\<ЕИК>\<Обект>\<YYYY-MM>\
  - Фактури с дата от вече ЗАТВОРЕН месец -> веднага се изпращат като отделен Допълнителен .xls файл!
  - Затваряне на месец (close_month_all) -> с 1 команда валидира, генерира финалните .xls за ВСИЧКИ фирми и обекти,
    качва ги в izriadno.com с тройна проверка, затваря месеца на сървъра и архивира в arhiv\.
"""
import io
import json
import os
import shutil
import urllib.error
import urllib.request
from datetime import datetime

import engine
import sync

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIR_OPEN = os.path.join(BASE_DIR, "otvoreni")
DIR_ARCHIVE = os.path.join(BASE_DIR, "arhiv")


def _check_month_status(server: str, company_id: int, location_id: int, year: int, month: int) -> str:
    url = f"{server.rstrip('/')}/api/admin/month-status/{company_id}/{location_id}/{year}/{month}"
    try:
        req = urllib.request.Request(url, headers=sync.admin_headers())
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data.get("status", "open")
    except Exception:
        return "open"


def _upload_monthly_xls(server: str, manifest: dict, year: int, month: int, file_type: str, filename: str, file_bytes: bytes, doc_count: int, is_supplementary: bool):
    fields = {
        "company_id": manifest["company_id"],
        "location_id": manifest["location_id"],
        "year": year,
        "month": month,
        "expected_uic": str(manifest["uic"]),
        "file_type": file_type,
        "doc_count": doc_count,
        "is_supplementary": "true" if is_supplementary else "false",
    }
    boundary, payload = sync.encode_multipart(fields, "file", filename, file_bytes)
    url = f"{server.rstrip('/')}/api/admin/upload-monthly-result"
    req = urllib.request.Request(
        url,
        data=payload,
        headers=sync.admin_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _open_folder_for(manifest: dict, year: int, month: int) -> str:
    acc = sync.safe_slug(manifest.get("accountant_username") or manifest.get("accountant_name") or "kantora")
    comp = f"{manifest['uic']}_{sync.safe_slug(manifest['company_name'])}"
    loc = f"{sync.safe_slug(manifest.get('location_code') or 'o1').upper()}_{sync.safe_slug(manifest['location_name'])}"
    period = f"{year}-{month:02d}"
    return os.path.join(DIR_OPEN, acc, comp, loc, period)


def route_and_record_invoices(manifest: dict, rows: list, file_type: str = "purchase_xls", chart_of_accounts=None, server: str = sync.DEFAULT_SERVER):
    """
    1. Пуска 6-степенния валидатор върху всички фактури.
    2. Групира всяка фактура СТРОГО по нейната собствена ДАТА (Година-Месец).
    3. Ако месецът е ОТВОРЕН -> натрупва в otvoreni\ (без дубликати).
    4. Ако месецът е ЗАТВОРЕН -> веднага качва отделен Допълнителен .xls файл в izriadno.com!
    """
    os.makedirs(DIR_OPEN, exist_ok=True)
    os.makedirs(DIR_ARCHIVE, exist_ok=True)

    # Step 1: 6-point mathematical & Chart of Accounts validation
    val = engine.validate_invoices(rows, own_uic=manifest.get("uic"), chart_of_accounts=chart_of_accounts)
    if not val["ok"]:
        raise ValueError("Валидацията откри грешки:\n" + "\n".join(val["errors"]))

    # Step 2: Group by invoice's own YYYY-MM date, respecting the company's vat_cutoff_day!
    # Rule:
    #   - Purchase invoices (Ф-ра) from a previous month arriving AFTER vat_cutoff_day
    #     (or older than 1 month) automatically roll into the current open accounting month!
    #   - Sales invoices and Credit Notes (КИ) from a prior month after vat_cutoff_day
    #     emit a loud warning so the accountant explicitly decides on VAT treatment.
    vat_cutoff_day = max(1, min(14, int(manifest.get("vat_cutoff_day") or 14)))
    today = datetime.now().date()
    cur_ym = (today.year, today.month)

    by_period = {}
    for r in rows:
        dt = engine._parse_bg_date(r.get("Дата на документа") or r.get("Дата"))
        if not dt:
            y, m = int(manifest["year"]), int(manifest["month"])
        else:
            y, m = dt.year, dt.month

        doc_type = str(r.get("Тип", "")).strip()
        if (y, m) < cur_ym:
            months_diff = (cur_ym[0] - y) * 12 + (cur_ym[1] - m)
            past_cutoff = (months_diff > 1) or (today.day > vat_cutoff_day)
            if past_cutoff:
                if file_type == "purchase_xls" and doc_type != "КИ":
                    print(
                        f"➡️ [ДДС срок {vat_cutoff_day}-то число] Покупка №{r.get('Документ')} ({r.get('Партньор')}, "
                        f"дата {dt.strftime('%d.%m.%Y') if dt else ''}) се прехвърля автоматично в {cur_ym[1]:02d}.{cur_ym[0]}"
                    )
                    y, m = cur_ym
                else:
                    print(
                        f"⚠️ [ВНИМАНИЕ — {doc_type or file_type} след ДДС срок {vat_cutoff_day}-то число] "
                        f"Документ №{r.get('Документ')} ({r.get('Партньор')}, дата {dt.strftime('%d.%m.%Y') if dt else ''}) "
                        f"е от предходен период {m:02d}.{y} — остава в оригиналния си период за решение от счетоводителя!"
                    )
        by_period.setdefault((y, m), []).append(r)

    results = []
    type_prefix = "Banka" if file_type == "bank_xls" else ("Prodajbi" if file_type == "sale_xls" else "Pokupki")

    for (inv_y, inv_m), period_rows in sorted(by_period.items()):
        status = _check_month_status(server, manifest["company_id"], manifest["location_id"], inv_y, inv_m)

        if status == "closed":
            # LATE INVOICE FOR ALREADY CLOSED MONTH -> Send immediately as separate Supplementary .xls!
            ts = datetime.now().strftime("%H%M%S")
            fname = f"Microinvest_{type_prefix}_{manifest['uic']}_{manifest['location_code']}_{inv_y}-{inv_m:02d}_Dopulnitelna_{ts}.xls"
            tmp_dir = os.path.join(DIR_ARCHIVE, "dopulnitelni", f"{manifest['uic']}_{manifest['location_code']}_{inv_y}-{inv_m:02d}")
            os.makedirs(tmp_dir, exist_ok=True)
            out_path = os.path.join(tmp_dir, fname)
            engine.save_as_model_xls(period_rows, out_path, export_period=f"{inv_y}-{inv_m:02d}")
            aud = engine.audit_microinvest_xls(out_path, chart_of_accounts=chart_of_accounts, file_type=file_type, expected_period=f"{inv_y}-{inv_m:02d}")
            if not aud["ok"]:
                raise ValueError(f"Одитът блокира допълнителен файл {fname}:\n" + "\n".join(aud["errors"]))

            with open(out_path, "rb") as fp:
                xls_bytes = fp.read()

            uniq_cnt = sum(1 for r in period_rows if not (str(r.get("Сметки", "")).startswith(("401-509", "401-501")) or str(r.get("Сметки", "")).endswith("-411")))
            resp = _upload_monthly_xls(
                server, manifest, inv_y, inv_m, file_type, fname, xls_bytes,
                doc_count=uniq_cnt or len(period_rows), is_supplementary=True
            )
            print(f"⚠️ [ЗАТВОРЕН {inv_m:02d}.{inv_y}] Изпратена ДОПЪЛНИТЕЛНА пратка ({len(period_rows)} бр.): {resp.get('message')}")
            results.append({"period": f"{inv_y}-{inv_m:02d}", "mode": "supplementary_sent", "count": len(period_rows), "filename": fname})
        else:
            # OPEN MONTH -> Accumulate cleanly in otvoreni\ (deduplicated by EIK + DocNum)
            open_dir = _open_folder_for(manifest, inv_y, inv_m)
            os.makedirs(open_dir, exist_ok=True)
            ledger_file = os.path.join(open_dir, f"ledger_{file_type}.json")

            existing_rows = []
            if os.path.exists(ledger_file):
                with open(ledger_file, "r", encoding="utf-8") as lf:
                    existing_rows = json.load(lf)

            existing_keys = {
                (str(x.get("Булстат/ЕИК", "")).strip(), str(x.get("Документ", "")).strip(), str(x.get("Сметки", "")).strip())
                for x in existing_rows
                if x.get("Булстат/ЕИК") and x.get("Документ")
            }

            added_now = 0
            for nr in period_rows:
                k = (str(nr.get("Булстат/ЕИК", "")).strip(), str(nr.get("Документ", "")).strip(), str(nr.get("Сметки", "")).strip())
                if k[0] and k[1] and k in existing_keys:
                    continue
                existing_rows.append(nr)
                if k[0] and k[1]:
                    existing_keys.add(k)
                added_now += 1

            with open(ledger_file, "w", encoding="utf-8") as lf:
                json.dump(existing_rows, lf, ensure_ascii=False, indent=2)

            # Save manifest & update live open .xls preview
            m_copy = dict(manifest)
            m_copy["year"] = inv_y
            m_copy["month"] = inv_m
            with open(os.path.join(open_dir, "manifest.json"), "w", encoding="utf-8") as mf:
                json.dump(m_copy, mf, ensure_ascii=False, indent=2)

            preview_xls = os.path.join(open_dir, f"OPEN_{type_prefix}_{manifest['uic']}_{manifest['location_code']}_{inv_y}-{inv_m:02d}.xls")
            engine.save_as_model_xls(existing_rows, preview_xls, export_period=f"{inv_y}-{inv_m:02d}")

            # Качваме живия преглед на отворения .xls като 'open_preview_xls' за Контролния доклад (не пипа Готови файлове!)
            if file_type == "purchase_xls":
                try:
                    with open(preview_xls, "rb") as _pfp:
                        _pbytes = _pfp.read()
                    _uniq_open = sum(1 for r in existing_rows if not (str(r.get("Сметки", "")).startswith(("401-509", "401-501")) or str(r.get("Сметки", "")).endswith("-411")))
                    _upload_monthly_xls(
                        server, manifest, inv_y, inv_m, "open_preview_xls",
                        os.path.basename(preview_xls), _pbytes,
                        doc_count=_uniq_open or len(existing_rows), is_supplementary=False,
                    )
                except Exception as _pe:
                    print(f"  [open_preview_xls warning] {_pe}")

            print(f"🟢 [ОТВОРЕН {inv_m:02d}.{inv_y}] Добавени {added_now} нови фактури (общо {len(existing_rows)} бр.) -> {open_dir}")
            results.append({"period": f"{inv_y}-{inv_m:02d}", "mode": "accumulated_open", "added": added_now, "total": len(existing_rows)})

    return results


def close_month_all(year: int, month: int, server: str = sync.DEFAULT_SERVER):
    """
    С 1 команда затваря месец YYYY-MM за ВСИЧКИ фирми и обекти:
      1. Генерира финалните валидирани .xls файлове от otvoreni\
      2. Качва ги в izriadno.com с тройна проверка
      3. Маркира месеца като ЗАТВОРЕН на сървъра за всички обекти
      4. Премества затворените папки в arhiv\
    """
    os.makedirs(DIR_OPEN, exist_ok=True)
    os.makedirs(DIR_ARCHIVE, exist_ok=True)
    target_period = f"{year}-{month:02d}"
    uploaded_count = 0
    any_failed = False

    for root, _, files in os.walk(DIR_OPEN):
        if os.path.basename(root) != target_period or "manifest.json" not in files:
            continue

        with open(os.path.join(root, "manifest.json"), "r", encoding="utf-8") as mf:
            manifest = json.load(mf)

        coa = None
        coa_path = os.path.join(root, "smetkoplan.json")
        if os.path.exists(coa_path):
            try:
                coa = json.load(open(coa_path, "r", encoding="utf-8"))
            except Exception:
                coa = None

        ledger_files = [f for f in files if f.startswith("ledger_") and f.endswith(".json")]
        all_ok = True
        for lf_name in ledger_files:
            file_type = lf_name[len("ledger_"):-len(".json")]
            with open(os.path.join(root, lf_name), "r", encoding="utf-8") as lf:
                rows = json.load(lf)
            if not rows:
                continue

            type_prefix = "Banka" if file_type == "bank_xls" else ("Prodajbi" if file_type == "sale_xls" else "Pokupki")
            final_name = f"Microinvest_{type_prefix}_{manifest['uic']}_{manifest['location_code']}_{target_period}_Mesechen.xls"
            final_path = os.path.join(root, final_name)
            engine.save_as_model_xls(rows, final_path, export_period=target_period)

            # Mandatory Pre-Upload Audit for purchases, sales & bank statements before releasing to accountant
            audit = engine.audit_microinvest_xls(final_path, chart_of_accounts=coa, file_type=file_type, expected_period=target_period)
            for w in audit.get("warnings", [])[:10]:
                print(f"[AUDIT WARNING] {final_name}: {w}")
            if not audit["ok"]:
                print(f"[BLOCKED BY AUDIT] {final_name} ({file_type}) НЕ е качен заради грешки:")
                for err in audit["errors"][:15]:
                    print(f"   - {err}")
                all_ok = False
                any_failed = True
                continue

            with open(final_path, "rb") as fp:
                xls_bytes = fp.read()

            uniq_cnt = sum(1 for r in rows if not (str(r.get("Сметки", "")).startswith(("401-509", "401-501")) or str(r.get("Сметки", "")).endswith("-411")))
            try:
                resp = _upload_monthly_xls(
                    server, manifest, year, month, file_type, final_name, xls_bytes,
                    doc_count=uniq_cnt or len(rows), is_supplementary=False
                )
                print(f"[OK] {resp.get('message')}")
                uploaded_count += 1
            except Exception as e:
                print(f"[ERROR] {manifest['company_name']} / {manifest['location_name']}: {e}")
                all_ok = False
                any_failed = True

        if all_ok:
            rel = os.path.relpath(root, DIR_OPEN)
            dst = os.path.join(DIR_ARCHIVE, "mesecni", rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                shutil.rmtree(dst)
            shutil.move(root, dst)
            print(f"  -> Архивиран месец: {dst}")

    if any_failed or uploaded_count == 0:
        print(f"⚠️ Месец {target_period} НЕ е затворен на сървъра (грешки: {any_failed}, качени файлове: {uploaded_count}). Оправете грешките и пуснете отново!")
        return

    # Mark month CLOSED globally across ALL locations on server ONLY when every file passed audit & upload
    close_url = f"{server.rstrip('/')}/api/admin/close-month/{year}/{month}"
    req = urllib.request.Request(close_url, data=b"", headers=sync.admin_headers(), method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        close_resp = json.loads(r.read().decode("utf-8"))
        print(f"🔒 {close_resp.get('message')} (Качени финални файлове: {uploaded_count})")
