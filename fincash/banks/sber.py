"""Сбербанк: PDF-выписка по платёжному счёту (дебетовая карта).

Формат выписки (проверено на реальном файле, 49 страниц):

Шапка (страница 1), всё построчно «ключ значение»::

    Выписка по платёжному счёту
    За период 01.01.2026 — 14.10.2026
    Владелец счёта
    Иванов Иван Иванович            <- имя на СЛЕДУЮЩЕЙ строке
    Номер счёта 40817 810 0 0000 0000000
    Карты, привязанные к счёту МИР Сберкарта •• 0001
    Валюта Российский рубль
    Остаток на 01.01.2026 689,12
    Пополнение 3 893 484,24
    Списание 3 892 280,79
    Остаток на 14.10.2026 1 892,57

Операции — ВСЕГДА парами строк (обычный режим извлечения, layout=False):

    A: ``14.10.2026 14:38 Супермаркеты 283,00 1 892,57``
       дата операции + время (МСК), категория банка, сумма, остаток
    B: ``14.10.2026 988935 VV_9077_MT_1 MOSCOW RUS. Операция по карте ****0001``
       дата обработки, код авторизации (6 цифр), описание

Особенности, из-за которых общий разбор из sources.py здесь не работает:

* описания произвольно переносятся на 1–2 строки (``****0002``, ``карте ****0001``,
  ``счету ****0002``), иногда рвутся посередине (``Операция`` + ``по карте ****0001``);
* у списаний знака НЕТ вообще (848 операций), плюс стоит только у поступлений
  (193 операции) — направление однозначно определяется знаком суммы;
* строки идут от новых к старым, а время операции в пределах дня не монотонно,
  поэтому балансовая цепочка сходится только в ОБРАТНОМ порядке файла;
* между парами встречаются сноски (``В сумму операции включена комиссия …``),
  заголовки таблицы, колонтитулы и рекламный блок — это не операции;
* операция может быть «закрыта» до того, как распечатано её описание.

Контракт: ``parse(path, profile, settings) -> ParseOutcome`` (см. fincash/banks/__init__.py).
"""

from __future__ import annotations

import re
from pathlib import Path

from ..model import ParsedRow, ParseOutcome
from ..sources import pdf_page_texts
from ..textutil import normalize_text, only_digits, parse_amount, parse_dt, strip_nbsp

CURRENCY = "RUB"

# ---------------------------------------------------------------------------
#  Строки операции
# ---------------------------------------------------------------------------

# A: 14.10.2026 14:38 Супермаркеты 283,00 1 892,57
#    1-я группа — дата, 2-я — время, затем категория, сумма и остаток.
_RE_OP_A = re.compile(
    r"^(?P<date>\d{2}\.\d{2}\.\d{4})\s+(?P<time>\d{2}:\d{2})\s+"
    r"(?P<category>.+?)\s+"
    r"(?P<amount>[+\u2212-]?\d[\d\s\u00a0]*(?:[.,]\d{1,2})?)\s+"
    r"(?P<balance>[+\u2212-]?\d[\d\s\u00a0]*(?:[.,]\d{1,2})?)$"
)

# B: 14.10.2026 988935 VV_9077_MT_1 MOSCOW RUS. Операция по карте ****0001
_RE_OP_B = re.compile(
    r"^(?P<value_date>\d{2}\.\d{2}\.\d{4})\s+(?P<doc>\d{6})\s+(?P<desc>\S.*)$"
)

