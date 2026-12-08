"""
Jev (TypeSafe AI "System One") — НЕАКТИВЕН ПО ПОДРАЗБИРАНЕ адаптер за:
  1. Бърза класификация на счетоводни сметки за нови/непознати доставчици (`classify_account`)
  2. Смислова одиторска проверка с калибрирана увереност (`audit_semantic_risk`)

Активира се ЕДИНСТВЕНО когато в `.env` (или средата) са зададени:
  JEV_ENABLED=true
  TYPESAFE_API_KEY=<вашият ключ от TypeSafe AI>

Докато `JEV_ENABLED` е `false` или ключът е празен, модулът НЕ прави никакви
мрежови заявки, НЕ изисква външни библиотеки и НЕ променя текущата работа на „Изрядно“.
"""
import json
import os
import urllib.error
import urllib.request

DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-latest"
DEFAULT_MIN_CONFIDENCE = 0.85


def _get_api_key() -> str:
    key = (os.environ.get("TYPESAFE_API_KEY") or os.environ.get("JEV_API_KEY") or "").strip()
    if not key or "SLOZHI_" in key or "YOUR_" in key:
        return ""
    return key


def is_enabled() -> bool:
    """Връща True само ако Jev е изрично включен (`JEV_ENABLED=true`) и има валиден API ключ."""
    flag = (os.environ.get("JEV_ENABLED") or "false").strip().lower()
    if flag not in ("1", "true", "yes", "on"):
        return False
    return bool(_get_api_key())


def _get_min_confidence(override: float = None) -> float:
    if override is not None:
        return float(override)
    try:
        return float(os.environ.get("JEV_MIN_CONFIDENCE") or DEFAULT_MIN_CONFIDENCE)
    except ValueError:
        return DEFAULT_MIN_CONFIDENCE


