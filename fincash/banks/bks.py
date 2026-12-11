"""БКС Банк: PDF-выписка по текущему счёту.

Особенности формата:
  * направления операции нет в знаке суммы: она попадает либо в колонку
    «Поступления», либо в «Списания». Колонку определяем по горизонтальной
    позиции суммы в layout-режиме извлечения текста;
  * описание операции многострочное (продолжения — без даты);
  * остатка после каждой операции нет, зато в шапке банк печатает
    входящий/исходящий остаток и итоги поступлений и списаний — по ним и
    проверяем, что разобрано всё;
  * номер счёта берётся из выписки (имя файла у таких выгрузок произвольное).
"""

from __future__ import annotations

import re
from pathlib import Path

from ..model import ParsedRow, ParseOutcome
from ..sources import pdf_page_texts
from ..textutil import only_digits, parse_amount, strip_nbsp

SKIP_RE = re.compile(
    r"^(Дата формирования выписки|Страница \d+ из \d+|Акционерное общество|Универсальная лицензия"
    r"|Выписка по счету за период|Входящий остаток|Всего поступлений|Всего списаний"
    r"|Дата проведения|Держатель|Карта\s|\S+\s+\*\d{4}\s|\(депозитам\)|Продолжение"
    r"|Остаток на конец|Итого)"
)

RECORD_START = re.compile(
    r"^(?P<date>\d{2}\.\d{2}\.\d{4})\s+(?P<time>\d{2}:\d{2}:\d{2})\s+(?P<body>.*)$"
)
# Строгая сумма: разделитель тысяч — один пробел/NBSP ровно между тройками цифр.
# Мягкий вариант («[\d\s]+[.,]\d{2}») склеивал число из описания с суммой из
# соседней колонки: «..., 600        600.00 RUB» превращалось в 600 600.00.
NUMBER = r"\d{1,3}(?:[ \u00a0]\d{3})*[.,]\d{2}"
AMOUNT_RE = re.compile(rf"(?P<amount>{NUMBER})\s*(?P<currency>RUB|USD|EUR)")
HEADER_LINE = re.compile(r"Поступления\s+Спис")
SECTION_OPERATIONS = "•Проведенные операции"
# Признак того, что описание операции оборвано и хвост относится к ней же
# (pypdf отдаёт перенесённые строки то после операции, то перед следующей).
CONTINUATION_TAIL = re.compile(
    r"(через|перевода|телефона|операци\w*|дата|\bв|\bи|\bс|\bпо|\bот|\bна|,|/|\()\s*$",
    re.IGNORECASE,
)
# Строки-осколки: ID перевода, отдельная дата, «1908.00, руб., ...». Это дубли
# уже прочитанного, в назначении они только мешают — не берём их вовсе.
FRAGMENT = re.compile(
    r"(\b\d{2}[./]\d{2}[./]\d{4}\b|\b[A-Z]\d{8,}[A-Z0-9]*\b|ID\s*=|\d+[.,]\d{2},\s*руб)",
    re.IGNORECASE,
)


def _grab(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text)
    return parse_amount(match.group(1)) if match else None


def _column_amount(matches: list) -> tuple[object | None, object | None]:
    """Сумма операции и колонка «Поступления/Списания» — две последние цифры строки."""
    if not matches:
        return None, None
    amount_match = matches[-2] if len(matches) >= 2 else matches[-1]
    return amount_match, matches[-1]


def _parse_header(head: str) -> dict:
    data: dict = {}
    number_match = re.search(r"\b(\d{20})\b", head)
    if number_match:
        data["account_number"] = number_match.group(1)

    for line in head.splitlines():
        if number_match and number_match.group(1) in line:
            before = line.split(number_match.group(1))[0]
            before = re.sub(r"(?i)по вкладам.*$", "", before)
            name = " ".join(before.split(" "))
            name = re.sub(r"\s{2,}.*$", "", name).strip()
            if len(name) >= 6 and re.search(r"[А-ЯЁ]{3,}", name):
                data["holder"] = name
            break

    period = re.search(r"с\s+(\d{2}\.\d{2}\.\d{4})\s+по\s+(\d{2}\.\d{2}\.\d{4})", head)
    if period:
        data["period_start"] = _iso(period.group(1))
        data["period_end"] = _iso(period.group(2))

    data["opening"] = _grab(rf"Входящий остаток\s+({NUMBER})", head)
    data["closing"] = _grab(rf"Исходящий остаток\s+({NUMBER})", head)
    data["income"] = _grab(rf"Всего поступлений\s+({NUMBER})", head)
    data["expense"] = _grab(rf"Всего списаний\s+({NUMBER})", head)

    currency = re.search(r"\b(RUB|USD|EUR)\b", head)
    data["currency"] = currency.group(1) if currency else "RUB"

    cards: list[str] = []
    for mask in re.findall(r"\*(\d{4})", head):
        value = "*" + mask
        if value not in cards:
            cards.append(value)
    data["cards"] = cards
    return data


def _iso(date_text: str) -> str:
    day, month, year = date_text.split(".")
    return f"{year}-{month}-{day}"