# Строки, которые операцией не являются и карантином быть не должны.
# Все шаблоны — регистронезависимые: в шапке подписи с заглавной буквы.
# У «Дата обработки1» и «операции2» в конце стоит номер сноски — цифру съедаем.
_RE_TABLE_HEADER = re.compile(
    r"^(дата операции(?:\s*\(мск\))?|дата обработки|и код авторизации|категория|"
    r"описание операции|сумма в валюте сч[её]та|сумма в валюте|операции|"
    r"остаток средств|в валюте сч[её]та)\d*\s*$",
    re.IGNORECASE,
)
_RE_COLOPHON = re.compile(
    r"^(выписка по плат[её]жному сч[её]ту|страница\s+\d+\s+из\s+\d+)", re.IGNORECASE
)
_RE_CONTINUATION = re.compile(r"^продолжение на следующей странице", re.IGNORECASE)
_RE_FOOTNOTE_ONLY = re.compile(r"^\d$")               # одиночные сноски «1», «2»
_RE_TITLE = re.compile(
    r"^за период\s+\d{2}\.\d{2}\.\d{4}\s*[—–-]\s*\d{2}\.\d{2}\.\d{4}", re.IGNORECASE
)
_RE_PROMO = re.compile(
    r"^(действителен$|до \d{2}\.\d{2}\.\d{4}$|для проверки подлинности|"
    r"\d+\.\s|заказано в сбербанк онлайн$|\d+\s+www\.sberbank\.ru$|"
    r"ул\.\s|предоставляя qr-код|расшифровка операций$|"
    r"итого по операциям|дата формирования документа|"
    r"пао сбербанк|денежные средства списываются|в выписке отображаются|"
    r"срок обработки операций|дата списания/зачисления|"
    r"по курсу банка|согласно статье|электронной подписью|"
    r"правоотношениях|скачать электронный формат|проверить подпись)",
    re.IGNORECASE,
)
_RE_COMMISSION_NOTE = re.compile(r"^в сумму операции включена комиссия\b", re.IGNORECASE)
# Хвост описания, перенесённый на отдельную строку: «карте ****0001» (по карте)
# или «счету ****0002» (по счёту) — а также одинокая маска «****0002».
_RE_CARD_TAIL = re.compile(
    r"^(?:(?:по\s+)?карте\s*|сч[её]ту\s*)?\*{2,}\d{4}$", re.IGNORECASE
)
# Подмножество выше: хвост, который выглядит как колонтитул и сам по себе шум.
_RE_ACCOUNT_TAIL = re.compile(r"^(?:карте|сч[её]ту)\s*\*{2,}\d{4}$", re.IGNORECASE)

# Информация из шапки.
_RE_HOLDER_LABEL = re.compile(r"^владелец сч[её]та$", re.IGNORECASE)
_RE_HOLDER_INLINE = re.compile(r"^владелец сч[её]та\s+(?P<name>.+)$", re.IGNORECASE)
_RE_ACCOUNT_NUMBER = re.compile(r"^номер сч[её]та\s+(?P<number>[\d\s\u00a0]+)$", re.IGNORECASE)
_RE_ACCOUNT_PERIOD = re.compile(
    r"^за период\s+(?P<start>\d{2}\.\d{2}\.\d{4})\s*[—–-]\s*(?P<end>\d{2}\.\d{2}\.\d{4})",
    re.IGNORECASE,
)
_RE_CARDS = re.compile(r"^карты, привязанные к сч[её]ту\s+(?P<cards>.+)$", re.IGNORECASE)
_RE_CURRENCY = re.compile(r"^валюта\s+(?P<currency>.+)$", re.IGNORECASE)
_RE_BALANCE_OPEN = re.compile(r"^остаток на\s+\d{2}\.\d{2}\.\d{4}\s+(?P<amount>.+)$", re.IGNORECASE)
_RE_INCOME = re.compile(r"^пополнение\s+(?P<amount>.+)$", re.IGNORECASE)
_RE_EXPENSE = re.compile(r"^списание\s+(?P<amount>.+)$", re.IGNORECASE)
_RE_CARD_MASK = re.compile(r"[*•·]{2,}\s*(\d{4})")
_RE_OP_TAIL = re.compile(r"\s*\.?\s*Операци[яи]\s+по\b.*$", re.IGNORECASE)


def _is_noise(text: str) -> bool:
    """Строка, которую нельзя считать ни операцией, ни ошибкой разбора."""
    if not text:
        return True
    if _RE_FOOTNOTE_ONLY.match(text):
        return True
    if text in {"*", "—", "-"}:
        return True
    if _RE_TABLE_HEADER.match(text):
        return True
    if _RE_COLOPHON.match(text) or _RE_CONTINUATION.match(text):
        return True
    if _RE_TITLE.match(text) or _RE_PROMO.match(text):
        return True
    if _RE_ACCOUNT_TAIL.match(text):
        return True
    low = normalize_text(text)
    return low.startswith("выписка по плат")


