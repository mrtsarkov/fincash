"""Склейка переводов между своими счетами.

Это главный ответ на вопрос «как не удвоить деньги»: перевод со своего счёта
на свой — не доход и не расход, а перемещение. Поэтому обе ноги получают
общий transfer_group и исключаются из P&L.

Связываем только при наличии ПРИЗНАКА «своё» (номер своего счёта/карты, ИНН,
ФИО, явный маркер «между своими счетами»). Совпадения только по сумме и дате
недостаточно: так можно склеить оплату в магазине с зачислением зарплаты.
Слабые совпадения уходят в очередь ручного разбора.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import db
from .textutil import normalize_text, only_digits, short_hash, squeeze

TRANSFER_SOURCE = "transfer_matcher"

# Банки печатают в назначении служебный хвост «Операция по карте/счету ****1234».
# Это идентификатор операции, а НЕ признак того, что деньги ушли себе:
# он есть у каждой строки. Вырезаем его перед поиском «своих» признаков.
BOILERPLATE = re.compile(r"операц\w*\s+по\s+(?:карте|счету|счёту)\s*[*•]*\s*\d{4}", re.IGNORECASE)


def clean_text(*parts: str | None) -> str:
    text = " ".join(part for part in parts if part)
    text = BOILERPLATE.sub(" ", text)
    return normalize_text(text)


@dataclass
class Pair:
    out_id: str
    in_id: str
    score: float
    reasons: list[str] = field(default_factory=list)
    fee_diff: float = 0.0
    auto: bool = True


def _digits_with_mask(text: str | None) -> str:
    return only_digits(text or "")


def own_evidence(tx: dict, settings) -> list[str]:
    """Признаки того, что контрагент операции — сам владелец."""
    reasons: list[str] = []
    text = clean_text(tx.get("purpose"), tx.get("counterparty"))
    slim = squeeze(text)
    digits = _digits_with_mask(text)

    for account_number in settings.own_accounts:
        number = only_digits(account_number)
        if number and len(number) >= 6 and number[-10:] in digits:
            reasons.append("номер своего счёта")
            break

    for card in settings.own_cards:
        tail = only_digits(card)[-4:]
        if tail and len(tail) == 4 and re.search(rf"(?<!\d){tail}(?!\d)", digits):
            reasons.append("номер своей карты")
            break

    for inn in settings.own_inns:
        if inn and inn in digits:
            reasons.append("ИНН владельца")
            break

    # Номер своего телефона: банки пишут его в переводах по СБП. Но тот же номер
    # встречается в оплате мобильной связи, поэтому учитываем только рядом
    # с признаком перевода.
    if any(normalize_text(marker) in text for marker in settings.transfer_markers if marker):
        for phone in settings.own_phones:
            digits_phone = only_digits(phone)
            if len(digits_phone) >= 10 and digits_phone[-10:] in digits:
                reasons.append("свой номер телефона")
                break

    for name in settings.own_names:
        name_slim = squeeze(name)
        if not name_slim:
            continue
        surname = name_slim.split()[0] if name_slim else ""
        if name_slim in slim or (len(surname) >= 5 and surname in slim):
            reasons.append("ФИО владельца")
            break

    for marker in settings.strong_markers:
        marker_norm = normalize_text(marker)
        if marker_norm and marker_norm in text:
            reasons.append(f"маркер «{marker_norm}»")
            break

    return reasons


def weak_marker_evidence(tx: dict, settings) -> bool:
    """Есть ли в операции хоть какой-то признак перевода (включая категорию банка).

    Сильные маркеры («на свой счёт», «погашение задолженности») тоже считаются:
    они описывают перемещение денег, а не покупку.
    """
    text = clean_text(tx.get("purpose"), tx.get("counterparty"), tx.get("bank_category"))
    markers = list(settings.transfer_markers) + list(settings.strong_markers)
    return any(normalize_text(marker) in text for marker in markers if marker)


def cash_evidence(tx: dict, settings) -> bool:
    text = clean_text(tx.get("purpose"), tx.get("bank_category"), tx.get("counterparty"))
    return any(normalize_text(marker) in text for marker in settings.cash_markers if marker)


def _date_diff(a: dict, b: dict) -> int:
    try:
        first = date.fromisoformat(str(a["op_date"]))
        second = date.fromisoformat(str(b["op_date"]))
    except (ValueError, TypeError):
        return 999
    return abs((first - second).days)


def pair_score(out_tx: dict, in_tx: dict, settings) -> Pair | None:
    """Оценка пары «списание → зачисление». None — пара невозможна."""
    if out_tx["account_id"] == in_tx["account_id"]:
        return None
    if out_tx["amount"] >= 0 or in_tx["amount"] <= 0:
        return None
    if out_tx["currency"] != in_tx["currency"]:
        max_days = settings.transfer_max_days_fx
    else:
        max_days = settings.transfer_max_days
    days = _date_diff(out_tx, in_tx)
    if days > max_days:
        return None
    # Пара — это перемещение денег, а не покупка, в которой просто упомянута
    # наша карта. Признак перевода нужен хотя бы на одной ноге... либо признак
    # «свой» должен быть на ОБЕИХ ногах: банки часто печатают в СБП только имя
    # получателя («Иванов И.И.») без слова «перевод».
    both_own = bool(own_evidence(out_tx, settings)) and bool(own_evidence(in_tx, settings))
    if not weak_marker_evidence(out_tx, settings) and not weak_marker_evidence(in_tx, settings) and not both_own:
        return None

    reasons: list[str] = []
    same_currency = out_tx["currency"] == in_tx["currency"]
    amount_out = abs(float(out_tx["amount"]))
    amount_in = float(in_tx["amount"])
    fee_diff = 0.0

    if same_currency:
        if amount_in > amount_out + 0.01:
            return None
        diff = amount_out - amount_in
        tolerance = max(float(settings.fee_tolerance_abs), amount_out * float(settings.fee_tolerance_pct))
        if diff <= 0.01:
            amount_score = 1.0
            reasons.append("суммы совпали")
        elif diff <= tolerance:
            amount_score = 0.8
            fee_diff = diff
            reasons.append(f"разница {diff:.2f} похожа на комиссию")
        else:
            return None
    else:
        # Валютную пару по сумме не проверить: курс неизвестен. Опираемся на
        # признак «свой счёт» и близость дат, а расхождение честно помечаем.
        amount_score = 0.5
        reasons.append("разные валюты: сумма не сверяется, нужен признак «свой»")

    evidence = own_evidence(out_tx, settings) + own_evidence(in_tx, settings)
    if evidence:
        identity_score = 1.0
        reasons.extend(dict.fromkeys(evidence))
        reasons.append("есть признак «свой»")
    elif weak_marker_evidence(out_tx, settings) and weak_marker_evidence(in_tx, settings):
        identity_score = 0.35
        reasons.append("только слабый маркер «перевод»")
    else:
        identity_score = 0.0

    date_score = 1.0 if days <= 1 else 0.6
    score = 0.30 * date_score + 0.35 * amount_score + 0.35 * identity_score
    if not evidence and same_currency and days == 0:
        score = min(score, 0.55)  # «сумма и дата» без признака «свой» — не автопара
    return Pair(out_id=out_tx["id"], in_id=in_tx["id"], score=round(score, 4),
                reasons=reasons, fee_diff=round(fee_diff, 2))


def _fetch_rows(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT id, account_id, op_date, amount, currency, purpose, counterparty, counterparty_inn,
                  card_mask, category_source, is_transfer, transfer_group
           FROM transactions ORDER BY op_date"""
    ).fetchall()
    return [dict(row) for row in rows]


