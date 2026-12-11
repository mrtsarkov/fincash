"""Импорт выписок: реестр файлов, дедупликация, карантин.

Дедупликация в три уровня:
  1. Файл: sha256. Повторно тот же файл не импортируется вообще.
  2. Операция внутри счёта: отпечаток + сравнение КАК МУЛЬТИМНОЖЕСТВО в пределах
     периода выписки (расширенного на dedup_slack_days). Поэтому повторная выгрузка
     «за те же 3 месяца» не задваивает операции, но три одинаковых покупки по 250 ₽
     в один день сохраняются все три.
  3. Если у операции есть остаток после неё, две строки с одинаковым отпечатком и
     одинаковым остатком — это точно дубль внутри одного файла.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import db, sources
from .model import ParsedRow, ParseOutcome
from .sources import SUPPORTED_SUFFIXES, parse_file
from .textutil import file_sha256, merchant_key, normalize_text, transaction_fingerprint


@dataclass
class ImportResult:
    file: str
    account_id: str = ""
    profile: str = ""
    period: str = ""
    parsed: int = 0
    inserted: int = 0
    duplicates: int = 0
    quarantined: int = 0
    status: str = "ok"
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "file": self.file,
            "account_id": self.account_id,
            "profile": self.profile,
            "period": self.period,
            "parsed": self.parsed,
            "inserted": self.inserted,
            "duplicates": self.duplicates,
            "quarantined": self.quarantined,
            "status": self.status,
            "note": self.note,
        }


def iter_files(path: str | Path) -> list[Path]:
    path = Path(path)
    if path.is_file():
        return [path]
    files: list[Path] = []
    for item in sorted(path.rglob("*")):
        if item.is_file() and item.suffix.lower() in SUPPORTED_SUFFIXES:
            files.append(item)
    return files


def import_path(conn, path: str | Path, settings, profile_name: str | None = None,
                force: bool = False) -> list[ImportResult]:
    results = []
    for file_path in iter_files(path):
        results.append(import_file(conn, file_path, settings, profile_name=profile_name, force=force))
    return results


def import_file(conn, path: str | Path, settings, profile_name: str | None = None,
                force: bool = False) -> ImportResult:
    path = Path(path)
    try:
        display = str(path.relative_to(settings.root))
    except ValueError:
        display = str(path)
    result = ImportResult(file=display)

    profile = settings.profile_for_file(path, explicit=profile_name)
    if profile is None:
        profile = sources.detect_profile(path, settings)   # по содержимому выписки
    if profile is None:
        result.status = "пропущен"
        result.note = "банк не опознан: для этого файла нет профиля в config/profiles"
        _record_skipped(conn, path, result.note)
        return result
    result.profile = profile.name

    account = settings.accounts.get(profile.account_id) if profile.account_id else None
    if account is None and profile.account_id and not profile.account_from_file and not profile.parser:
        result.status = "ошибка"
        result.note = f"счёт {profile.account_id!r} не описан в config/accounts.toml"
        _record_skipped(conn, path, result.note)
        return result

    sha = file_sha256(path)
    if not force:
        existing = conn.execute("SELECT id, imported_at FROM imports WHERE file_sha256 = ?", (sha,)).fetchone()
        if existing:
            result.status = "пропущен"
            result.note = f"этот файл уже импортирован {existing['imported_at']} (import #{existing['id']})"
            return result

    outcome = parse_file(path, settings, profile, account)

    # Защита от неверно подобранного профиля: если разобрать не удалось ничего,
    # это ошибка с понятным текстом, а не «пустой» импорт.
    if not outcome.rows and not outcome.account_hint:
        reason = outcome.quarantine[0][1] if outcome.quarantine else "ни одной операции не найдено"
        result.status = "ошибка"
        result.note = f"файл не разобран ({reason}) — вероятно, профиль банка подобран неверно"
        _record_skipped(conn, path, result.note)
        return result

    # Счёт определяем по номеру из САМОЙ выписки: имя файла ничего не гарантирует.
    if outcome.account_hint:
        found = settings.account_by_number(outcome.account_hint)
        if found is None:
            owner = f", владелец: {outcome.holder}" if outcome.holder else ""
            result.status = "ошибка"
            result.note = (f"в выписке счёт {outcome.account_hint}{owner} — его нет в "
                           f"config/accounts.toml. Добавьте счёт и повторите импорт")
            _record_skipped(conn, path, result.note)
            return result
        account = found
    if account is None:
        result.status = "ошибка"
        result.note = "не удалось определить счёт: нет номера в выписке и нет account_id в профиле"
        _record_skipped(conn, path, result.note)
        return result

    for row in outcome.rows:
        row.account_id = account.id
    result.account_id = account.id
    period = _period(outcome.rows, outcome)
    result.period = period
    if outcome.holder and not account.owner:
        account.owner = outcome.holder

    import_id = _create_import(conn, path, sha, profile, account, outcome, period)
    inserted, duplicates = _insert_rows(conn, outcome.rows, settings, import_id)

    for raw_line, reason in outcome.quarantine:
        conn.execute(
            "INSERT INTO quarantine (import_id, raw_line, reason, created_at) VALUES (?, ?, ?, ?)",
            (import_id, raw_line, reason, db.now_iso()),
        )
    conn.execute(
        """UPDATE imports SET rows_parsed = ?, rows_inserted = ?, rows_duplicate = ?,
           rows_quarantined = ?, note = ? WHERE id = ?""",
        (len(outcome.rows), inserted, duplicates, len(outcome.quarantine),
         (outcome.note or f"владелец: {outcome.holder}")[:500], import_id),
    )
    _save_totals(conn, import_id, account, outcome)
    conn.commit()

    result.parsed = len(outcome.rows)
    result.inserted = inserted
    result.duplicates = duplicates
    result.quarantined = len(outcome.quarantine)
    result.note = (outcome.note or outcomes_note(outcome))[:200]
    result.status = "импортирован" if inserted else ("дубли" if duplicates else "пусто")
    return result


def outcomes_note(outcome: ParseOutcome) -> str:
    parts = []
    if outcome.holder:
        parts.append(f"владелец: {outcome.holder}")
    if outcome.account_hint:
        parts.append(f"счёт {outcome.account_hint}")
    if outcome.totals:
        parts.append("итоги банка прочитаны")
    return "; ".join(parts)


def _record_skipped(conn, path: Path, reason: str) -> None:
    conn.execute(
        "INSERT INTO import_skipped (file_path, reason, created_at) VALUES (?, ?, ?)",
        (str(path), reason, db.now_iso()),
    )
    conn.commit()


def _save_totals(conn, import_id: int, account, outcome: ParseOutcome) -> None:
    totals = outcome.totals or {}
    if not totals and not outcome.holder:
        return
    conn.execute(
        """INSERT INTO statement_totals (import_id, account_id, account_number, holder, currency,
                                         period_start, period_end, opening, closing,
                                         income_total, expense_total, cards, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            import_id, account.id, outcome.account_hint or "", outcome.holder or account.owner,
            outcome.currency or account.currency,
            outcome.period_start, outcome.period_end,
            totals.get("opening"), totals.get("closing"),
            totals.get("income"), totals.get("expense"),
            ", ".join(outcome.cards), db.now_iso(),
        ),
    )


