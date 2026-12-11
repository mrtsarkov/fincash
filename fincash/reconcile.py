"""Сверка: сходится ли движение денег с изменением остатка.

Это главный контроль качества. Если по счёту «начало + движение = конец» не
сходится, значит часть операций потерялась (или разобралась дважды) — и отчёту
верить нельзя. Проверяем по дням, не требуя порядка операций внутри дня.
"""

from __future__ import annotations

from dataclasses import dataclass, field

TOLERANCE = 0.01


@dataclass
class AccountReconcile:
    account_id: str
    bank: str = ""
    name: str = ""
    currency: str = ""
    has_balances: bool = False
    opening: float | None = None
    closing: float | None = None
    movement_in: float = 0.0
    movement_out: float = 0.0
    days: int = 0
    issues: list[dict] = field(default_factory=list)
    chain_breaks: int = 0
    chain_examples: list[dict] = field(default_factory=list)
    chain_direction: str = ""

    @property
    def movement(self) -> float:
        return self.movement_in - self.movement_out

    @property
    def delta(self) -> float | None:
        if self.opening is None or self.closing is None:
            return None
        return self.closing - self.opening

    @property
    def reconciled(self) -> bool:
        if not self.has_balances:
            return False
        delta = self.delta
        if delta is None:
            return False
        return self.chain_breaks == 0 and abs(delta - self.movement) < TOLERANCE and not self.issues


def _chain(rows: list[dict], opening: float) -> tuple[int, list[dict], float]:
    """Идём по строкам и проверяем: предыдущий остаток + операция = остаток в выписке."""
    breaks = 0
    examples: list[dict] = []
    previous = round(float(opening), 2)
    for row in rows:
        expected = round(previous + float(row["amount"]), 2)
        balance = row["balance_after"]
        if balance is None:
            previous = expected
            continue
        if abs(float(balance) - expected) > TOLERANCE:
            breaks += 1
            if len(examples) < 5:
                examples.append(
                    {
                        "account_id": row.get("account_id", ""),
                        "op_date": str(row["op_date"]),
                        "expected": expected,
                        "actual": round(float(balance), 2),
                        "diff": round(float(balance) - expected, 2),
                        "note": (row.get("purpose") or "")[:120],
                    }
                )
        previous = round(float(balance), 2)
    return breaks, examples, previous


def reconcile_accounts(conn, settings) -> dict:
    """Проверка по каждому счёту.

    Если банк печатает остаток после каждой операции — проверяем цепочку
    «предыдущий остаток + операция = остаток в выписке». Направление обхода
    выбираем сами: БКС печатает операции от старых к новым, Сбер и Озон —
    от новых к старым, и цепочка сходится только в правильном направлении.

    Если построчных остатков нет (БКС, Озон) — проверять здесь нечего, и
    настоящей проверкой становится сверка с итогами банка (check_statement_totals).
    """
    accounts = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM accounts")}
    report: list[AccountReconcile] = []

    for account_id, account in accounts.items():
        rows = [dict(row) for row in conn.execute(
            """SELECT id, account_id, op_date, value_date, amount, balance_after, purpose
               FROM transactions WHERE account_id = ?
               ORDER BY import_id, source_seq, op_date""",
            (account_id,),
        )]
        item = AccountReconcile(
            account_id=account_id,
            bank=account.get("bank") or "",
            name=account.get("name") or "",
            currency=account.get("currency") or settings.base_currency,
        )
        if not rows:
            report.append(item)
            continue

        item.has_balances = any(row["balance_after"] is not None for row in rows)
        item.days = len({str(row["op_date"]) for row in rows})
        item.movement_in = round(sum(float(row["amount"]) for row in rows if float(row["amount"]) > 0), 2)
        item.movement_out = round(-sum(float(row["amount"]) for row in rows if float(row["amount"]) < 0), 2)

        variants = []
        for label, ordered in (("по документу", rows), ("в обратном порядке", list(reversed(rows)))):
            opening = account.get("opening_balance")
            if opening is None:
                first = next((row for row in ordered if row["balance_after"] is not None), None)
                if first is None:
                    continue
                opening = float(first["balance_after"]) - float(first["amount"])
            breaks, examples, closing = _chain(ordered, float(opening))
            variants.append((breaks, label, round(float(opening), 2), closing, examples))

        if variants:
            breaks, label, opening, closing, examples = min(variants, key=lambda variant: variant[0])
            item.chain_breaks = breaks
            item.chain_examples = examples
            item.chain_direction = label
            item.opening = opening
            item.closing = round(closing, 2)
        else:
            item.opening = round(float(account.get("opening_balance") or 0.0), 2)
            item.closing = round(item.opening + item.movement, 2)

        report.append(item)

    issues = [issue for item in report for issue in item.chain_examples]
    return {
        "accounts": [
            {
                "account_id": item.account_id,
                "bank": item.bank,
                "name": item.name,
                "currency": item.currency,
                "has_balances": item.has_balances,
                "opening": item.opening,
                "closing": item.closing,
                "movement_in": item.movement_in,
                "movement_out": item.movement_out,
                "movement": round(item.movement, 2),
                "delta": None if item.delta is None else round(item.delta, 2),
                "days": item.days,
                "chain_breaks": item.chain_breaks,
                "chain_direction": item.chain_direction,
                "issues": item.chain_breaks,
                "reconciled": item.reconciled,
            }
            for item in report
        ],
        "issues": issues,
        "ok": not issues,
    }