# Подписи шапки: их значения разбирает _read_header, в карантин они не идут.
_RE_HEADER_LABELS = re.compile(
    r"(владелец сч[её]та|номер сч[её]та|карты, привязанные к сч[её]ту|^валюта\b|"
    r"^остаток на\b|^пополнение\b|^списание\b|^дата открытия сч[её]та|"
    r"^дата закрытия сч[её]та|расшифровка операций$|итого по операциям)",
    re.IGNORECASE,
)
_RE_PROMO_TAIL = re.compile(
    r"^(\*?\s*предоставляя qr-код|заказано в сбербанк онлайн$|\d+\s+www\.sberbank\.ru$|"
    r"ул\.\s|действителен$|до \d{2}\.\d{2}\.\d{4}$)",
    re.IGNORECASE,
)


def _is_header_noise(text: str) -> bool:
    """Строка шапки/рекламного блока — данные её уже прочитаны отдельно."""
    low = normalize_text(text)
    if _RE_HEADER_LABELS.search(text):
        return True
    if _RE_PROMO_TAIL.match(text):
        return True
    return bool(re.match(r"^\d+\.\s", low)) or low.startswith("для проверки подлинности")


def _looks_like_data(text: str) -> bool:
    """Строка похожа на операцию/число — в шапке такие значения не берём."""
    if _RE_OP_A.match(text) or _RE_OP_B.match(text):
        return True
    return sum(1 for ch in text if ch.isdigit()) >= 4


class _Entry:
    """Операция из строки A + её описание из строк B."""

    __slots__ = ("index", "op_date", "op_ts", "category", "amount", "balance", "value_date", "doc", "desc")

    def __init__(self, index: int, op_date: str, op_ts: str, category: str, amount: float,
                 balance: float | None) -> None:
        self.index = index
        self.op_date = op_date
        self.op_ts = op_ts
        self.category = category
        self.amount = amount
        self.balance = balance
        self.value_date = ""
        self.doc = ""
        self.desc = ""


# ---------------------------------------------------------------------------
#  Шапка
# ---------------------------------------------------------------------------

def _consume_header_line(text: str, outcome: ParseOutcome) -> bool:
    """Попытаться прочитать строку как реквизит шапки. True — строка использована."""
    found = _RE_ACCOUNT_NUMBER.match(text)
    if found:
        outcome.account_hint = only_digits(found.group("number"))
        return True

    found = _RE_ACCOUNT_PERIOD.match(text)
    if found:
        start = parse_dt(found.group("start"))
        end = parse_dt(found.group("end"))
        if start and end:
            outcome.period_start = start.date().isoformat()
            outcome.period_end = end.date().isoformat()
        return True

    found = _RE_CARDS.match(text)
    if found:
        outcome.cards = ["*" + digits for digits in _RE_CARD_MASK.findall(found.group("cards"))]
        return True

    found = _RE_CURRENCY.match(text)
    if found:
        value = normalize_text(found.group("currency"))
        if "рубл" in value or "rub" in value or "rur" in value:
            outcome.currency = CURRENCY
        return True

    found = _RE_BALANCE_OPEN.match(text)
    if found:
        value = parse_amount(found.group("amount"))
        if value is not None:
            if outcome.totals.get("opening") is None:
                outcome.totals["opening"] = value
            else:
                outcome.totals["closing"] = value
        return True

    found = _RE_INCOME.match(text)
    if found:
        value = parse_amount(found.group("amount"))
        if value is not None:
            outcome.totals["income_printed"] = value
        return True

    found = _RE_EXPENSE.match(text)
    if found:
        value = parse_amount(found.group("amount"))
        if value is not None:
            outcome.totals["expense_printed"] = value
        return True

    return False


def _read_header(lines: list[str], outcome: ParseOutcome) -> set[int]:
    """Владелец, счёт, валюта, период, карты, остатки/итоги — из шапки.

    Возвращает индексы строк, которые уже прочитаны как реквизиты: второй раз
    разбирать их как операции или отправлять в карантин не нужно.
    """
    consumed: set[int] = set()
    expect_holder = False
    outcome.totals.setdefault("opening", None)
    outcome.totals.setdefault("closing", None)

    for index, raw in enumerate(lines):
        text = strip_nbsp(raw).strip()
        if not text:
            continue

        if expect_holder:
            expect_holder = False
            if not _looks_like_data(text):
                outcome.holder = text
                consumed.add(index)
                continue

        found = _RE_HOLDER_INLINE.match(text)
        if found:
            consumed.add(index)
            if not _looks_like_data(found.group("name")):
                outcome.holder = found.group("name").strip()
            continue
        if _RE_HOLDER_LABEL.match(text):
            consumed.add(index)
            expect_holder = True
            continue

        if _consume_header_line(text, outcome):
            consumed.add(index)
    return consumed


