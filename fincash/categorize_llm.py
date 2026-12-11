"""Категоризация непонятных операций через LLM.

Режимы (config/llm.toml):
  external — облачная модель (по умолчанию). Уходят ТОЛЬКО назначения платежей
             и MCC, всё похожее на реквизиты маскируется;
  local    — модель на этой же машине;
  agent    — без ключей: запрос выгружается в JSON-файл, ответ вносится обратно
             (удобно, когда «внешняя LLM» — это агент/чат под рукой);
  off      — не использовать.

Каждый вызов пишется в таблицу llm_calls: всегда можно посмотреть, что именно
ушло наружу и что вернулось.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from . import db

USER_AGENT = "fincash/0.1 (+local cash-flow analysis)"

DIGIT_RUN = re.compile(r"\d[\d\s\-]{6,}\d")
PHONE = re.compile(r"\+?\d[\d\s\-()]{8,}\d")

SYSTEM_PROMPT = (
    "Ты финансовый аналитик. Тебе дают назначения банковских операций клиента и список "
    "разрешённых категорий. Для каждой операции выбери РОВНО ОДНУ категорию строго из списка. "
    "Если данных не хватает — верни \"Без категории\" и confidence ниже 0.5. "
    "Не выдумывай новых категорий. Отвечай только JSON."
)


def mask_text(text: str, settings=None) -> str:
    """Убираем из текста всё, что похоже на реквизиты."""
    if not text:
        return ""
    value = str(text)
    if settings is not None:
        for name in settings.own_names:
            if name and name in value:
                value = value.replace(name, "<ВЛАДЕЛЕЦ>")
        for number in settings.own_accounts:
            digits = re.sub(r"\D", "", number)
            if len(digits) >= 6:
                value = re.sub(re.escape(number), "<СЧЁТ>", value)
                value = value.replace(digits, "<СЧЁТ>")
    value = PHONE.sub("<ТЕЛЕФОН>", value)
    value = DIGIT_RUN.sub(lambda match: mask_digits(match.group(0)), value)
    for card in re.findall(r"\*(\d{4})", value):
        value = value.replace(f"*{card}", "*XXXX")
    return value


def mask_digits(chunk: str) -> str:
    digits = re.sub(r"\D", "", chunk)
    if len(digits) < 7:
        return chunk
    if len(digits) <= 8:
        return "*" * (len(digits) - 4) + digits[-4:]
    return digits[:2] + "…" + digits[-4:]


def build_prompt(items: list[dict], categories: list[str], send_context: str = "purpose") -> list[dict]:
    """items: [{'key': ..., 'purpose': ..., 'mcc': ..., 'direction': ...}]"""
    lines = []
    for index, item in enumerate(items, start=1):
        purpose = item.get("purpose", "")
        if send_context == "full":
            extras = []
            if item.get("mcc"):
                extras.append(f"MCC {item['mcc']}")
            if item.get("direction"):
                extras.append("списание" if item["direction"] == "out" else "поступление")
            if extras:
                purpose = f"{purpose} [{', '.join(extras)}]"
        lines.append(f"{index}. {purpose}")
    categories_text = ", ".join(categories)
    user = (
        "Разрешённые категории:\n"
        f"{categories_text}\n\n"
        "Операции (по одной в строке):\n"
        + "\n".join(lines)
        + "\n\nВерни JSON строго такого вида:\n"
        '{"items": [{"n": 1, "category": "<категория из списка>", "confidence": 0.0}]}'
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _post_json(url: str, payload: dict, api_key: str, timeout: int) -> tuple[int, str]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key or 'none'}",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        return error.code, body
    except Exception as error:  # noqa: BLE001 — сетевые сбои бывают разные
        return 0, f"{type(error).__name__}: {error}"


def call_llm(messages: list[dict], cfg, conn=None, settings=None) -> tuple[bool, str]:
    """Один вызов модели. Возвращает (успех, текст ответа)."""
    if not cfg or not cfg.base_url or not cfg.model:
        return False, "LLM не настроена (config/llm.toml)"

    payload = {
        "model": cfg.model,
        "messages": messages,
        "temperature": 0,
        # reasoning-модели тратят львиную долю лимита на размышления, и при
        # маленьком max_tokens ответ приходит с пустым content.
        "max_tokens": 8000 if cfg.label == "external" else 4000,
    }
    if cfg.label == "external":
        payload["response_format"] = {"type": "json_object"}

    endpoint = f"{cfg.base_url}/chat/completions"
    status, body = _post_json(endpoint, payload, cfg.api_key, cfg.timeout_sec)

    sent_log = json.dumps(messages, ensure_ascii=False)[:20000]
    ok = status == 200
    content = ""
    error_text = None
    if ok:
        try:
            data = json.loads(body)
            message = (data.get("choices") or [{}])[0].get("message") or {}
            content = message.get("content") or ""
            if not content.strip():
                # Иногда модель «додумывает» и JSON остаётся в reasoning_content.
                reasoning = message.get("reasoning_content") or ""
                if reasoning.strip():
                    content = reasoning
                    error_text = "ответ взят из reasoning_content"
                else:
                    ok = False
                    error_text = "пустой ответ модели (content пустой, возможно мало max_tokens)"
        except (ValueError, TypeError, IndexError) as error:
            ok = False
            error_text = f"не разобрали JSON ответа: {error}"
    else:
        error_text = f"HTTP {status}: {body[:500]}"

    if conn is not None:
        conn.execute(
            """INSERT INTO llm_calls (mode, model, endpoint, sent, received, ok, error, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (cfg.label, cfg.model, endpoint, sent_log, (content or body)[:20000],
             1 if ok else 0, error_text, db.now_iso()),
        )
        conn.commit()
    return ok, content if ok else (error_text or "")