def parse(path: Path, profile, settings) -> ParseOutcome:
    outcome = ParseOutcome()
    try:
        texts = pdf_page_texts(path, layout=True)
    except Exception as error:  # noqa: BLE001 — причину показываем человеку
        outcome.quarantine.append((f"<не удалось прочитать PDF: {error}>", "ошибка чтения"))
        return outcome

    header = _parse_header(texts[0] if texts else "")
    outcome.account_hint = header.get("account_number", "")
    outcome.holder = header.get("holder", "")
    outcome.currency = header.get("currency", "RUB")
    outcome.period_start = header.get("period_start", "")
    outcome.period_end = header.get("period_end", "")
    outcome.cards = header.get("cards", [])
    outcome.totals = {key: header.get(key) for key in ("opening", "closing", "income", "expense")}

    anchors: tuple[int, int] | None = None
    current: dict | None = None
    records: list[ParsedRow] = []
    seen_first = False
    fallback_direction = 0
    section = ""          # текущий раздел выписки (операции бывают не во всех)
    skipped_sections = 0
    # pypdf в layout-режиме отдаёт строки-продолжения описания ПЕРЕД их операцией.
    # Поэтому копим их и приклеиваем к СЛЕДУЮЩЕЙ операции, а не к предыдущей.
    pending: list[str] = []

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        if current.get("amount") is None:
            outcome.quarantine.append((current["raw"][:300], "не найдена сумма операции"))
        else:
            records.append(_to_row(current, outcome))
        current = None

    for page_text in texts:
        for raw_line in page_text.splitlines():
            line = strip_nbsp(raw_line).rstrip()
            if not line.strip():
                continue
            stripped = line.strip()

            if HEADER_LINE.search(line):
                anchors = (line.find("Поступления"), line.find("Спис"))
                continue

            # Разделы выписки. Проведённые операции — только один из них;
            # «Зарезервированные средства банком» (холды) и «Задолженность перед
            # Банком» в итоги не входят, иначе суммы разъезжаются.
            if stripped.startswith("•"):
                flush()
                section = stripped
                pending = []
                continue
            if section and not section.startswith(SECTION_OPERATIONS):
                skipped_sections += 1
                continue

            if SKIP_RE.search(stripped):
                continue

            start = RECORD_START.match(stripped)
            if start:
                previous = current
                flush()
                seen_first = True
                body = start.group("body")
                matches = list(AMOUNT_RE.finditer(body))
                amount_match, column_match = _column_amount(matches)
                amount = None
                direction = None
                head = body[: amount_match.start()].strip() if amount_match is not None else body.strip()
                # Если у предыдущей операции описание оборвано, накопленные строки —
                # её продолжение; иначе они относятся к текущей операции.
                if pending and previous is not None and CONTINUATION_TAIL.search(previous.get("purpose") or ""):
                    if records:
                        records[-1].purpose = (records[-1].purpose + " " + " ".join(pending)).strip()[:500]
                        card_pending = re.search(r"\*(\d{4})", " ".join(pending))
                        if card_pending and not records[-1].card_mask:
                            records[-1].card_mask = "*" + card_pending.group(1)
                    pending = []
                purpose = (" ".join(pending) + " " + head).strip()
                pending = []
                if amount_match is not None:
                    amount = abs(parse_amount(amount_match.group("amount")) or 0.0)
                    offset = len(line) - len(body)
                    direction, used_fallback = _direction(column_match.start() + offset, anchors)
                    fallback_direction += 1 if used_fallback else 0
                current = {
                    "date": start.group("date"),
                    "time": start.group("time"),
                    "purpose": purpose,
                    "amount": amount,
                    "direction": direction,
                    "card": "",
                    "raw": stripped,
                }
                card = re.search(r"\*(\d{4})", purpose)
                if card:
                    current["card"] = "*" + card.group(1)
                continue

            if current is not None and current["amount"] is None:
                matches = list(AMOUNT_RE.finditer(line))
                amount_match, column_match = _column_amount(matches)
                if amount_match is not None:
                    current["amount"] = abs(parse_amount(amount_match.group("amount")) or 0.0)
                    current["direction"], _ = _direction(column_match.start(), anchors)
                    current["purpose"] = (
                        current["purpose"] + " " + line[: amount_match.start()].strip() + " " + " ".join(pending)
                    ).strip()
                    pending = []
                    continue

            if seen_first:
                if not FRAGMENT.search(stripped):
                    pending.append(stripped)
                    card = re.search(r"\*(\d{4})", stripped)
                    if card and current is not None and not current["card"]:
                        current["card"] = "*" + card.group(1)
                continue
            continue

    flush()
    for orphan in pending:
        outcome.quarantine.append((orphan[:300], "хвост описания без операции"))
    outcome.rows = records
    notes = []
    if fallback_direction:
        notes.append(f"направление по колонке не определилось {fallback_direction} раз — проверьте")
    if skipped_sections:
        notes.append(f"пропущено строк вне раздела операций: {skipped_sections}")
    outcome.note = "; ".join(notes)
    if not outcome.rows:
        outcome.quarantine.append((str(path.name), "ни одной операции не найдено — проверьте профиль банка"))
    return outcome


def _direction(position: int, anchors: tuple[int, int] | None) -> tuple[str, bool]:
    """Колонка «Поступления» / «Списания» по горизонтальной позиции суммы."""
    if anchors is None:
        return "out", True
    incoming, outgoing = anchors
    if outgoing > 0 and position >= outgoing:
        return "out", False
    if incoming >= 0 and position >= incoming:
        return "in", False
    midpoint = (incoming + outgoing) / 2 if (incoming >= 0 and outgoing > 0) else 0
    return ("out", True) if position > midpoint else ("in", True)


def _to_row(current: dict, outcome: ParseOutcome) -> ParsedRow:
    purpose = re.sub(r"\s{2,}", " ", current["purpose"]).strip()
    return ParsedRow(
        account_id="",
        op_date=_iso(current["date"]),
        op_ts=f"{_iso(current['date'])}T{current['time']}",
        value_date=_iso(current["date"]),
        amount=round(current["amount"], 2) * (-1 if current["direction"] == "out" else 1),
        currency=outcome.currency or "RUB",
        purpose=purpose[:500],
        card_mask=current.get("card", ""),
        raw_line=current["raw"][:400],
    )