def check_statement_totals(conn, settings) -> list[dict]:
    """Сверка с итогами, которые банк печатает в шапке выписки.

    Это самая сильная проверка: если наши суммы поступлений и списаний совпали
    с банковскими, значит разобраны все операции и ни одна не потерялась.
    """
    from pathlib import Path

    rows = [dict(row) for row in conn.execute(
        """SELECT st.*, i.file_path FROM statement_totals st
           LEFT JOIN imports i ON i.id = st.import_id
           ORDER BY st.id DESC"""
    )]
    checks: list[dict] = []
    seen: set = set()
    for row in rows:
        key = (row["account_id"], row["period_start"], row["period_end"])
        if key in seen:
            continue
        seen.add(key)

        where = "account_id = ?"
        params: list = [row["account_id"]]
        if row["period_start"] and row["period_end"]:
            where += " AND op_date BETWEEN ? AND ?"
            params += [row["period_start"], row["period_end"]]
        aggregate = conn.execute(
            f"""SELECT COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END), 0) AS income,
                       COALESCE(SUM(CASE WHEN amount < 0 THEN -amount ELSE 0 END), 0) AS expense,
                       COUNT(*) AS operations
                FROM transactions WHERE {where}""",
            params,
        ).fetchone()

        declared_income = row["income_total"]
        declared_expense = row["expense_total"]
        checks.append(
            {
                "account_id": row["account_id"],
                "file": Path(row["file_path"]).name if row["file_path"] else "",
                "period": f'{row["period_start"] or ""}..{row["period_end"] or ""}',
                "holder": row["holder"] or "",
                "currency": row["currency"] or settings.base_currency,
                "opening": row["opening"],
                "closing": row["closing"],
                "declared_income": declared_income,
                "declared_expense": declared_expense,
                "computed_income": round(float(aggregate["income"]), 2),
                "computed_expense": round(float(aggregate["expense"]), 2),
                "operations": int(aggregate["operations"]),
                "income_diff": None if declared_income is None else round(float(aggregate["income"]) - declared_income, 2),
                "expense_diff": None if declared_expense is None else round(float(aggregate["expense"]) - declared_expense, 2),
                "ok": (
                    (declared_income is None or abs(float(aggregate["income"]) - declared_income) < 0.02)
                    and (declared_expense is None or abs(float(aggregate["expense"]) - declared_expense) < 0.02)
                ),
            }
        )
    return checks


def data_quality(conn, settings, reconcile: dict | None = None) -> dict:
    """Панель доверия к отчёту: сколько данных разобрано, что осталось непонятным."""
    total = conn.execute("SELECT COUNT(*) AS c FROM transactions").fetchone()["c"]
    unknown = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(ABS(amount)), 0) AS s FROM transactions WHERE category = 'Без категории' AND is_transfer = 0"
    ).fetchone()
    transfers = conn.execute(
        "SELECT COUNT(*) AS c, COALESCE(SUM(ABS(amount)), 0) AS s FROM transactions WHERE is_transfer = 1"
    ).fetchone()
    dedup = conn.execute("SELECT COUNT(*) AS c FROM dedup_log").fetchone()["c"]
    quarantine = conn.execute("SELECT COUNT(*) AS c FROM quarantine").fetchone()["c"]
    quarantine_recent = [
        dict(row) for row in conn.execute(
            "SELECT raw_line, reason FROM quarantine ORDER BY id DESC LIMIT 5"
        )
    ]
    candidates = conn.execute(
        "SELECT COUNT(*) AS c FROM transfer_candidates WHERE status = 'candidate'"
    ).fetchone()["c"]
    llm_calls = conn.execute("SELECT COUNT(*) AS c FROM llm_calls").fetchone()["c"]
    llm_errors = conn.execute("SELECT COUNT(*) AS c FROM llm_calls WHERE ok = 0").fetchone()["c"]
    skipped = [
        dict(row) for row in conn.execute(
            "SELECT file_path, reason FROM import_skipped ORDER BY id DESC LIMIT 20"
        )
    ]
    statement_checks = check_statement_totals(conn, settings)

    return {
        "transactions": total,
        "unknown_count": unknown["c"],
        "unknown_sum": round(float(unknown["s"]), 2),
        "unknown_share": round(unknown["c"] / total, 4) if total else 0.0,
        "transfer_legs": transfers["c"],
        "transfer_sum": round(float(transfers["s"]), 2),
        "dedup_events": dedup,
        "quarantine_count": quarantine,
        "quarantine_samples": quarantine_recent,
        "transfer_candidates": candidates,
        "llm_calls": llm_calls,
        "llm_errors": llm_errors,
        "reconcile_issues": len(reconcile["issues"]) if reconcile else None,
        "statement_checks": statement_checks,
        "statement_checks_failed": sum(1 for check in statement_checks if not check["ok"]),
        "skipped_files": skipped,
    }