def rebuild_matches(conn, settings) -> dict:
    """Пересчитать пары переводов. Ручные решения (status='manual') сохраняются."""
    manual = {
        (row["out_tx"], row["in_tx"])
        for row in conn.execute("SELECT out_tx, in_tx FROM transfer_candidates WHERE status = 'manual'")
    }
    manual_ids = {tx for pair in manual for tx in pair}

    conn.execute(
        """UPDATE transactions SET is_transfer = 0, transfer_group = NULL, transfer_role = NULL,
                  transfer_fee = NULL, category = NULL, category_type = NULL, category_source = NULL
           WHERE category_source = ?""",
        (TRANSFER_SOURCE,),
    )
    conn.execute("DELETE FROM transfer_candidates WHERE status IN ('candidate', 'auto')")

    rows = [row for row in _fetch_rows(conn) if row["id"] not in manual_ids]
    outs = [row for row in rows if row["amount"] < 0]
    ins = [row for row in rows if row["amount"] > 0]

    by_date: dict[str, list[dict]] = {}
    for row in ins:
        by_date.setdefault(str(row["op_date"]), []).append(row)

    date_by_id = {row["id"]: str(row["op_date"]) for row in rows}
    candidates: list[Pair] = []
    for out_tx in outs:
        try:
            base = date.fromisoformat(str(out_tx["op_date"]))
        except (ValueError, TypeError):
            continue
        for offset in range(-settings.transfer_max_days_fx, settings.transfer_max_days_fx + 1):
            day = (base + timedelta(days=offset)).isoformat()
            for in_tx in by_date.get(day, []):
                pair = pair_score(out_tx, in_tx, settings)
                if pair is not None:
                    candidates.append(pair)

    candidates.sort(key=lambda pair: (
        -pair.score,
        _days_between(date_by_id.get(pair.out_id, ""), date_by_id.get(pair.in_id, "")),
    ))

    used_out: set[str] = set()
    used_in: set[str] = set()
    auto_pairs: list[Pair] = []
    review_pairs: list[Pair] = []
    for pair in candidates:
        if pair.out_id in used_out or pair.in_id in used_in:
            continue
        has_identity = "есть признак «свой»" in pair.reasons
        if pair.score >= float(settings.auto_pair_score) and has_identity:
            used_out.add(pair.out_id)
            used_in.add(pair.in_id)
            auto_pairs.append(pair)
        elif pair.score >= float(settings.review_score):
            review_pairs.append(pair)

    for pair in auto_pairs:
        group = "tr_" + short_hash(pair.out_id, pair.in_id)[:10]
        conn.execute(
            """UPDATE transactions SET is_transfer = 1, transfer_group = ?, transfer_role = 'out',
                      transfer_fee = ?, category = ?, category_type = 'transfer', category_source = ?,
                      category_conf = ?
               WHERE id = ?""",
            (group, pair.fee_diff or None, settings.transfer_category, TRANSFER_SOURCE, pair.score, pair.out_id),
        )
        conn.execute(
            """UPDATE transactions SET is_transfer = 1, transfer_group = ?, transfer_role = 'in',
                      transfer_fee = ?, category = ?, category_type = 'transfer', category_source = ?,
                      category_conf = ?
               WHERE id = ?""",
            (group, None, settings.transfer_category, TRANSFER_SOURCE, pair.score, pair.in_id),
        )
        conn.execute(
            """INSERT OR REPLACE INTO transfer_candidates (out_tx, in_tx, score, reasons, fee_diff,
                                                           status, created_at)
               VALUES (?, ?, ?, ?, ?, 'auto', ?)""",
            (pair.out_id, pair.in_id, pair.score, "; ".join(pair.reasons), pair.fee_diff, db.now_iso()),
        )

    # оставляем в очереди только пары с уникальными сторонами, чтобы человек не смотрел дубли
    queued_out: set[str] = set()
    queued_in: set[str] = set()
    queued = 0
    for pair in review_pairs:
        if pair.out_id in queued_out or pair.in_id in queued_in:
            continue
        queued_out.add(pair.out_id)
        queued_in.add(pair.in_id)
        conn.execute(
            """INSERT OR REPLACE INTO transfer_candidates (out_tx, in_tx, score, reasons, fee_diff,
                                                           status, created_at)
               VALUES (?, ?, ?, ?, ?, 'candidate', ?)""",
            (pair.out_id, pair.in_id, pair.score, "; ".join(pair.reasons), pair.fee_diff, db.now_iso()),
        )
        queued += 1

    conn.commit()
    return {
        "paired": len(auto_pairs),
        "candidates": queued,
        "manual": len(manual),
        "volume": round(sum(abs(float(conn.execute(
            "SELECT amount FROM transactions WHERE id = ?", (pair.out_id,)).fetchone()["amount"]))
            for pair in auto_pairs), 2),
    }