def _period(rows: list[ParsedRow], outcome: ParseOutcome | None = None) -> str:
    if outcome is not None and outcome.period_start and outcome.period_end:
        return f"{outcome.period_start}..{outcome.period_end}"
    if not rows:
        return ""
    dates = sorted(row.op_date for row in rows)
    return f"{dates[0]}..{dates[-1]}"


def _create_import(conn, path: Path, sha: str, profile, account, outcome: ParseOutcome, period: str) -> int:
    cursor = conn.execute(
        """INSERT INTO imports (file_path, file_sha256, profile, bank, account_id, period_start,
                                period_end, imported_at, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(path), sha, profile.name, account.bank, account.id,
         period.split("..")[0] if period else None,
         period.split("..")[1] if period and ".." in period else None,
         db.now_iso(), None),
    )
    return int(cursor.lastrowid)


def _insert_rows(conn, rows: list[ParsedRow], settings, import_id: int) -> tuple[int, int]:
    """Вставляет строки, отбрасывая уже известные. Возвращает (вставлено, дублей)."""
    if not rows:
        return 0, 0

    # Порядок строк внутри файла: по нему потом проверяется цепочка остатков
    # (у Сбера две даты — операция и обработка, и остаток идёт по обработке).
    for index, row in enumerate(rows):
        if not row.seq:
            row.seq = index

    dates = sorted(row.op_date for row in rows)
    slack = timedelta(days=int(settings.dedup_slack_days))
    window_start = (date.fromisoformat(dates[0]) - slack).isoformat()
    window_end = (date.fromisoformat(dates[-1]) + slack).isoformat()

    grouped: dict[str, list[ParsedRow]] = {}
    for row in rows:
        account = settings.accounts.get(row.account_id)
        currency = row.currency or (account.currency if account else settings.base_currency)
        fingerprint = transaction_fingerprint(
            row.account_id, row.op_date, row.amount, currency, row.purpose, row.balance_after, row.op_ts
        )
        grouped.setdefault(fingerprint, []).append(row)

    accounts_in_batch = {row.account_id for row in rows}
    existing: dict[tuple[str, str], int] = {}
    for account_id in accounts_in_batch:
        for record in conn.execute(
            """SELECT fingerprint, COUNT(*) AS cnt FROM transactions
               WHERE account_id = ? AND op_date BETWEEN ? AND ?
               GROUP BY fingerprint""",
            (account_id, window_start, window_end),
        ):
            existing[(account_id, record["fingerprint"])] = record["cnt"]

    inserted = 0
    duplicates = 0
    seen_in_run: dict[tuple[str, str], int] = {}
    for fingerprint, group in grouped.items():
        account_id = group[0].account_id
        account = settings.accounts.get(account_id)
        currency = group[0].currency or (account.currency if account else settings.base_currency)
        group.sort(key=lambda row: (row.op_date, row.op_ts))

        # (3) внутри файла: одинаковый отпечаток И одинаковый остаток = дубль
        if group[0].balance_after is not None:
            unique_balances = {row.balance_after for row in group}
            if len(unique_balances) < len(group):
                keep: list[ParsedRow] = []
                seen_balance: set[float] = set()
                for row in group:
                    if row.balance_after in seen_balance:
                        duplicates += 1
                        _log_dedup(conn, import_id, fingerprint, None, "дубль внутри файла (совпал остаток)",
                                   row, "")
                        continue
                    seen_balance.add(row.balance_after)
                    keep.append(row)
                group = keep
                if not group:
                    continue

        already = existing.get((account_id, fingerprint), 0) + seen_in_run.get((account_id, fingerprint), 0)
        keep_count = max(0, len(group) - already)
        skipped = group[: len(group) - keep_count]
        for row in skipped:
            duplicates += 1
            previous = conn.execute(
                "SELECT id FROM transactions WHERE account_id = ? AND fingerprint = ? LIMIT 1",
                (account_id, fingerprint),
            ).fetchone()
            _log_dedup(conn, import_id, fingerprint, previous["id"] if previous else None,
                       "операция уже есть в базе (повторная выгрузка периода)", row, "")

        seq = already
        for row in group[len(group) - keep_count:]:
            seq += 1
            tx_id = f"tx_{fingerprint[:20]}_{seq}"
            conn.execute(
                """INSERT OR IGNORE INTO transactions
                   (id, fingerprint, account_id, import_id, op_date, op_ts, value_date, amount, currency,
                    direction, purpose, purpose_norm, counterparty, counterparty_key, counterparty_inn,
                    mcc, bank_category, balance_after, card_mask, doc_number, created_at, raw_line, source_seq)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tx_id, fingerprint, account_id, import_id, row.op_date, row.op_ts or None,
                    row.value_date or row.op_date, row.amount, currency,
                    "in" if row.amount > 0 else "out",
                    row.purpose, normalize_text(row.purpose),
                    row.counterparty, merchant_key(row.counterparty), row.counterparty_inn,
                    row.mcc, row.bank_category, row.balance_after, row.card_mask, row.doc_number,
                    db.now_iso(), row.raw_line, row.seq,
                ),
            )
            inserted += 1
        seen_in_run[(account_id, fingerprint)] = seen_in_run.get((account_id, fingerprint), 0) + keep_count
    return inserted, duplicates


def _log_dedup(conn, import_id: int, fingerprint: str, kept_tx_id: str | None, reason: str,
               row: ParsedRow, existing_ref: str) -> None:
    conn.execute(
        """INSERT INTO dedup_log (import_id, fingerprint, kept_tx_id, reason, op_date, amount,
                                  purpose, existing_ref, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (import_id, fingerprint, kept_tx_id, reason, row.op_date, row.amount,
         row.purpose[:300], existing_ref, db.now_iso()),
    )