def parse_suggestions(content: str, items: list[dict], categories: list[str]) -> dict[str, dict]:
    """Разбор ответа модели в {key: {'category':..., 'confidence':...}}."""
    if not content:
        return {}
    text = content.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return {}
    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return {}
    allowed = set(categories)
    result: dict[str, dict] = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        try:
            number = int(entry.get("n"))
        except (TypeError, ValueError):
            continue
        if not 1 <= number <= len(items):
            continue
        category = str(entry.get("category", "")).strip()
        if category not in allowed:
            continue
        try:
            confidence = float(entry.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        result[items[number - 1]["key"]] = {
            "category": category,
            "confidence": max(0.0, min(1.0, confidence)),
        }
    return result


def suggest_categories(conn, settings, items: list[dict]) -> tuple[dict[str, dict], str]:
    """Подсказки категорий. Возвращает (результат, описание режима/ошибки).

    Группы отправляем партиями: так модель меньше «рассуждает», и JSON
    не обрезается по лимиту токенов.
    """
    if not items:
        return {}, "нет операций для разбора"
    cfg = settings.llm
    if not cfg.enabled:
        return {}, "LLM выключена (config/llm.toml: mode = off)"
    if cfg.mode == "agent":
        return {}, "режим agent: используйте export/import (см. cli llm-export / llm-import)"

    items = items[: cfg.max_purposes]
    categories = settings.category_names()
    batch_size = 12 if cfg.label == "external" else 6
    note = f"{cfg.label}:{cfg.model}"
    result: dict[str, dict] = {}
    errors: list[str] = []
    batches = [items[index:index + batch_size] for index in range(0, len(items), batch_size)]

    for batch in batches:
        masked = [
            {
                "key": item["key"],
                "purpose": mask_text(item.get("purpose", ""), settings),
                "mcc": item.get("mcc", ""),
                "direction": item.get("direction", ""),
            }
            for item in batch
        ]
        messages = build_prompt(masked, categories, cfg.send_context)
        ok, body = call_llm(messages, cfg, conn=conn)
        if ok:
            result.update(parse_suggestions(body, masked, categories))
            continue
        errors.append(body[:120])
        # одна неудачная партия не должна отменять остальные
    if result:
        return result, note
    if settings.llm_fallback_local and settings.llm_fallback_local.enabled and _reachable(settings.llm_fallback_local):
        for batch in batches:
            masked = [
                {"key": item["key"], "purpose": mask_text(item.get("purpose", ""), settings),
                 "mcc": item.get("mcc", ""), "direction": item.get("direction", "")}
                for item in batch
            ]
            messages = build_prompt(masked, categories, cfg.send_context)
            ok_local, body_local = call_llm(messages, settings.llm_fallback_local, conn=conn)
            if ok_local:
                result.update(parse_suggestions(body_local, masked, categories))
        if result:
            return result, f"external не ответил, сработал {settings.llm_fallback_local.label}"
    return {}, f"{note}: ошибка — {'; '.join(errors)[:200] or 'нет ответа'}"


def _reachable(cfg, timeout: int = 3) -> bool:
    """Быстрая проверка, что локальный сервер вообще поднят (иначе не ждём минуты)."""
    import urllib.request

    try:
        request = urllib.request.Request(f"{cfg.base_url}/models",
                                         headers={"Authorization": f"Bearer {cfg.api_key or 'none'}"})
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except Exception:  # noqa: BLE001
        return False


def export_request(settings, items: list[dict], path) -> int:
    """Режим agent: выгружаем запрос в файл, чтобы отдать внешней LLM."""
    masked = [
        {
            "key": item["key"],
            "purpose": mask_text(item.get("purpose", ""), settings),
            "mcc": item.get("mcc", ""),
            "direction": item.get("direction", ""),
        }
        for item in items
    ]
    categories = settings.category_names()
    payload = {
        "instructions": (
            "Выбери для каждой операции ровно одну категорию из списка allowed_categories. "
            "Ответ положи в reports/llm_response.json в виде "
            '{"items": [{"key": "<key из запроса>", "category": "...", "confidence": 0.0}]}'
        ),
        "allowed_categories": categories,
        "operations": masked,
    }
    from pathlib import Path

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(masked)


def import_response(settings, items: list[dict], path) -> dict[str, dict]:
    """Режим agent: читаем ответ внешней LLM из файла."""
    from pathlib import Path

    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    allowed = set(settings.category_names())
    result: dict[str, dict] = {}
    for entry in data.get("items", []) if isinstance(data, dict) else []:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key", "")).strip()
        category = str(entry.get("category", "")).strip()
        if not key or category not in allowed:
            continue
        try:
            confidence = float(entry.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        result[key] = {"category": category, "confidence": max(0.0, min(1.0, confidence))}
    return result