def _days_between(first: str, second: str) -> int:
    try:
        return abs((date.fromisoformat(first) - date.fromisoformat(second)).days)
    except (ValueError, TypeError):
        return 999


def confirm_candidate(conn, settings, candidate_id: int) -> bool:
    row = conn.execute("SELECT * FROM transfer_candidates WHERE id = ?", (candidate_id,)).fetchone()
    if row is None:
        return False
    group = "tr_" + short_hash(row["out_tx"], row["in_tx"])[:10]
    conn.execute(
        """UPDATE transactions SET is_transfer = 1, transfer_group = ?, transfer_role = 'out',
                  transfer_fee = ?, category = ?, category_type = 'transfer', category_source = ?,
                  category_conf = 1.0
           WHERE id = ?""",
        (group, row["fee_diff"], settings.transfer_category, TRANSFER_SOURCE, row["out_tx"]),
    )
    conn.execute(
        """UPDATE transactions SET is_transfer = 1, transfer_group = ?, transfer_role = 'in',
                  category = ?, category_type = 'transfer', category_source = ?, category_conf = 1.0
           WHERE id = ?""",
        (group, settings.transfer_category, TRANSFER_SOURCE, row["in_tx"]),
    )
    conn.execute("UPDATE transfer_candidates SET status = 'manual' WHERE id = ?", (candidate_id,))
    conn.commit()
    return True