# ---------------------------------------------------------------------------
#  Пары строк A/B
# ---------------------------------------------------------------------------

def _read_entries(lines: list[str], outcome: ParseOutcome, consumed: set[int]) -> list[_Entry]:
    """Пройти файл и собрать операции; всё лишнее — в карантин.

    ``consumed`` — строки, уже прочитанные как реквизиты шапки.
    """
    entries: list[_Entry] = []
    awaiting: _Entry | None = None   # операция, у которой ещё нет описания
    closed: _Entry | None = None     # операция с описанием: к ней дописываем переносы
    pending: list[str] = []          # строки между A и B (сноски/заголовки) — не теряем
    comment = ""

    for index, raw in enumerate(lines):
        text = strip_nbsp(raw).strip()
        if not text:
            continue

        found = _RE_OP_A.match(text)
        if found is None and index in consumed:
            continue
        if found:
            moment = parse_dt(f"{found.group('date')} {found.group('time')}")
            amount = parse_amount(found.group("amount"))
            if moment is None or amount is None:
                outcome.quarantine.append((text[:400], "не разобрана дата/сумма в строке операции"))
                continue
            # Знак: «+» — поступление, без знака — списание (у Сбера минуса не бывает).
            signed = amount if found.group("amount").strip().startswith("+") else -abs(amount)
            if awaiting is not None and not awaiting.desc:
                awaiting.desc = " ".join(pending + ([comment] if comment else [])).strip()
            pending, comment = [], ""
            awaiting = _Entry(
                index=index,
                op_date=moment.date().isoformat(),
                op_ts=moment.isoformat(),
                category=found.group("category").strip(),
                amount=round(signed, 2),
                balance=parse_amount(found.group("balance")),
            )
            entries.append(awaiting)
            closed = None
            continue

        found = _RE_OP_B.match(text)
        if found:
            if awaiting is None:
                # Описание могло прийти до строки с суммой — берём последнюю открытую.
                if entries and not entries[-1].desc:
                    awaiting = entries[-1]
                else:
                    outcome.quarantine.append(
                        (text[:400], "описание операции без предшествующей строки операции")
                    )
                    continue
            value_date = parse_dt(found.group("value_date"))
            awaiting.value_date = value_date.date().isoformat() if value_date else ""
            awaiting.doc = found.group("doc")
            awaiting.desc = found.group("desc").strip()
            closed = awaiting
            awaiting = None
            continue

        if _RE_COMMISSION_NOTE.match(text):
            # Сноска «В сумму операции включена комиссия …». Встречается и после
            # пары A+B (тогда относится к уже закрытой операции), и между A и B.
            if closed is not None and closed.desc:
                closed.desc = f"{closed.desc} ({text})"[:500]
            else:
                comment = text
            continue

        if awaiting is not None and not awaiting.desc:
            pending.append(text)
            continue
        # Хвост описания, перенесённый на отдельную строку: «…Операция по» + «карте ****0001»
        # (или «…Операция по» + «счету ****0002»). Проверяем это ДО шумовых шаблонов:
        # такой хвост похож на колонтитул, но для открытой операции это её текст.
        if closed is not None and _RE_CARD_TAIL.match(text) and text not in closed.desc:
            closed.desc = f"{closed.desc} {text}".strip()[:500]
            continue
        closed = None
        if _is_noise(text) or _is_header_noise(text):
            continue
        outcome.quarantine.append((text[:400], "строка не распознана как операция Сбербанка"))

    if awaiting is not None and not awaiting.desc:
        awaiting.desc = " ".join(pending + ([comment] if comment else [])).strip()
        if not awaiting.desc:
            outcome.quarantine.append((awaiting.op_ts, "у операции не найдено описание"))
    return entries


