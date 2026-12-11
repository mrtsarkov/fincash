"""Разбор сумм/дат, нормализация текста, устойчивые отпечатки транзакций."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime

from dateutil import parser as dtparser

NBSP = "\u00a0\u202f\u2009\u2007\u2060"

_DATE_FORMATS = (
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%d.%m.%y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
)

_LEGAL_FORMS = {
    "ooo", "ооо", "oao", "оао", "zao", "зао", "pao", "пао", "ao", "ао", "ip", "ип",
    "ltd", "llc", "inc", "jsc", "pjsc", "gmbh", "ooo.", "фл", "фл.", "ооо,",
}

_FEE_WORDS = ("комисси", "вознагражд", "плата за", "fee")


def strip_nbsp(text: str) -> str:
    for ch in NBSP:
        text = text.replace(ch, " ")
    return text


def parse_amount(raw) -> float | None:
    """'1 234,56' / '1,234.56' / '-1 234,56' / '(1234,56)' -> float."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if value == value else None  # отсечь NaN
    text = strip_nbsp(str(raw)).strip()
    if not text or text.lower() in {"nan", "none", "null", "-", "—"}:
        return None

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    text = text.replace("\u2212", "-")
    text = re.sub(r"(?i)\b(rub|rur|usd|eur|kzt|byn|руб|руб\.|коп)\b\.?", "", text)
    text = text.replace("₽", "").replace("$", "").replace("€", "")
    text = re.sub(r"\s+", "", text)
    if not text:
        return None

    sign = 1.0
    if text[0] in "+-":
        if text[0] == "-":
            sign = -1.0
        text = text[1:]
    if not text:
        return None

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):      # 1.234,56
            text = text.replace(".", "").replace(",", ".")
        else:                                       # 1,234.56
            text = text.replace(",", "")
    elif "," in text:
        if text.count(",") > 1:                     # 1,234,567 — разделитель тысяч
            text = text.replace(",", "")
        else:
            integer, _, frac = text.rpartition(",")
            text = f"{integer}.{frac}" if len(frac) in (1, 2) else text.replace(",", "")
    elif text.count(".") > 1:                       # 1.234.567
        text = text.replace(".", "")

    try:
        value = float(text)
    except ValueError:
        return None
    if negative:
        sign = -1.0
    return sign * value


def parse_dt(raw) -> datetime | None:
    """Дата/датавремя из выписки. Возвращает None, если не разобрали."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day)
    text = strip_nbsp(str(raw)).strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return dtparser.parse(text, dayfirst=True)
    except (ValueError, OverflowError, TypeError):
        return None


def normalize_text(text: str | None) -> str:
    """Мягкая нормализация: регистр, ё, пробелы, мусорная пунктуация. Для показа и поиска."""
    if not text:
        return ""
    value = strip_nbsp(str(text)).replace("ё", "е").replace("Ё", "Е").lower()
    value = re.sub(r"[\u2018\u2019\u201c\u201d«»\"']", " ", value)
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s*[|;•·]\s*", " ", value)
    return value.strip()


def squeeze(text: str | None) -> str:
    """Жёсткая нормализация для отпечатка: только буквы и цифры."""
    if not text:
        return ""
    value = normalize_text(text)
    value = re.sub(r"[^0-9a-zа-я]+", "", value)
    return value


def merchant_key(text: str | None) -> str:
    """Ключ мерчанта/контрагента: выкидываем юрформы, оставляем смысл."""
    if not text:
        return ""
    value = normalize_text(text)
    value = re.sub(r"[^0-9a-zа-я\s]+", " ", value)
    tokens = [tok for tok in value.split() if tok and tok not in _LEGAL_FORMS]
    value = " ".join(tokens)
    return value.strip()


def looks_like_fee(text: str | None) -> bool:
    value = normalize_text(text)
    return any(word in value for word in _FEE_WORDS)


def money(value: float | None, currency: str = "RUB", signed: bool = False) -> str:
    """Человекочитаемая сумма: 1 234,56 ₽."""
    if value is None:
        return "—"
    sign = "-" if value < 0 else ("+" if signed and value > 0 else "")
    body = f"{abs(value):,.2f}".replace(",", " ").replace(".", ",")
    symbol = {"RUB": "₽", "USD": "$", "EUR": "€"}.get(currency, currency)
    return f"{sign}{body} {symbol}".strip()


def transaction_fingerprint(
    account_id: str,
    op_date: str,
    amount: float,
    currency: str,
    purpose: str,
    balance_after: float | None,
    op_ts: str = "",
) -> str:
    """Отпечаток операции для дедупликации.

    Остаток после операции — самый сильный признак уникальности: он сдвигается
    на сумму операции, поэтому две разные операции почти никогда не совпадут
    по всем полям сразу. Если остатка нет, работаем по остальным полям
    (см. ingest: сравнение идёт как мультимножество внутри периода).
    """
    parts = [
        account_id,
        op_ts or op_date,
        f"{amount:.2f}",
        currency.upper(),
        squeeze(purpose),
        "" if balance_after is None else f"{balance_after:.2f}",
    ]
    blob = "\x1f".join(parts)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def short_hash(*parts: str) -> str:
    return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()


def file_sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def only_digits(text: str | None) -> str:
    return re.sub(r"\D+", "", text or "")