def reject_candidate(conn, candidate_id: int) -> bool:
    cursor = conn.execute("UPDATE transfer_candidates SET status = 'rejected' WHERE id = ?", (candidate_id,))
    conn.commit()
    return cursor.rowcount > 0


def list_candidates(conn, status: str = "candidate") -> list[dict]:
    rows = conn.execute(
        """SELECT c.*, o.op_date AS out_date, o.purpose AS out_purpose, o.amount AS out_amount,
                  o.account_id AS out_account, o.currency AS out_currency,
                  i.op_date AS in_date, i.purpose AS in_purpose, i.amount AS in_amount,
                  i.account_id AS in_account
           FROM transfer_candidates c
           JOIN transactions o ON o.id = c.out_tx
           JOIN transactions i ON i.id = c.in_tx
           WHERE c.status = ?
           ORDER BY c.score DESC, c.id""",
        (status,),
    ).fetchall()
    return [dict(row) for row in rows]


def transfer_groups(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT transfer_group,
                  SUM(CASE WHEN transfer_role = 'out' THEN -amount ELSE 0 END) AS out_amount,
                  SUM(CASE WHEN transfer_role = 'in'  THEN  amount ELSE 0 END) AS in_amount,
                  MIN(op_date) AS op_date,
                  SUM(COALESCE(transfer_fee, 0)) AS fee,
                  COUNT(*) AS legs
           FROM transactions WHERE is_transfer = 1 AND transfer_group IS NOT NULL
           GROUP BY transfer_group ORDER BY op_date"""
    ).fetchall()
    result = []
    for row in rows:
        legs = conn.execute(
            """SELECT id, account_id, transfer_role, amount, currency, purpose, op_date
               FROM transactions WHERE transfer_group = ? ORDER BY transfer_role""",
            (row["transfer_group"],),
        ).fetchall()
        item = dict(row)
        item["legs"] = [dict(leg) for leg in legs]
        result.append(item)
    return result
