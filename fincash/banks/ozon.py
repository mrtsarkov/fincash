"""Озон Банк: PDF-справка «О движении средств» (pypdf, extraction_mode="layout").

Формат файла (проверено на реальной справке Ф-2026-37639428, 43 страницы):

    шапка (только на 1-й странице):
        Владелец: Иванова Анна Сергеевна
        Номер лицевого счёта: № 40914810000000000000, открыт 28.10.2024
        Период выписки: 01.01.2026 – 14.10.2026
        Валюта: РОССИЙСКИЙ РУБЛЬ
        Входящий остаток: 686.35 ₽
    колонки: «Дата операции | Документ | Назначение платежа | Сумма операции
              (Российские рубли) | Валюта»
    запись:
        14.10.2026 12:45:38     1423455370      Оплата товаров по            - 1 177.07 ₽   - 1 177.07 ₽
                                0               карте 0001 сумма 1177.07
                                                в DOSTAVKA
                                                ...
    итоги (последняя страница):
        Итого зачислений за период: 674 086.97 ₽
        Итого списаний за период: 648 091.38 ₽
        Исходящий остаток: 26 681.94 ₽

Особенности, из-за которых общий разбор PDF не подходит:

* номер документа 10–11 знаков и часто переносится: хвост (1–4 цифры) уезжает
  в начало первой строки продолжения, в колонку «Документ». Хвост склеиваем с
  номером, остаток строки — в назначение;
* назначение многострочное, суммы стоят в двух колонках и всегда в конце
  первой строки записи (знак «+»/«-»/«−» перед числом, «₽» после);
* на каждой странице снизу одинокая цифра — номер страницы, а не операция;
* остаток после операции банк не печатает (balance_after = None), зато печатает
  входящий/исходящий остаток и итоги — по ним и сходимся.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..model import ParsedRow, ParseOutcome
from ..textutil import normalize_text, only_digits, parse_amount, parse_dt, strip_nbsp

# --- регулярки -------------------------------------------------------------

# «14.10.2026 09:20:10» — начало записи
DATETIME_HEAD = re.compile(r"^\s*(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}:\d{2})\s*(.*)$")
# «1422897426      Оплата товаров по» — колонка документа, затем назначение
DOC_COLUMN = re.compile(r"^\s*(\d{4,20})(?:\s{2,}|\s*$)(.*)$")
# две суммы в конце строки: знак + число + «₽»
AMOUNTS_TAIL = re.compile(
    r"([+\-\u2212])\s*(\d[\d\s]*[.,]\d{2})\s*₽\s+([+\-\u2212])\s*(\d[\d\s]*[.,]\d{2})\s*₽\s*$"
)
# перенесённый хвост номера документа: 1–4 цифры в колонке «Документ»
TAIL_DOC = re.compile(r"^(\s+)(\d{1,4})(?=\s{2,}\S|$)")

# шапка
HOLDER_RE = re.compile(r"^\s*Владелец:\s*(.+?)\s*$")
ACCOUNT_RE = re.compile(r"Номер лицевого сч[её]та:\s*№?\s*([\d\s]+)")
PERIOD_RE = re.compile(r"Период выписки:\s*(\d{2}\.\d{2}\.\d{4})\s*[–—-]\s*(\d{2}\.\d{2}\.\d{4})")
CURRENCY_RE = re.compile(r"^\s*Валюта:\s*(.+?)\s*$")
OPENING_RE = re.compile(r"Входящий остаток:\s*([\d\s]*[.,]\d{2})")
# итоги — ищем по всему документу (обычно последняя страница)
TOTAL_IN_RE = re.compile(r"Итого зачислений за период:\s*([\d\s]*[.,]\d{2})")
TOTAL_OUT_RE = re.compile(r"Итого списаний за период:\s*([\d\s]*[.,]\d{2})")
CLOSING_RE = re.compile(r"Исходящий остаток:\s*([\d\s]*[.,]\d{2})")

# валюта счёта
CURRENCY_KEYWORDS = (
    ("РОССИЙСКИЙ РУБЛЬ", "RUB"), ("РУБЛЬ", "RUB"), ("RUB", "RUB"), ("RUR", "RUB"),
)

# маска карты: «карте 0001» / «карты 0001» / «карту 0001»
CARD_RE = re.compile(r"карт[аеуы]?\s*№?\s*(\d{4,6})")

# сколько строк в конце страницы считаем зоной колонтитула
FOOTER_ZONE = 3

# дата операции внутри описания («... дата 2026-10-14 время 12:45:37»)
VALUE_DATE_RE = re.compile(r"дата\s+(\d{4}-\d{2}-\d{2})")


def _clean(text: str) -> str:
    """Пробелы/NBSP -> один пробел, обрезаем края."""
    return re.sub(r"\s+", " ", strip_nbsp(text or "")).strip()


def _footer_indexes(lines: list[str], page_number: int) -> set[int]:
    """Индексы строк-колонтитулов: одинокая цифра номера страницы внизу листа."""
    skip: set[int] = set()
    nonempty = [i for i, line in enumerate(lines) if line.strip()]
    if not nonempty:
        return skip
    for index in nonempty[-FOOTER_ZONE:]:
        token = lines[index].strip()
        if token.isdigit() and len(token) <= 3:
            if int(token) == page_number:
                skip.add(index)
            elif page_number <= 1:
                # одностраничный документ: сверять не с чем, но цифра всё равно колонтитул
                skip.add(index)
    return skip


def _is_footer_start(stripped: str) -> bool:
    """Начался блок итогов/подписи — операции в документе закончились.

    Иначе подпись и служебная приписка приклеятся к назначению последней записи.
    """
    if TOTAL_IN_RE.search(stripped) or TOTAL_OUT_RE.search(stripped) or CLOSING_RE.search(stripped):
        return True
    low = normalize_text(stripped)
    return low.startswith("с уважением") or "справка сформирована автоматически" in low


def _head_row(text: str):
    """Разобрать первую строку записи.

    Возвращает (moment, doc_number, purpose_first, amount) или None, если строка
    не похожа на запись / суммы не сошлись.
    """
    head = DATETIME_HEAD.match(text)
    if head is None:
        return None
    moment = parse_dt(head.group(1))
    if moment is None:
        return None
    body = head.group(2).rstrip()
    amounts = AMOUNTS_TAIL.search(body)
    if amounts is None:
        return None
    left = parse_amount(f"{amounts.group(1)}{amounts.group(2)}")
    right = parse_amount(f"{amounts.group(3)}{amounts.group(4)}")
    if left is None or right is None or abs(abs(left) - abs(right)) > 0.005:
        return None

    doc = ""
    purpose = body[: amounts.start()].rstrip()
    doc_match = DOC_COLUMN.match(purpose)
    if doc_match:
        doc = doc_match.group(1)
        purpose = doc_match.group(2)
    # следы сумм в описании быть не должно
    purpose = purpose.replace("₽", " ")
    return moment, doc, purpose, left


def _continuation(text: str) -> tuple[str, str]:
    """Строка продолжения -> (хвост номера документа, текст назначения)."""
    tail_match = TAIL_DOC.match(text)
    if tail_match:
        tail = tail_match.group(2)
        return tail, text[tail_match.end():]
    return "", text


def _extract_card(text: str) -> str:
    found = CARD_RE.search(text)
    if not found:
        return ""
    digits = found.group(1)
    return "*" + digits[-4:]


def _extract_counterparty(purpose: str) -> str:
    """Осмысленное имя контрагента из назначения.

    Порядок проверок — от самого точного признака к общему.
    """
    text = _clean(purpose)
    if not text:
        return ""

    # эквайринг: «... в DOSTAVKA PEREKRESTKA_S MOSCOW RU дата 2026-10-14 ...»
    # (в названии мерчанта бывает точка — «в Mos.Transport MOSKVA RU», поэтому
    # отрезаем по слову «дата», а не по первой точке)
    card = re.search(
        r"\bв\s+((?:[^,;\s]+[.,]?\s+){0,12}?[^,;\s]+)\s+дата\b", text
    ) or re.search(r"\b[вВ]\s+([^.,;]{3,80}?)\s*$", text)
    if card:
        name = _clean(card.group(1)).strip(" .,")
        if len(name) >= 3 and re.search(r"[A-Za-zА-Яа-я]{3}", name):
            return name[:200]

    # СБП: «Отправитель: Анна Сергеевна Р.», «Получатель: АО "ТАНДЕР"»
    for marker in ("Получатель:", "Отправитель:"):
        found = re.search(re.escape(marker) + r"\s*([^.]{2,160})", text)
        if found:
            name = _clean(found.group(1))
            if name:
                return name[:200]

    # платформа Ozon
    if re.search(r"\bOzon\b", text, re.IGNORECASE):
        return "Ozon"

    # перевод юрлицу: «7705466989 ООО Городской супермаркет. Без НДС.»
    #                  «7720023269 ГБУЗ "ЦЛО ДЗМ". Без НДС.»
    org = re.search(
        r"\b(\d{10,12})\s+([А-ЯЁA-Z]{2,6})\s+(\"[^\"]{2,80}\"|[^.]{2,120}?)\.\s*(?:Без НДС|$)",
        text,
    )
    if org:
        return f"{org.group(2)} {_clean(org.group(3))}"[:200]

    # перевод ИП: «331601639217 ИНДИВИДУАЛЬНЫЙ ПРЕДПРИНИМАТЕЛЬ УТКИНА СВЕТЛАНА ИВАНОВНА»
    sole = re.search(
        r"\b(\d{10,12})\s+(?:ИП|ИНДИВИДУАЛЬНЫЙ\s+ПРЕДПРИНИМАТЕЛЬ)\s+([А-ЯЁ][А-ЯЁ\s]{4,80})",
        text,
        re.IGNORECASE,
    )
    if sole:
        return f"ИП {_clean(sole.group(2)).title()}"[:200]

    return ""


def _parse_currency(text: str) -> str:
    upper = _clean(text).upper()
    for keyword, code in CURRENCY_KEYWORDS:
        if keyword in upper:
            return code
    return "RUB"


def _read_lines(path: Path, outcome: ParseOutcome) -> list[list[str]]:
    """Страницы PDF в layout-режиме (колонки важны: по ним ищется номер документа)."""
    reader = None
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
    except ImportError:
        outcome.quarantine.append(("<pypdf не установлен>", "нет библиотеки для PDF"))
        return []
    except Exception as error:  # noqa: BLE001 — причину показываем человеку
        outcome.quarantine.append((f"<не удалось открыть PDF: {error}>", "ошибка чтения"))
        return []

    pages: list[list[str]] = []
    for number, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text(extraction_mode="layout")
        except TypeError:  # старый pypdf без extraction_mode
            text = page.extract_text()
        except Exception as error:  # noqa: BLE001
            outcome.quarantine.append(
                (f"<страница {number} не разобрана: {error}>", "ошибка извлечения текста")
            )
            text = ""
        pages.append(strip_nbsp(text or "").splitlines())
    return pages


def parse(path: Path, profile, settings) -> ParseOutcome:
    """Разобрать PDF-справку Озон Банка. Контракт: parse(path, profile, settings)."""
    path = Path(path)
    outcome = ParseOutcome()
    outcome.currency = "RUB"

    pages = _read_lines(path, outcome)
    if not pages:
        return outcome

    lines: list[str] = [line for page in pages for line in page]

    holder = ""
    account = ""
    period_start = ""
    period_end = ""
    opening = None
    for line in lines[:40]:
        found = HOLDER_RE.match(line)
        if found and not holder:
            holder = _clean(found.group(1))
            continue
        found = ACCOUNT_RE.search(line)
        if found and not account:
            account = only_digits(found.group(1))
            continue
        found = PERIOD_RE.search(line)
        if found and not period_start:
            start, end = parse_dt(found.group(1)), parse_dt(found.group(2))
            if start and end:
                period_start, period_end = start.date().isoformat(), end.date().isoformat()
            continue
        found = CURRENCY_RE.match(line)
        if found:
            outcome.currency = _parse_currency(found.group(1))
            continue
        found = OPENING_RE.search(line)
        if found and opening is None:
            opening = parse_amount(found.group(1))

    outcome.holder = holder
    outcome.account_hint = account
    outcome.period_start = period_start
    outcome.period_end = period_end

    totals: dict = {}
    # итоги могут стоять в любом месте документа
    closing = None
    for line in lines:
        found = TOTAL_IN_RE.search(line)
        if found:
            totals["income"] = parse_amount(found.group(1))
        found = TOTAL_OUT_RE.search(line)
        if found:
            totals["expense"] = parse_amount(found.group(1))
        found = CLOSING_RE.search(line)
        if found:
            closing = parse_amount(found.group(1))
    if opening is not None:
        totals["opening"] = opening
    if closing is not None:
        totals["closing"] = closing
    outcome.totals = {key: value for key, value in totals.items() if value is not None}

    cards: list[str] = []

    for number, page in enumerate(pages, start=1):
        footers = _footer_indexes(page, number)
        if not page:
            continue
        current: ParsedRow | None = None
        purpose_parts: list[str] = []

        def flush() -> None:
            """Дописать накопленное назначение в текущую строку."""
            nonlocal current, purpose_parts
            if current is None:
                purpose_parts = []
                return
            purpose = _clean(" ".join(part for part in purpose_parts if part))
            current.purpose = purpose[:500]
            current.counterparty = _extract_counterparty(purpose)
            value_date = VALUE_DATE_RE.search(purpose)
            if value_date:
                current.value_date = value_date.group(1)
            card = _extract_card(purpose)
            if card:
                current.card_mask = card
                if card not in cards:
                    cards.append(card)
            current = None
            purpose_parts = []

        for index, raw in enumerate(page):
            if index in footers:
                continue
            text = raw.rstrip()
            stripped = text.strip()
            if not stripped:
                continue

            # после итогов и подписи операций нет — не приклеиваем их к последней записи
            if _is_footer_start(stripped):
                break

            head = _head_row(text)
            if head is not None:
                flush()
                moment, doc, purpose, amount = head
                current = ParsedRow(
                    account_id="",
                    op_date=moment.date().isoformat(),
                    amount=amount,
                    currency=outcome.currency or "RUB",
                    op_ts=moment.isoformat(),
                    value_date=moment.date().isoformat(),
                    purpose="",
                    doc_number=doc,
                    balance_after=None,
                    raw_line=stripped[:400],
                )
                outcome.rows.append(current)
                purpose_parts = [purpose]
                continue

            # строка может выглядеть как запись, но суммы не сошлись — не теряем молча
            if DATETIME_HEAD.match(text):
                flush()
                outcome.quarantine.append(
                    (stripped[:400], "строка с датой не разобрана: не найдены две суммы со знаком")
                )
                continue

            if current is None:
                # шапка, заголовки колонок, подписи, итоги — это не операция
                continue

            if "₽" in stripped:
                outcome.quarantine.append(
                    (stripped[:400], "сумма вне строки операции — проверьте вручную")
                )
                continue

            tail, rest = _continuation(text)
            if tail:
                current.doc_number = (current.doc_number + tail)[:30]
            rest = _clean(rest)
            if rest:
                purpose_parts.append(rest)

        flush()

    outcome.cards = cards
    parsed_in = sum(row.amount for row in outcome.rows if row.amount > 0)
    parsed_out = -sum(row.amount for row in outcome.rows if row.amount < 0)
    if outcome.totals.get("income") is not None and abs(parsed_in - outcome.totals["income"]) > 0.02:
        outcome.quarantine.append(
            (
                f"<поступления по строкам {parsed_in:.2f} ≠ итог банка {outcome.totals['income']:.2f}>",
                "расхождение с итогом зачислений",
            )
        )
    if outcome.totals.get("expense") is not None and abs(parsed_out - outcome.totals["expense"]) > 0.02:
        outcome.quarantine.append(
            (
                f"<списания по строкам {parsed_out:.2f} ≠ итог банка {outcome.totals['expense']:.2f}>",
                "расхождение с итогом списаний",
            )
        )

    outcome.note = (
        f"Озон Банк: разобрано {len(outcome.rows)} операций, "
        f"поступления {parsed_in:.2f} ₽, списания {parsed_out:.2f} ₽, "
        f"карт {len(cards)}"
    )
    return outcome
