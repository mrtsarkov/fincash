"""Разбор выписок: CSV / XLSX / PDF -> единый вид (ParsedRow).

Принципы:
  * ничего не теряем молча: всё, что не разобрали, уходит в карантин с причиной;
  * заголовок ищется автоматически (выгрузки банков любят служебные шапки);
  * кодировка и разделитель определяются сами (cp1251/UTF-8, ";" / "," / таб);
  * для PDF работает общий разбор «дата в начале, суммы в конце», а для
    нестандартных выписок можно задать точный line_pattern в профиле банка.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

from .model import ParsedRow, ParseOutcome
from .textutil import normalize_text, parse_amount, parse_dt, strip_nbsp

ENCODINGS = ("utf-8-sig", "utf-8", "cp1251", "koi8-r")
DELIMITERS = (";", ",", "\t", "|")

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("дата операции", "дата транзакции", "дата платежа", "дата совершения операции",
             "дата", "operation date", "date"),
    "value_date": ("дата проводки", "дата обработки", "дата списания", "value date"),
    "amount": ("сумма операции", "сумма транзакции", "сумма в валюте счета", "сумма платежа",
               "сумма", "amount"),
    "debit": ("сумма списания", "списание", "дебет", "расход", "debit"),
    "credit": ("сумма зачисления", "поступление", "кредит", "приход", "credit"),
    "direction": ("тип операции", "приход/расход", "направление", "operation type", "тип"),
    "currency": ("валюта операции", "валюта", "currency"),
    "purpose": ("назначение платежа", "описание операции", "детали операции", "описание",
                "назначение", "комментарий", "description", "детали"),
    "counterparty": ("наименование получателя", "контрагент", "получатель", "плательщик",
                     "мерчант", "merchant", "counterparty"),
    "balance": ("остаток после операции", "остаток средств", "остаток", "баланс", "balance"),
    "bank_category": ("категория операции", "категория", "category"),
    "mcc": ("код mcc", "mcc код", "mcc", "мсс"),
    "card": ("номер карты", "маска карты", "карта", "card"),
    "inn": ("инн контрагента", "инн", "inn"),
    "doc": ("номер документа", "номер операции", "№ документа", "документ", "doc"),
}

SKIP_ROW_MARKERS = ("итого", "итог", "всего", "total", "остаток на", "выписка", "страница",
                    "page", "продолжение", "дата операции")

OUT_MARKERS = ("списан", "расход", "дебет", "пополнение не", "out", "debit", "-")
IN_MARKERS = ("поступ", "зачисл", "приход", "in", "credit", "получен")

CURRENCY_MAP = {
    "руб": "RUB", "руб.": "RUB", "rur": "RUB", "rub": "RUB", "₽": "RUB", "810": "RUB",
    "доллар": "USD", "usd": "USD", "$": "USD", "840": "USD",
    "eur": "EUR", "€": "EUR", "978": "EUR",
    "kzt": "KZT", "тенге": "KZT", "byn": "BYN", "gbp": "GBP", "cny": "CNY", "¥": "CNY",
}


def normalize_currency(raw, default: str = "RUB") -> str:
    if raw is None:
        return default
    text = normalize_text(str(raw))
    if not text:
        return default
    if text in CURRENCY_MAP:
        return CURRENCY_MAP[text]
    letters = re.sub(r"[^a-zа-я]", "", text)
    if letters in CURRENCY_MAP:
        return CURRENCY_MAP[letters]
    if letters.upper()[:3] in {"RUB", "USD", "EUR", "KZT", "BYN", "GBP", "CNY"}:
        return letters.upper()[:3]
    return default


# ---------------------------------------------------------------------------
#  Чтение сырых строк
# ---------------------------------------------------------------------------

def _decode(raw: bytes) -> tuple[str, str]:
    best: tuple[str, str, int] | None = None
    for encoding in ENCODINGS:
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        sample = text[:8000]
        cyrillic = sum(1 for ch in sample if "а" <= ch.lower() <= "я")
        broken = sample.count("\ufffd")
        score = cyrillic - broken * 200
        if best is None or score > best[2]:
            best = (text, encoding, score)
        if cyrillic > 50 and broken == 0:
            break
    if best is None:
        return raw.decode("utf-8", errors="replace"), "utf-8?"
    return best[0], best[1]


def _sniff_delimiter(text: str) -> str:
    lines = [line for line in text.splitlines()[:30] if line.strip()]
    best, best_score = ";", -1.0
    for delim in DELIMITERS:
        counts = [line.count(delim) for line in lines]
        counts = [count for count in counts if count > 0]
        if not counts:
            continue
        mode = max(set(counts), key=counts.count)
        consistency = counts.count(mode) / len(counts)
        score = mode * consistency
        if score > best_score:
            best, best_score = delim, score
    return best


def _read_csv_rows(path: Path, profile) -> list[list[object]]:
    raw = path.read_bytes()
    text, _encoding = _decode(raw)
    delimiter = str(profile.source.get("delimiter", "auto") or "auto")
    if delimiter in ("", "auto"):
        delimiter = _sniff_delimiter(text)
    delimiter = delimiter.replace("\\t", "\t")
    reader = csv.reader(text.splitlines(), delimiter=delimiter)
    return [list(row) for row in reader]


def _read_xlsx_rows(path: Path, profile) -> list[list[object]]:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), read_only=True, data_only=True)
    try:
        sheet_ref = profile.source.get("sheet", 0)
        if isinstance(sheet_ref, str) and sheet_ref.isdigit():
            sheet_ref = int(sheet_ref)
        sheet = workbook[sheet_ref] if isinstance(sheet_ref, str) else workbook.worksheets[int(sheet_ref)]
        rows: list[list[object]] = []
        for row in sheet.iter_rows(values_only=True):
            rows.append(list(row))
        return rows
    finally:
        workbook.close()


# ---------------------------------------------------------------------------
#  Определение заголовка и колонок
# ---------------------------------------------------------------------------

def _header_match_score(cell: str) -> tuple[str, int] | None:
    text = normalize_text(cell)
    if not text:
        return None
    best: tuple[str, int] | None = None
    for field, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            alias_norm = normalize_text(alias)
            if not alias_norm:
                continue
            if text == alias_norm:
                score = 10 + len(alias_norm)
            elif len(alias_norm) >= 4 and alias_norm in text:
                score = 4 + len(alias_norm)
            else:
                continue
            if best is None or score > best[1]:
                best = (field, score)
    return best


def _detect_header(rows: list[list[object]], profile) -> tuple[int, dict[str, int]]:
    limit = min(len(rows), 25)
    best_index, best_mapping, best_score = -1, {}, 0
    for index in range(limit):
        mapping: dict[str, int] = {}
        used: set[int] = set()
        total = 0
        row = rows[index]
        for field in HEADER_ALIASES:
            for column, cell in enumerate(row):
                if column in used:
                    continue
                found = _header_match_score(cell if cell is not None else "")
                if not found or found[0] != field:
                    continue
                mapping[field] = column
                used.add(column)
                total += found[1]
                break
        has_date = "date" in mapping
        has_money = "amount" in mapping or "debit" in mapping or "credit" in mapping
        if has_date and has_money:
            total += 50
        if total > best_score:
            best_index, best_mapping, best_score = index, mapping, total
    if best_index < 0:
        return -1, {}
    return best_index, best_mapping


def _apply_explicit_columns(rows: list[list[object]], header_index: int, mapping: dict[str, int], profile) -> dict[str, int]:
    """Явные имена колонок из профиля банка имеют приоритет над автоопределением."""
    if header_index < 0:
        return mapping
    header = [normalize_text(str(cell)) if cell is not None else "" for cell in rows[header_index]]
    for field, wanted in profile.header.items():
        if field in {"auto"} or not isinstance(wanted, str) or not wanted.strip():
            continue
        wanted_norm = normalize_text(wanted)
        for column, cell in enumerate(header):
            if cell == wanted_norm:
                mapping[field] = column
                break
        else:
            for column, cell in enumerate(header):
                if wanted_norm and wanted_norm in cell:
                    mapping[field] = column
                    break
    return mapping


def _cell(row: list[object], index: int | None) -> object | None:
    if index is None or index < 0 or index >= len(row):
        return None
    return row[index]


def _direction_from_text(value: str) -> float | None:
    text = normalize_text(value)
    if not text:
        return None
    if any(marker in text for marker in ("расход", "списан", "дебет", "out", "debit")):
        return -1.0
    if any(marker in text for marker in ("доход", "поступ", "зачисл", "приход", "in", "credit")):
        return 1.0
    return None


def _extract_card_mask(value: object | None) -> str:
    if value is None:
        return ""
    text = strip_nbsp(str(value)).strip()
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 4:
        return "*" + digits[-4:]
    return ""


def _extract_mcc(value: object | None) -> str:
    if value is None:
        return ""
    digits = re.sub(r"\D", "", str(value))
    return digits[-4:] if len(digits) >= 4 else (digits or "")


# ---------------------------------------------------------------------------
#  CSV / XLSX
# ---------------------------------------------------------------------------

def parse_tabular(path: Path, profile, account, settings) -> ParseOutcome:
    outcome = ParseOutcome()
    suffix = path.suffix.lower()
    try:
        rows = _read_xlsx_rows(path, profile) if suffix in (".xlsx", ".xls") else _read_csv_rows(path, profile)
    except Exception as error:  # noqa: BLE001 — причину показываем человеку
        outcome.quarantine.append((f"<не удалось прочитать файл: {error}>", "ошибка чтения"))
        return outcome

    header_index, mapping = _detect_header(rows, profile)
    if header_index < 0:
        outcome.quarantine.append(
            ("<строка заголовка не найдена>", "не найдены колонки «дата» и «сумма» — нужен профиль банка")
        )
        return outcome
    mapping = _apply_explicit_columns(rows, header_index, mapping, profile)
    outcome.note = f"заголовок в строке {header_index + 1}: " + ", ".join(
        f"{field}={rows[header_index][column]}" for field, column in sorted(mapping.items(), key=lambda kv: kv[1])
    ) if mapping else ""

    default_currency = normalize_currency(profile.source.get("currency"), account.currency if account else "RUB")
    invert = bool(profile.source.get("invert_amount", False))

    for raw_row in rows[header_index + 1:]:
        if not raw_row or all(cell is None or str(cell).strip() == "" for cell in raw_row):
            continue
        first = normalize_text(str(raw_row[0])) if raw_row else ""
        if any(marker in first for marker in SKIP_ROW_MARKERS):
            continue
        parsed = _row_to_parsed(raw_row, mapping, account, default_currency, invert, outcome)
        if parsed is not None:
            outcome.rows.append(parsed)
    return outcome


def _row_to_parsed(raw_row, mapping, account, default_currency, invert, outcome: ParseOutcome) -> ParsedRow | None:
    raw_line = " | ".join("" if cell is None else str(cell) for cell in raw_row)[:400]

    date_value = _cell(raw_row, mapping.get("date"))
    moment = parse_dt(date_value)
    if moment is None:
        outcome.quarantine.append((raw_line, f"не разобрана дата: {date_value!r}"))
        return None

    amount: float | None = None
    debit_value = parse_amount(_cell(raw_row, mapping.get("debit")))
    credit_value = parse_amount(_cell(raw_row, mapping.get("credit")))
    if debit_value is not None and debit_value != 0:
        amount = -abs(debit_value)
    elif credit_value is not None and credit_value != 0:
        amount = abs(credit_value)
    else:
        amount = parse_amount(_cell(raw_row, mapping.get("amount")))
        if amount is not None and invert:
            amount = -amount
        direction_value = _cell(raw_row, mapping.get("direction"))
        if amount is not None and direction_value is not None:
            sign = _direction_from_text(str(direction_value))
            if sign is not None:
                amount = sign * abs(amount)
    if amount is None:
        outcome.quarantine.append((raw_line, "не разобрана сумма"))
        return None
    if amount == 0:
        outcome.quarantine.append((raw_line, "нулевая сумма"))
        return None

    purpose_parts = []
    purpose_value = _cell(raw_row, mapping.get("purpose"))
    if purpose_value is not None and str(purpose_value).strip():
        purpose_parts.append(str(purpose_value).strip())
    counterparty_value = _cell(raw_row, mapping.get("counterparty"))
    counterparty = str(counterparty_value).strip() if counterparty_value is not None else ""
    if not purpose_parts and counterparty:
        purpose_parts.append(counterparty)
    # незамапленные колонки добавляем в назначение — иначе потеряем смысл операции
    mapped_columns = set(mapping.values())
    leftovers = [
        str(cell).strip()
        for column, cell in enumerate(raw_row)
        if column not in mapped_columns and cell is not None and str(cell).strip()
        and column != mapping.get("date")
    ]
    if leftovers:
        purpose_parts.append(" | ".join(leftovers))

    return ParsedRow(
        account_id=account.id,
        op_date=moment.date().isoformat(),
        op_ts=moment.isoformat() if (moment.hour or moment.minute or moment.second) else "",
        value_date=(parse_dt(_cell(raw_row, mapping.get("value_date"))) or moment).date().isoformat(),
        amount=amount,
        currency=normalize_currency(_cell(raw_row, mapping.get("currency")), default_currency),
        purpose=" — ".join(part for part in purpose_parts if part)[:500],
        counterparty=counterparty[:200],
        counterparty_inn=re.sub(r"\D", "", str(_cell(raw_row, mapping.get("inn")) or "")),
        mcc=_extract_mcc(_cell(raw_row, mapping.get("mcc"))),
        bank_category=str(_cell(raw_row, mapping.get("bank_category")) or "").strip()[:100],
        balance_after=parse_amount(_cell(raw_row, mapping.get("balance"))),
        card_mask=_extract_card_mask(_cell(raw_row, mapping.get("card"))),
        doc_number=str(_cell(raw_row, mapping.get("doc")) or "").strip()[:60],
        raw_line=raw_line,
    )


# ---------------------------------------------------------------------------
#  PDF
# ---------------------------------------------------------------------------

DATE_AT_START = re.compile(
    # поддерживаем и «14.10.2026», и «2026-10-14», и «14/10/26 12:30»
    r"^(?P<date>\d{1,4}[.\-/]\d{1,2}[.\-/]\d{2,4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)\s+(?P<body>.+)$"
)
NUMBER_TAIL = re.compile(r"[+\-−]?\d[\d\s\u00a0]*(?:[.,]\d{1,2})?")


def trailing_numbers(text: str, max_items: int = 3) -> tuple[list[str], str]:
    """Последние числа строки: обычно это «сумма» и «остаток»."""
    numbers: list[str] = []
    rest = strip_nbsp(text).rstrip()
    while len(numbers) < max_items:
        found = None
        for match in NUMBER_TAIL.finditer(rest):
            found = match
        if found is None:
            break
        if rest[found.end():].strip():
            break
        token = found.group(0).strip()
        if len(re.sub(r"\D", "", token)) < 1:
            break
        numbers.append(token)
        rest = rest[:found.start()].rstrip()
    numbers.reverse()
    return numbers, rest


def parse_pdf(path: Path, profile, account, settings) -> ParseOutcome:
    outcome = ParseOutcome()
    try:
        from pypdf import PdfReader
    except ImportError:
        outcome.quarantine.append(("<pypdf не установлен>", "нет библиотеки для PDF"))
        return outcome

    try:
        reader = PdfReader(str(path))
    except Exception as error:  # noqa: BLE001
        outcome.quarantine.append((f"<не удалось открыть PDF: {error}>", "ошибка чтения"))
        return outcome

    layout = bool(profile.pdf.get("layout", True))
    continuation = bool(profile.pdf.get("continuation", False))
    date_at_start = bool(profile.pdf.get("date_at_start", True))
    skip_pattern = profile.pdf.get("skip_pattern")
    skip_re = re.compile(str(skip_pattern), re.IGNORECASE) if skip_pattern else None
    line_pattern = profile.pdf.get("line_pattern")
    line_re = re.compile(str(line_pattern), re.IGNORECASE) if line_pattern else None
    default_currency = normalize_currency(profile.source.get("currency"), account.currency if account else "RUB")
    default_direction = str(profile.pdf.get("default_direction", "")).strip()

    lines: list[str] = []
    for page in reader.pages:
        try:
            text = page.extract_text(extraction_mode="layout") if layout else page.extract_text()
        except TypeError:
            text = page.extract_text()
        except Exception as error:  # noqa: BLE001
            outcome.quarantine.append((f"<страница не разобрана: {error}>", "ошибка извлечения текста"))
            continue
        lines.extend((text or "").splitlines())

    for raw in lines:
        line = strip_nbsp(raw).rstrip()
        if not line.strip():
            continue
        if skip_re and skip_re.search(line.strip()):
            continue

        groups: dict[str, str] | None = None
        if line_re is not None:
            match = line_re.match(line.strip())
            if match:
                groups = {key: (value or "") for key, value in match.groupdict().items()}

        parsed: ParsedRow | None = None
        if groups is not None:
            parsed = _pdf_groups_to_row(groups, line, account, default_currency, default_direction, outcome)
        elif date_at_start:
            start = DATE_AT_START.match(line.strip())
            if start:
                parsed = _pdf_generic_to_row(start, line, account, default_currency, default_direction, outcome)

        if parsed is not None:
            outcome.rows.append(parsed)
            continue

        stripped = line.strip()
        if continuation and outcome.rows and not re.search(r"\d", stripped):
            outcome.rows[-1].purpose = (outcome.rows[-1].purpose + " " + stripped)[:500]
            continue
        # строки-заголовки таблицы и прочий шум не считаем ошибкой
        if skip_re is None and any(marker in normalize_text(stripped) for marker in SKIP_ROW_MARKERS):
            continue
        if not re.search(r"\d", stripped):
            continue
        outcome.quarantine.append((stripped[:400], "строка не распознана — проверьте профиль банка"))
    return outcome


def _pdf_groups_to_row(groups, line, account, default_currency, default_direction, outcome) -> ParsedRow | None:
    moment = parse_dt(groups.get("date"))
    if moment is None:
        outcome.quarantine.append((line.strip()[:400], f"не разобрана дата: {groups.get('date')!r}"))
        return None
    amount = parse_amount(groups.get("amount") or groups.get("debit") or groups.get("credit"))
    if amount is None:
        outcome.quarantine.append((line.strip()[:400], "не разобрана сумма"))
        return None
    if groups.get("debit"):
        amount = -abs(amount)
    elif groups.get("credit"):
        amount = abs(amount)
    elif groups.get("sign"):
        amount = -abs(amount) if groups["sign"].strip().startswith(("-", "−")) else abs(amount)
    elif "amount" in groups and not str(groups["amount"]).strip().startswith(("+", "-", "−")):
        sign = {"out": -1.0, "in": 1.0, "расход": -1.0, "доход": 1.0}.get(default_direction.lower())
        if sign is not None:
            amount = sign * abs(amount)
    return ParsedRow(
        account_id=account.id,
        op_date=moment.date().isoformat(),
        op_ts=moment.isoformat() if (moment.hour or moment.minute) else "",
        value_date=moment.date().isoformat(),
        amount=amount,
        currency=normalize_currency(groups.get("currency"), default_currency),
        purpose=(groups.get("purpose") or "").strip()[:500],
        counterparty=(groups.get("counterparty") or "").strip()[:200],
        counterparty_inn=re.sub(r"\D", "", groups.get("inn") or ""),
        mcc=_extract_mcc(groups.get("mcc")),
        balance_after=parse_amount(groups.get("balance")),
        card_mask=_extract_card_mask(groups.get("card")),
        raw_line=line.strip()[:400],
    )


def _pdf_generic_to_row(start, line, account, default_currency, default_direction, outcome) -> ParsedRow | None:
    moment = parse_dt(start.group("date"))
    body = start.group("body").strip()
    numbers, rest = trailing_numbers(body)
    if not numbers:
        return None
    if len(numbers) >= 2:
        amount_token, balance_token = numbers[-2], numbers[-1]
    else:
        amount_token, balance_token = numbers[-1], ""
    amount = parse_amount(amount_token)
    if amount is None:
        outcome.quarantine.append((line.strip()[:400], "не разобрана сумма"))
        return None
    if not amount_token.strip().startswith(("+", "-", "−")):
        sign = {"out": -1.0, "in": 1.0}.get(default_direction.lower())
        if sign is not None:
            amount = sign * abs(amount)
    purpose = re.sub(r"\s{2,}", " ", rest).strip(" -—|")
    return ParsedRow(
        account_id=account.id,
        op_date=moment.date().isoformat(),
        op_ts=moment.isoformat() if (moment.hour or moment.minute) else "",
        value_date=moment.date().isoformat(),
        amount=amount,
        currency=default_currency,
        purpose=purpose[:500],
        balance_after=parse_amount(balance_token),
        raw_line=line.strip()[:400],
    )


# ---------------------------------------------------------------------------
#  Точка входа
# ---------------------------------------------------------------------------

SUPPORTED_SUFFIXES = (".csv", ".txt", ".xlsx", ".xls", ".pdf")


def detect_profile(path: str | Path, settings):
    """Определить банк по СОДЕРЖИМОМУ файла.

    Нужно для настоящих выписок: имена файлов бывают вида «document (1).pdf»,
    и по имени банк не угадать. В профиле задаётся `detect = "БКС Банк"`.

    Считаем не просто «нашлось где-то в файле», а где именно: совпадение в шапке
    (первые ~1200 символов) весит 10, в остальном тексте — 1. Так выписка Сбера,
    где в описании операции упомянут «Озон Банк», не уедет в парсер Озона.
    """
    path = Path(path)
    if path.suffix.lower() != ".pdf":
        return None
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        head = "\n".join(
            (reader.pages[index].extract_text() or "") for index in range(min(2, len(reader.pages)))
        )
    except Exception:  # noqa: BLE001 — нечитаемый PDF просто не опознаётся
        return None
    top = head[:1200]
    best_profile = None
    best_score = 0
    for profile in settings.profiles:
        score = 0
        for pattern in profile.detect:
            try:
                if re.search(pattern, top, re.IGNORECASE):
                    score += 10
                elif re.search(pattern, head, re.IGNORECASE):
                    score += 1
            except re.error:
                continue
        if score > best_score:
            best_profile, best_score = profile, score
    return best_profile


def pdf_page_texts(path: str | Path, layout: bool = True) -> list[str]:
    """Текст всех страниц PDF. layout=True сохраняет колонки — на этом держится
    определение направления операции у банков, где нет знака у суммы."""
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    texts: list[str] = []
    for page in reader.pages:
        try:
            text = page.extract_text(extraction_mode="layout") if layout else page.extract_text()
        except TypeError:
            text = page.extract_text()
        texts.append(text or "")
    return texts


def parse_file(path: str | Path, settings, profile, account) -> ParseOutcome:
    path = Path(path)
    if profile is None:
        outcome = ParseOutcome()
        outcome.quarantine.append((str(path), "не найден профиль банка (см. config/profiles)"))
        return outcome

    if profile.parser:
        from .banks import get_parser

        bank_parser = get_parser(profile.parser)
        if bank_parser is None:
            outcome = ParseOutcome()
            outcome.quarantine.append((str(path), f"неизвестный парсер {profile.parser!r} в профиле банка"))
            return outcome
        # специализированный парсер сам читает реквизиты счёта из выписки
        outcome = bank_parser(path, profile, settings)
        if not outcome.currency:
            outcome.currency = normalize_currency(profile.source.get("currency"), settings.base_currency)
        return outcome

    if account is None:
        outcome = ParseOutcome()
        outcome.quarantine.append((str(path), f"счёт {profile.account_id!r} не описан в accounts.toml"))
        return outcome
    if profile.kind == "pdf":
        return parse_pdf(path, profile, account, settings)
    return parse_tabular(path, profile, account, settings)