# ---------------------------------------------------------------------------
#  Сборка результата
# ---------------------------------------------------------------------------

def _counterparty(desc: str) -> str:
    """Осмысленная часть описания до «Операция по …»."""
    head = _RE_OP_TAIL.sub("", desc).strip(" .,-—")
    return head[:60]


def _build_rows(entries: list[_Entry], outcome: ParseOutcome) -> None:
    for item in entries:
        desc = item.desc.strip()
        masks = _RE_CARD_MASK.findall(desc)
        outcome.rows.append(
            ParsedRow(
                account_id="",
                op_date=item.op_date,
                amount=item.amount,
                currency=CURRENCY,
                op_ts=item.op_ts,
                value_date=item.value_date or item.op_date,
                purpose=desc[:500],
                counterparty=_counterparty(desc),
                counterparty_inn="",
                mcc="",
                bank_category=item.category[:100],
                balance_after=item.balance,
                card_mask=("*" + masks[-1]) if masks else "",
                doc_number=item.doc,
                raw_line=f"{item.op_ts} {item.category} {item.amount:.2f} {desc}"[:400],
            )
        )


def _reconcile(entries: list[_Entry], outcome: ParseOutcome) -> None:
    """Сверить разобранные операции с итогами, напечатанными банком.

    Файл идёт от новых к старым, поэтому цепочку остатков проверяем в обратном
    порядке: opening + amount первой по времени операции = её balance_after.
    """
    notes: list[str] = []
    chrono = list(reversed(entries))

    opening = outcome.totals.get("opening")
    breaks: list[str] = []
    previous: float | None = None
    if opening is not None:
        previous = float(opening)
        for item in chrono:
            if item.balance is None:
                continue
            expected = round(previous + item.amount, 2)
            if abs(expected - item.balance) > 0.005:
                breaks.append(f"{item.op_ts} {item.amount:+.2f}: ожидалось {expected:.2f}, в выписке {item.balance:.2f}")
            previous = item.balance
        closing = outcome.totals.get("closing")
        if closing is not None and abs(previous - float(closing)) > 0.005:
            breaks.append(f"финальный остаток {previous:.2f} != {float(closing):.2f} из шапки")
        outcome.totals["balance_chain_ok"] = not breaks and bool(chrono)
    if breaks:
        notes.append("разрывы остатков: " + "; ".join(breaks[:5]) + (f" (всего {len(breaks)})" if len(breaks) > 5 else ""))

    computed_income = round(sum(item.amount for item in entries if item.amount > 0), 2)
    computed_expense = round(-sum(item.amount for item in entries if item.amount < 0), 2)
    for key, computed, title in (("income", computed_income, "поступления"), ("expense", computed_expense, "списания")):
        printed = outcome.totals.pop(f"{key}_printed", None)
        if printed is not None and abs(float(printed) - computed) > 0.02:
            notes.append(f"{title}: разобрано {computed:.2f}, в шапке {float(printed):.2f}")
        outcome.totals[key] = computed

    outcome.note = "; ".join(notes)


def parse(path: Path, profile, settings) -> ParseOutcome:  # noqa: ARG001 — контракт проекта
    """Разобрать PDF-выписку Сбербанка по платёжному счёту."""
    outcome = ParseOutcome()
    path = Path(path)

    try:
        pages = pdf_page_texts(path, layout=False)
    except Exception as error:  # noqa: BLE001 — причину показываем человеку
        outcome.quarantine.append((path.name, f"не удалось прочитать PDF: {error}"))
        return outcome
    if not pages:
        outcome.quarantine.append((path.name, "PDF не содержит текстового слоя"))
        return outcome

    lines: list[str] = []
    for page in pages:
        lines.extend((page or "").splitlines())

    consumed = _read_header(lines, outcome)
    entries = _read_entries(lines, outcome, consumed)
    _build_rows(entries, outcome)

    if not outcome.currency:
        outcome.currency = CURRENCY
    if not outcome.cards:
        for row in outcome.rows:
            if row.card_mask:
                outcome.cards = [row.card_mask]
                break
    _reconcile(entries, outcome)
    outcome.note = (outcome.note + "; " if outcome.note else "") + (
        f"операций {len(outcome.rows)}, карантин {len(outcome.quarantine)}"
    )
    return outcome