def _call_system_one(state: str, questions: dict, timeout: int = 15) -> dict:
    """Извиква TypeSafe AI System One REST API (чист stdlib urllib, без външни пакети)."""
    api_key = _get_api_key()
    endpoint = (os.environ.get("JEV_ENDPOINT") or DEFAULT_ENDPOINT).strip()
    model = (os.environ.get("JEV_MODEL") or DEFAULT_MODEL).strip()

    payload = {
        "model": model,
        "state": state,
        "questions": questions,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_choice(answer_obj) -> tuple:
    """Извлича (chosen_key, confidence) независимо от дребни разлики в JSON формата."""
    if not isinstance(answer_obj, dict):
        return (str(answer_obj) if answer_obj else None, 0.0)
    choice = answer_obj.get("choice") or answer_obj.get("value") or answer_obj.get("answer")
    conf = answer_obj.get("confidence") or answer_obj.get("probability") or 0.0
    if not conf and isinstance(answer_obj.get("probabilities"), dict) and choice in answer_obj["probabilities"]:
        conf = answer_obj["probabilities"][choice]
    try:
        conf = float(conf)
    except (TypeError, ValueError):
        conf = 0.0
    return (choice, conf)


def _extract_noul_prob(answer_obj) -> float:
    """Извлича вероятността (0.0..1.0) за положителен ('yes'/'true') отговор от Noul въпрос."""
    if isinstance(answer_obj, (int, float)):
        return float(answer_obj)
    if not isinstance(answer_obj, dict):
        return 0.0
    for k in ("probability", "prob", "yes", "true", "score", "confidence"):
        if k in answer_obj and answer_obj[k] is not None:
            try:
                return float(answer_obj[k])
            except (TypeError, ValueError):
                pass
    return 0.0


def classify_account(
    partner_name: str,
    description: str,
    candidate_accounts: dict,
    side: str = "purchase",
    min_confidence: float = None,
) -> dict:
    """
    Класифицира непознат доставчик/банков ред към една от подадените счетоводни сметки.
    `candidate_accounts` е dict: {"304/1/1": "Стоки за продажба", "602/1": "Външни услуги", ...}
    """
    if not is_enabled() or not candidate_accounts:
        return {
            "enabled": False,
            "account": None,
            "confidence": 0.0,
            "auto_approve": False,
        }

    threshold = _get_min_confidence(min_confidence)
    state = (
        f"Bulgarian accounting ({side}).\n"
        f"Counterparty: {partner_name}\n"
        f"Description / context: {description or 'N/A'}"
    )
    questions = {
        "account": {
            "type": "choice",
            "instructions": "Select the most appropriate Bulgarian chart-of-accounts code for this entry.",
            "criteria": {str(k): str(v) for k, v in candidate_accounts.items()},
        }
    }
    try:
        raw = _call_system_one(state, questions)
        answers = raw.get("answers") or raw
        chosen, conf = _extract_choice(answers.get("account"))
        return {
            "enabled": True,
            "account": chosen,
            "confidence": round(conf, 4),
            "auto_approve": bool(chosen and conf >= threshold),
            "raw": raw,
        }
    except Exception as e:
        # Fail-safe: никога не чупи обработката, ако Jev API е недостъпен
        return {
            "enabled": True,
            "account": None,
            "confidence": 0.0,
            "auto_approve": False,
            "error": str(e),
        }


def audit_semantic_risk(
    parsed_invoice: dict,
    chosen_account: str,
    account_label: str = "",
    min_pass_confidence: float = None,
) -> dict:
    """
    Смислов одит (Guardrail) преди експорт към Microinvest .xls:
      - Пасва ли избраната сметка на доставчика и естеството на документа?
      - Прилича ли на проформа/оферта вместо данъчна фактура?
      - Има ли счетоводна аномалия, която изисква човешки преглед?
    """
    if not is_enabled():
        return {
            "enabled": False,
            "passed": True,
            "needs_review": False,
            "confidence": 1.0,
            "reasons": [],
        }

    threshold = _get_min_confidence(min_pass_confidence)
    state = (
        f"Bulgarian invoice accounting entry check:\n"
        f"Direction: {parsed_invoice.get('direction', 'purchase')}\n"
        f"Doc type: {parsed_invoice.get('doc_type', 'Ф-ра')}\n"
        f"Partner: {parsed_invoice.get('partner_name', '')} (EIK: {parsed_invoice.get('partner_eik', '')})\n"
        f"Date: {parsed_invoice.get('date', '')} | Total: {parsed_invoice.get('total_amount', 0)} EUR\n"
        f"Proposed account: {chosen_account} ({account_label})\n"
        f"Notes/Hint: {parsed_invoice.get('category_hint', '')} {parsed_invoice.get('notes', '')}"
    )
    questions = {
        "account_matches": {
            "type": "noul",
            "instructions": "The proposed accounting account semantically matches this supplier and transaction type.",
        },
        "is_non_invoice": {
            "type": "noul",
            "instructions": "This document appears to be a proforma, quote, or delivery note rather than a valid tax invoice.",
        },
        "needs_human_review": {
            "type": "noul",
            "instructions": "This accounting entry contains an anomaly or ambiguity that requires a human accountant to review.",
        },
    }
    try:
        raw = _call_system_one(state, questions)
        answers = raw.get("answers") or raw
        p_match = _extract_noul_prob(answers.get("account_matches"))
        p_non_inv = _extract_noul_prob(answers.get("is_non_invoice"))
        p_review = _extract_noul_prob(answers.get("needs_human_review"))

        reasons = []
        if p_match < threshold:
            reasons.append(f"Ниска увереност за сметка {chosen_account} ({p_match * 100:.0f}%)")
        if p_non_inv >= 0.50:
            reasons.append(f"Риск документът да е проформа/нефактура ({p_non_inv * 100:.0f}%)")
        if p_review >= 0.50:
            reasons.append(f"Jev препоръчва преглед от счетоводител ({p_review * 100:.0f}%)")

        return {
            "enabled": True,
            "passed": len(reasons) == 0,
            "needs_review": len(reasons) > 0,
            "confidence": round(p_match, 4),
            "reasons": reasons,
            "raw": raw,
        }
    except Exception as e:
        return {
            "enabled": True,
            "passed": True,
            "needs_review": False,
            "confidence": 0.0,
            "reasons": [],
            "error": str(e),
        }
