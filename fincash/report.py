"""Отчёт: аналитика по операциям, HTML с графиками и Excel-выгрузка."""

from __future__ import annotations

import json
import statistics
from datetime import datetime
from pathlib import Path

from . import charts, db, reconcile as reconcile_mod
from .categorize import unknown_clusters
from .charts import esc, short_money
from .settings import DEFAULT_CATEGORY
from .textutil import money

EXPENSE_TYPES = ("expense", "fee")
INCOME_TYPES = ("income",)


# ---------------------------------------------------------------------------
#  Аналитика
# ---------------------------------------------------------------------------

def load_transactions(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT t.*, a.bank AS bank, a.name AS account_name, a.kind AS account_kind
           FROM transactions t LEFT JOIN accounts a ON a.id = t.account_id
           ORDER BY t.op_date, t.id"""
    ).fetchall()
    return [dict(row) for row in rows]


def build_analytics(conn, settings) -> dict:
    transactions = load_transactions(conn)
    accounts = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM accounts")}
    currency = settings.base_currency

    def amount_of(tx: dict) -> float:
        return float(tx["amount"] or 0)

    def in_base(tx: dict) -> float:
        """Для простоты: валютные операции показываем отдельно, в итоги берём только базовую валюту."""
        return amount_of(tx) if (tx["currency"] or currency) == currency else 0.0

    months = sorted({str(tx["op_date"])[:7] for tx in transactions})
    monthly = []
    for month in months:
        bucket = [tx for tx in transactions if str(tx["op_date"]).startswith(month)]
        income = sum(in_base(tx) for tx in bucket if tx["category_type"] in INCOME_TYPES)
        expense = -sum(in_base(tx) for tx in bucket if tx["category_type"] in EXPENSE_TYPES)
        refunds = sum(in_base(tx) for tx in bucket if tx["category_type"] == "refund")
        transfers = sum(abs(in_base(tx)) for tx in bucket if tx.get("is_transfer"))
        cash = -sum(in_base(tx) for tx in bucket if tx["category_type"] == "cash")
        net = income + refunds - expense
        monthly.append(
            {
                "month": month,
                "income": round(income, 2),
                "expense": round(expense, 2),
                "refunds": round(refunds, 2),
                "net": round(net, 2),
                "savings_rate": round(net / (income + refunds), 4) if (income + refunds) > 0 else None,
                "transfers": round(transfers, 2),
                "cash": round(cash, 2),
                "operations": len(bucket),
            }
        )

    by_category: dict[str, dict] = {}
    for tx in transactions:
        category = tx["category"] or DEFAULT_CATEGORY
        ctype = tx["category_type"] or "uncertain"
        item = by_category.setdefault(
            category,
            {"category": category, "type": ctype, "n": 0, "expense": 0.0, "income": 0.0,
             "refunds": 0.0, "transfers": 0.0, "cash": 0.0, "last": ""},
        )
        item["n"] += 1
        item["last"] = max(item["last"], str(tx["op_date"]))
        value = in_base(tx)
        if ctype in EXPENSE_TYPES:
            item["expense"] += -value
        elif ctype == "income":
            item["income"] += value
        elif ctype == "refund":
            item["refunds"] += value
        elif ctype == "transfer":
            item["transfers"] += abs(value)
        elif ctype == "cash":
            item["cash"] += -value
    categories = sorted(by_category.values(), key=lambda item: -item["expense"])

    top_categories = [item for item in categories if item["expense"] > 0][:6]
    category_months = {
        "labels": months,
        "series": [
            {
                "name": item["category"],
                "color": settings.categories.get(item["category"], {}).get("color") or charts.PALETTE[index % len(charts.PALETTE)],
                "values": [
                    round(
                        -sum(in_base(tx) for tx in transactions
                             if str(tx["op_date"]).startswith(month)
                             and (tx["category"] or DEFAULT_CATEGORY) == item["category"]
                             and (tx["category_type"] or "") in EXPENSE_TYPES),
                        2,
                    )
                    for month in months
                ],
            }
            for index, item in enumerate(top_categories)
        ],
    }

    merchants: dict[str, dict] = {}
    for tx in transactions:
        if (tx["category_type"] or "") not in EXPENSE_TYPES:
            continue
        key = tx["counterparty_key"] or tx["counterparty"] or tx["purpose_norm"] or tx["id"]
        item = merchants.setdefault(
            key, {"name": tx["counterparty"] or tx["purpose"] or key, "n": 0, "total": 0.0,
                  "category": tx["category"], "last": str(tx["op_date"]), "native": {}}
        )
        item["n"] += 1
        item["total"] += -in_base(tx)
        native_currency = tx["currency"] or currency
        item["native"][native_currency] = item["native"].get(native_currency, 0.0) + -amount_of(tx)
        item["last"] = max(item["last"], str(tx["op_date"]))
        if item["category"] in (None, DEFAULT_CATEGORY):
            item["category"] = tx["category"]
    merchant_list = sorted(merchants.values(), key=lambda item: -item["total"])[:20]
    for item in merchant_list:
        if item["total"] <= 0 and item["native"]:
            foreign = " + ".join(
                money(value, code) for code, value in sorted(item["native"].items(), key=lambda kv: -kv[1])
                if value > 0
            )
            item["display"] = foreign or money(0.0, currency)
        else:
            item["display"] = money(item["total"], currency)

    # --- переводы между своими счетами ---
    transfers_rows = [tx for tx in transactions if tx.get("is_transfer")]
    flows: dict[tuple[str, str], float] = {}
    accounts_names = {key: (value["name"] or key) for key, value in accounts.items()}
    for tx in transfers_rows:
        if tx["transfer_role"] != "out":
            continue
        group_legs = [other for other in transfers_rows if other["transfer_group"] == tx["transfer_group"]]
        target = next((leg for leg in group_legs if leg["transfer_role"] == "in"), None)
        if target is None:
            continue
        key = (accounts_names.get(tx["account_id"], tx["account_id"]),
               accounts_names.get(target["account_id"], target["account_id"]))
        flows[key] = flows.get(key, 0.0) + abs(in_base(tx))
    transfer_left: dict[str, float] = {}
    transfer_right: dict[str, float] = {}
    for (source, target), value in flows.items():
        transfer_left[source] = transfer_left.get(source, 0.0) + value
        transfer_right[target] = transfer_right.get(target, 0.0) + value
    transfer_volume = round(sum(flows.values()), 2)
    transfer_fees = round(sum(float(tx.get("transfer_fee") or 0) for tx in transfers_rows if tx["transfer_role"] == "out"), 2)

    # --- остатки по месяцам ---
    balance_series = []
    for account_id, account in accounts.items():
        values = []
        for month in months:
            month_rows = [
                tx for tx in transactions
                if tx["account_id"] == account_id and str(tx["op_date"]).startswith(month)
            ]
            with_balance = [tx for tx in month_rows if tx["balance_after"] is not None]
            if with_balance:
                values.append(round(float(with_balance[-1]["balance_after"]), 2))
            elif month_rows:
                previous = values[-1] if values else float(account.get("opening_balance") or 0)
                values.append(round(previous + sum(amount_of(tx) for tx in month_rows), 2))
            else:
                values.append(values[-1] if values else round(float(account.get("opening_balance") or 0), 2))
        if any(value for value in values):
            balance_series.append(
                {
                    "name": account.get("name") or account_id,
                    "color": charts.PALETTE[len(balance_series) % len(charts.PALETTE)],
                    "values": values,
                    "currency": account.get("currency") or currency,
                }
            )

    recurring = detect_recurring(transactions)
    anomalies = detect_anomalies(transactions, settings,
                                 exclude_keys={item["key"] for item in recurring})
    clusters = unknown_clusters(conn, settings)

    reconcile_report = reconcile_mod.reconcile_accounts(conn, settings)
    quality = reconcile_mod.data_quality(conn, settings, reconcile_report)

    totals = {
        "income": round(sum(item["income"] for item in monthly), 2),
        "expense": round(sum(item["expense"] for item in monthly), 2),
        "refunds": round(sum(item["refunds"] for item in monthly), 2),
        "net": round(sum(item["net"] for item in monthly), 2),
        "transfers": transfer_volume,
        "cash": round(sum(item["cash"] for item in monthly), 2),
        "operations": len(transactions),
        "avg_month_expense": round(
            sum(item["expense"] for item in monthly) / len([m for m in monthly if m["expense"]]) , 2
        ) if any(item["expense"] for item in monthly) else 0.0,
        "avg_month_income": round(
            sum(item["income"] for item in monthly) / len([m for m in monthly if m["income"]]), 2
        ) if any(item["income"] for item in monthly) else 0.0,
    }
    totals["savings_rate"] = round(
        (totals["income"] + totals["refunds"] - totals["expense"]) / (totals["income"] + totals["refunds"]), 4
    ) if (totals["income"] + totals["refunds"]) > 0 else None

    period = {
        "start": min((str(tx["op_date"]) for tx in transactions), default=""),
        "end": max((str(tx["op_date"]) for tx in transactions), default=""),
    }

    return {
        "period": period,
        "currency": currency,
        "months": monthly,
        "categories": categories,
        "category_months": category_months,
        "merchants": merchant_list,
        "balances": {"labels": months, "series": balance_series},
        "transfers": {
            "volume": transfer_volume,
            "fees": transfer_fees,
            "flows": [
                {"source": source, "target": target, "value": round(value, 2)}
                for (source, target), value in sorted(flows.items(), key=lambda item: -item[1])
            ],
            "left": [{"name": name, "value": round(value, 2)} for name, value in transfer_left.items()],
            "right": [{"name": name, "value": round(value, 2)} for name, value in transfer_right.items()],
            "count": len({tx["transfer_group"] for tx in transfers_rows if tx["transfer_group"]}),
        },
        "recurring": recurring,
        "anomalies": anomalies,
        "clusters": clusters,
        "totals": totals,
        "reconcile": reconcile_report,
        "quality": quality,
        "accounts": [
            {
                "id": key,
                "bank": value.get("bank") or "",
                "name": value.get("name") or key,
                "kind": value.get("kind") or "",
                "currency": value.get("currency") or currency,
                "opening": value.get("opening_balance"),
                "owner": value.get("owner") or "",
                "operations": sum(1 for tx in transactions if tx["account_id"] == key),
            }
            for key, value in accounts.items()
        ],
    }


def detect_recurring(transactions: list[dict]) -> list[dict]:
    """Регулярные платежи: одинаковая сумма, ровный интервал, 3+ раза."""
    groups: dict[str, list[dict]] = {}
    for tx in transactions:
        if (tx["category_type"] or "") not in EXPENSE_TYPES:
            continue
        key = tx["counterparty_key"] or ""
        if len(key) < 3:
            continue
        groups.setdefault(key, []).append(tx)

    result = []
    for key, rows in groups.items():
        if len(rows) < 3:
            continue
        rows.sort(key=lambda item: str(item["op_date"]))
        amounts = [-float(item["amount"]) for item in rows]
        mean = statistics.fmean(amounts)
        if mean <= 0:
            continue
        deviation = statistics.pstdev(amounts)
        if deviation / mean > 0.2:
            continue
        try:
            dates = [datetime.fromisoformat(str(item["op_date"])) for item in rows]
        except ValueError:
            continue
        intervals = [(dates[index + 1] - dates[index]).days for index in range(len(dates) - 1)]
        median_interval = statistics.median(intervals) if intervals else 0
        if not (5 <= median_interval <= 40):
            continue
        period = "ежемесячно" if 25 <= median_interval <= 35 else ("еженедельно" if 5 <= median_interval <= 9 else f"каждые ~{median_interval} дн.")
        result.append(
            {
                "key": key,
                "name": rows[-1]["counterparty"] or rows[-1]["purpose"] or key,
                "category": rows[-1]["category"],
                "amount": round(mean, 2),
                "n": len(rows),
                "period": period,
                "interval_days": int(median_interval),
                "last": str(rows[-1]["op_date"]),
                "total": round(sum(amounts), 2),
                "yearly": round(mean * (365 / median_interval), 2) if median_interval else None,
            }
        )
    return sorted(result, key=lambda item: -(item["yearly"] or 0))


def detect_anomalies(transactions: list[dict], settings, exclude_keys: set[str] | None = None) -> list[dict]:
    """Нетипичные расходы.

    Два случая:
      * операция сильно выбивается из своей категории (медиана + MAD);
      * операция огромна на фоне всех расходов, даже если категория у неё одна
        (иначе разовая покупка на 120 000 ₽ в новой категории не попадёт в отчёт).
    Регулярные платежи исключаем: ровная аренда — это не аномалия.
    """
    exclude_keys = exclude_keys or set()
    base_currency = settings.base_currency
    expenses = [
        tx for tx in transactions
        if (tx["category_type"] or "") in EXPENSE_TYPES
        and (tx["currency"] or base_currency) == base_currency
        and (tx["counterparty_key"] or "") not in exclude_keys
    ]
    if not expenses:
        return []

    global_median = statistics.median([-float(tx["amount"]) for tx in expenses])
    global_threshold = max(5 * global_median, 10000.0)

    by_category: dict[str, list[dict]] = {}
    for tx in expenses:
        by_category.setdefault(tx["category"] or DEFAULT_CATEGORY, []).append(tx)

    flagged: dict[str, dict] = {}
    for category, rows in by_category.items():
        if len(rows) < 5:
            continue
        amounts = [-float(item["amount"]) for item in rows]
        median = statistics.median(amounts)
        if median <= 0:
            continue
        mad = statistics.median([abs(value - median) for value in amounts]) or median * 0.25
        for tx in rows:
            value = -float(tx["amount"])
            if value < median * 2.5 or (value - median) / mad < 6:
                continue
            flagged[tx["id"]] = _anomaly_row(tx, value, median, "нетипично для категории")

    for tx in expenses:
        if tx["id"] in flagged:
            continue
        value = -float(tx["amount"])
        if global_median > 0 and value >= global_threshold:
            flagged[tx["id"]] = _anomaly_row(tx, value, global_median, "крупная разовая трата")

    return sorted(flagged.values(), key=lambda item: -item["ratio"])[:12]


def _anomaly_row(tx: dict, value: float, median: float, reason: str) -> dict:
    return {
        "date": str(tx["op_date"]),
        "category": tx["category"] or DEFAULT_CATEGORY,
        "purpose": (tx["purpose"] or "")[:100],
        "account": tx.get("account_name") or tx["account_id"],
        "amount": round(value, 2),
        "median": round(median, 2),
        "ratio": round(value / median, 1) if median else 0.0,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
#  HTML
# ---------------------------------------------------------------------------

CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; background: #f5f7fa; color: #243b53;
       font-family: -apple-system, 'Segoe UI', Roboto, Arial, sans-serif; }
.wrap { max-width: 1180px; margin: 0 auto; padding: 28px 20px 80px; }
h1 { font-size: 26px; margin: 0 0 6px; }
h2 { font-size: 19px; margin: 34px 0 12px; padding-bottom: 6px; border-bottom: 2px solid #e6e9ee; }
h3 { font-size: 15px; margin: 18px 0 8px; }
.sub { color: #627d98; font-size: 13px; margin-bottom: 18px; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
.card { background: #fff; border-radius: 12px; padding: 14px 16px; box-shadow: 0 1px 3px rgba(16,42,67,.08); }
.card .label { font-size: 12px; color: #627d98; text-transform: uppercase; letter-spacing: .04em; }
.card .value { font-size: 22px; font-weight: 650; margin-top: 6px; }
.card .hint { font-size: 12px; color: #829ab1; margin-top: 4px; }
.pos { color: #00795c; } .neg { color: #c62828; } .muted { color: #829ab1; font-size: 13px; }
.panel { background: #fff; border-radius: 12px; padding: 18px; box-shadow: 0 1px 3px rgba(16,42,67,.08); }
.panel + .panel { margin-top: 14px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { padding: 7px 9px; text-align: left; border-bottom: 1px solid #eef1f5; }
th { color: #627d98; font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: .03em; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
tr.total td { font-weight: 650; border-top: 2px solid #e6e9ee; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
@media (max-width: 780px) { .grid2 { grid-template-columns: 1fr; } }
.tag { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.tag.ok { background: #e3f6ee; color: #00694f; }
.tag.warn { background: #fdf1dc; color: #97590b; }
.tag.bad { background: #fdecea; color: #b3261e; }
.note { background: #fff; border-left: 4px solid #2f6fed; border-radius: 8px; padding: 12px 14px;
        font-size: 13px; color: #334e68; margin: 14px 0; }
code { background: #eef1f5; padding: 1px 5px; border-radius: 4px; font-size: 12px; }
footer { margin-top: 40px; color: #829ab1; font-size: 12px; }
"""


def render_html(data: dict, settings, path: str | Path) -> Path:
    path = Path(path)
    currency = data["currency"]
    totals = data["totals"]
    quality = data["quality"]
    parts: list[str] = []

    period = data["period"]
    active_accounts = [account for account in data["accounts"] if account.get("operations")]
    parts.append(f"<h1>Денежные потоки: {esc(period['start'])} — {esc(period['end'])}</h1>")
    parts.append(
        f'<div class="sub">Операций: {totals["operations"]} · счетов с операциями: {len(active_accounts)} · '
        f'валюта итогов: {esc(currency)} · отчёт собран {esc(datetime.now().strftime("%d.%m.%Y %H:%M"))}</div>'
    )

    def card(label: str, value: str, hint: str = "", tone: str = "") -> str:
        return (
            f'<div class="card"><div class="label">{esc(label)}</div>'
            f'<div class="value {tone}">{value}</div>'
            f'<div class="hint">{esc(hint)}</div></div>'
        )

    savings = totals.get("savings_rate")
    parts.append('<div class="cards">')
    parts.append(card("Доходы", esc(money(totals["income"], currency)),
                      f'в среднем {money(totals["avg_month_income"], currency)} в месяц', "pos"))
    parts.append(card("Расходы", esc(money(totals["expense"], currency)),
                      f'в среднем {money(totals["avg_month_expense"], currency)} в месяц', "neg"))
    parts.append(card("Возвраты", esc(money(totals["refunds"], currency)), "уменьшают расходы"))
    parts.append(card("Сальдо", esc(money(totals["net"], currency)),
                      "доходы + возвраты − расходы", "pos" if totals["net"] >= 0 else "neg"))
    parts.append(card("Норма сбережений", f"{savings * 100:.1f}%" if savings is not None else "—",
                      "доля дохода, которая осталась"))
    parts.append(card("Переводы между своими", esc(money(totals["transfers"], currency)),
                      f'{data["transfers"]["count"]} пар · вне доходов и расходов'))
    parts.append(card("Наличные (слепая зона)", esc(money(totals["cash"], currency)),
                      "снято в банкоматах — траты по ним не видны"))
    parts.append('</div>')

    # --- панель доверия ---
    parts.append("<h2>Доверие к отчёту</h2>")
    unknown_tag = "ok" if quality["unknown_share"] < 0.05 else ("warn" if quality["unknown_share"] < 0.15 else "bad")
    reconcile_issues = quality["reconcile_issues"] or 0
    parts.append('<div class="panel"><table><tbody>')
    parts.append(
        f'<tr><td>Разобрано категориями</td><td class="num">'
        f'{(1 - quality["unknown_share"]) * 100:.1f}%</td>'
        f'<td><span class="tag {unknown_tag}">непонятных операций: {quality["unknown_count"]} '
        f'на {esc(money(quality["unknown_sum"], currency))}</span></td></tr>'
    )
    parts.append(
        f'<tr><td>Сверка остатков</td><td class="num">{len(data["reconcile"]["accounts"])} сч.</td>'
        f'<td>{f"<span class=\'tag ok\'>движение сходится с остатком</span>" if reconcile_issues == 0 else f"<span class=\'tag bad\'>расхождений: {reconcile_issues}</span>"}</td></tr>'
    )
    checks = quality.get("statement_checks") or []
    if checks:
        failed = quality.get("statement_checks_failed", 0)
        parts.append(
            f'<tr><td>Итоги из выписок банков</td><td class="num">{len(checks)} вып.</td>'
            f'<td>{("<span class=\'tag ok\'>суммы совпали с банковскими до копейки</span>") if not failed else f"<span class=\'tag bad\'>расхождений: {failed} — смотрите таблицу ниже</span>"}</td></tr>'
        )
    parts.append(
        f'<tr><td>Повторные выгрузки (дубли)</td><td class="num">{quality["dedup_events"]}</td>'
        f'<td><span class="tag ok">отброшены автоматически</span></td></tr>'
    )
    parts.append(
        f'<tr><td>Нераспознанные строки</td><td class="num">{quality["quarantine_count"]}</td>'
        f'<td>{("<span class=\'tag ok\'>нет</span>") if quality["quarantine_count"] == 0 else "<span class=\'tag warn\'>разберите таблицу ниже</span>"}</td></tr>'
    )
    parts.append(
        f'<tr><td>Переводы, ждущие решения</td><td class="num">{quality["transfer_candidates"]}</td>'
        f'<td>{"<span class=\'tag ok\'>все пары определены</span>" if quality["transfer_candidates"] == 0 else "<span class=\'tag warn\'>проверьте командой transfers --list</span>"}</td></tr>'
    )
    parts.append(
        f'<tr><td>Обращения к LLM</td><td class="num">{quality["llm_calls"]}</td>'
        f'<td>ошибок: {quality["llm_errors"]} · что уходило — в таблице llm_calls</td></tr>'
    )
    parts.append("</tbody></table></div>")

    # --- месяцы ---
    months = data["months"]
    parts.append("<h2>По месяцам</h2>")
    parts.append('<div class="panel">')
    parts.append(charts.bar_chart(
        [item["month"] for item in months],
        [
            {"name": "Доходы", "color": "#2e7d32", "values": [item["income"] for item in months]},
            {"name": "Расходы", "color": "#ef5350", "values": [-item["expense"] for item in months]},
            {"name": "Сальдо", "color": "#2f6fed", "values": [item["net"] for item in months]},
        ],
        currency=currency,
    ))
    parts.append('<table><thead><tr><th>Месяц</th><th class="num">Доходы</th><th class="num">Расходы</th>'
                 '<th class="num">Возвраты</th><th class="num">Сальдо</th><th class="num">Норма сбережений</th>'
                 '<th class="num">Переводы</th><th class="num">Наличные</th></tr></thead><tbody>')
    for item in months:
        rate = item["savings_rate"]
        # «−1266%» читается как ошибка; при таком перекосе честнее прочерк
        rate_text = f"{rate * 100:.1f}%" if rate is not None and abs(rate) <= 3 else "—"
        parts.append(
            f'<tr><td>{esc(item["month"])}</td><td class="num pos">{esc(money(item["income"], currency))}</td>'
            f'<td class="num neg">{esc(money(item["expense"], currency))}</td>'
            f'<td class="num">{esc(money(item["refunds"], currency))}</td>'
            f'<td class="num {"pos" if item["net"] >= 0 else "neg"}">{esc(money(item["net"], currency))}</td>'
            f'<td class="num">{rate_text}</td>'
            f'<td class="num muted">{esc(money(item["transfers"], currency))}</td>'
            f'<td class="num muted">{esc(money(item["cash"], currency))}</td></tr>'
        )
    parts.append(
        f'<tr class="total"><td>Итого</td><td class="num pos">{esc(money(totals["income"], currency))}</td>'
        f'<td class="num neg">{esc(money(totals["expense"], currency))}</td>'
        f'<td class="num">{esc(money(totals["refunds"], currency))}</td>'
        f'<td class="num">{esc(money(totals["net"], currency))}</td>'
        f'<td class="num">{f"{savings * 100:.1f}%" if savings is not None else "—"}</td>'
        f'<td class="num muted">{esc(money(totals["transfers"], currency))}</td>'
        f'<td class="num muted">{esc(money(totals["cash"], currency))}</td></tr></tbody></table>'
    )
    parts.append("</div>")

    # --- категории ---
    parts.append("<h2>Категории расходов</h2>")
    expense_categories = [item for item in data["categories"] if item["expense"] > 0]
    top = expense_categories[:12]
    donut_items = [
        {
            "label": item["category"],
            "value": item["expense"],
            "color": settings.categories.get(item["category"], {}).get("color") or charts.PALETTE[index % len(charts.PALETTE)],
        }
        for index, item in enumerate(expense_categories[:8])
    ]
    rest = sum(item["expense"] for item in expense_categories[8:])
    if rest > 0:
        donut_items.append({"label": "Остальное", "value": rest, "color": "#b0bec5"})
    parts.append('<div class="panel"><div class="grid2">')
    parts.append("<div>" + charts.donut_chart(donut_items, currency=currency) + "</div>")
    parts.append("<div>" + charts.hbar_chart(
        [
            {
                "label": item["category"],
                "value": item["expense"],
                "color": settings.categories.get(item["category"], {}).get("color"),
                "caption": f'{esc(money(item["expense"], currency))} · {item["n"]} оп.',
            }
            for item in top
        ],
        label_width=210,
        currency=currency,
    ) + "</div>")
    parts.append("</div>")
    if data["category_months"]["series"]:
        parts.append("<h3>Динамика по месяцам (топ-6 категорий)</h3>")
        parts.append(charts.line_chart(data["category_months"]["labels"], data["category_months"]["series"], currency=currency))
    parts.append('<table><thead><tr><th>Категория</th><th>Тип</th><th class="num">Сумма</th>'
                 '<th class="num">Доля</th><th class="num">Операций</th><th>Последняя</th></tr></thead><tbody>')
    total_expense = totals["expense"] or 1.0
    for item in expense_categories[:20]:
        parts.append(
            f'<tr><td>{esc(item["category"])}</td><td class="muted">{esc(item["type"])}</td>'
            f'<td class="num">{esc(money(item["expense"], currency))}</td>'
            f'<td class="num">{item["expense"] / total_expense * 100:.1f}%</td>'
            f'<td class="num">{item["n"]}</td><td class="muted">{esc(item["last"])}</td></tr>'
        )
    parts.append("</tbody></table></div>")

    # --- остатки ---
    if data["balances"]["series"]:
        parts.append("<h2>Остатки по счетам</h2>")
        parts.append('<div class="panel">' + charts.line_chart(
            data["balances"]["labels"], data["balances"]["series"], currency=currency) + "</div>")

    # --- переводы ---
    parts.append("<h2>Переводы между своими счетами</h2>")
    parts.append('<div class="panel">')
    parts.append(
        f'<p class="muted">Объём перемещений: <b>{esc(money(totals["transfers"], currency))}</b> '
        f'за {data["transfers"]["count"]} пар операций. Эти суммы исключены из доходов и расходов — '
        f'иначе одно и то же движение денег считалось бы дважды. Комиссии за переводы: '
        f'{esc(money(data["transfers"]["fees"], currency))} (учтены как расход).</p>'
    )
    parts.append(charts.sankey(
        data["transfers"]["left"], data["transfers"]["right"], data["transfers"]["flows"], currency=currency))
    parts.append("</div>")

    # --- регулярные платежи ---
    parts.append("<h2>Регулярные платежи</h2>")
    if data["recurring"]:
        parts.append('<div class="panel"><table><thead><tr><th>Платёж</th><th>Категория</th>'
                     '<th class="num">Сумма</th><th>Периодичность</th><th class="num">Раз</th>'
                     '<th class="num">За год</th><th>Последний</th></tr></thead><tbody>')
        for item in data["recurring"][:15]:
            parts.append(
                f'<tr><td>{esc(item["name"])}</td><td>{esc(item["category"])}</td>'
                f'<td class="num">{esc(money(item["amount"], currency))}</td>'
                f'<td>{esc(item["period"])} (~{item["interval_days"]} дн.)</td>'
                f'<td class="num">{item["n"]}</td>'
                f'<td class="num">{esc(money(item["yearly"], currency)) if item["yearly"] else "—"}</td>'
                f'<td class="muted">{esc(item["last"])}</td></tr>'
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<div class="panel muted">Регулярных платежей не нашлось.</div>')

    # --- аномалии ---
    parts.append("<h2>Нетипичные траты</h2>")
    if data["anomalies"]:
        parts.append('<div class="panel"><table><thead><tr><th>Дата</th><th>Категория</th><th>Описание</th>'
                     '<th>Счёт</th><th class="num">Сумма</th><th class="num">Медиана</th>'
                     '<th class="num">Превышение</th><th>Почему в списке</th></tr></thead><tbody>')
        for item in data["anomalies"]:
            parts.append(
                f'<tr><td>{esc(item["date"])}</td><td>{esc(item["category"])}</td>'
                f'<td>{esc(item["purpose"])}</td><td class="muted">{esc(item["account"])}</td>'
                f'<td class="num">{esc(money(item["amount"], currency))}</td>'
                f'<td class="num muted">{esc(money(item["median"], currency))}</td>'
                f'<td class="num">×{item["ratio"]}</td>'
                f'<td class="muted">{esc(item.get("reason") or "")}</td></tr>'
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<div class="panel muted">Аномалий не обнаружено.</div>')

    # --- топ мерчантов ---
    parts.append("<h2>Куда уходят деньги (топ-20)</h2>")
    parts.append('<div class="panel"><table><thead><tr><th>Получатель</th><th>Категория</th>'
                 '<th class="num">Сумма</th><th class="num">Операций</th><th>Последняя</th></tr></thead><tbody>')
    for item in data["merchants"]:
        parts.append(
            f'<tr><td>{esc((item["name"] or "")[:70])}</td><td>{esc(item["category"])}</td>'
            f'<td class="num">{esc(item.get("display") or money(item["total"], currency))}</td>'
            f'<td class="num">{item["n"]}</td><td class="muted">{esc(item["last"])}</td></tr>'
        )
    parts.append("</tbody></table></div>")

    # --- непонятное ---
    parts.append("<h2>Что нужно разобрать (непонятные операции)</h2>")
    clusters = [cluster for cluster in data["clusters"] if cluster["n"] > 0][:15]
    if clusters:
        parts.append('<div class="panel"><p class="muted">Сгруппировано по получателю и похожести назначения — '
                     'разобрать нужно группы, а не каждую операцию. Решение одной группы можно превратить в правило: '
                     '<code>python -m fincash.cli review --apply &lt;key&gt; --category "Продукты" --rule</code></p>')
        parts.append('<table><thead><tr><th>Ключ</th><th>Что это</th><th class="num">Операций</th>'
                     '<th class="num">Сумма</th><th>Примеры</th><th>Подсказка</th><th>LLM</th></tr></thead><tbody>')
        for cluster in clusters:
            samples = "<br>".join(
                f'{esc(sample["date"])} · {esc(money(sample["amount"], currency))} · {esc(sample["purpose"][:70])}'
                for sample in cluster["samples"][:2]
            )
            llm = cluster.get("llm") or {}
            if llm and llm.get("category") == DEFAULT_CATEGORY:
                llm_text = f'модель не уверена ({float(llm.get("confidence", 0)) * 100:.0f}%)'
            elif llm:
                llm_text = f'{esc(llm.get("category", ""))} ({float(llm.get("confidence", 0)) * 100:.0f}%)'
            else:
                llm_text = "—"
            parts.append(
                f'<tr><td><code>{esc(cluster["key"])}</code></td>'
                f'<td>{esc(cluster["representative"][:60])}<div class="muted">{esc(cluster["kind"])}</div></td>'
                f'<td class="num">{cluster["n"]}</td>'
                f'<td class="num">{esc(money(cluster["total"], currency))}</td>'
                f'<td class="muted">{samples}</td>'
                f'<td>{esc(cluster.get("suggestion") or "")}</td><td>{llm_text}</td></tr>'
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<div class="panel muted">Все операции разобраны — непонятных нет.</div>')

    # --- сверка ---
    parts.append("<h2>Сверка остатков</h2>")
    parts.append('<div class="panel"><table><thead><tr><th>Счёт</th><th>Банк</th><th class="num">Начало</th>'
                 '<th class="num">Приход</th><th class="num">Расход</th><th class="num">Конец</th>'
                 '<th class="num">Изменение</th><th>Сверка</th></tr></thead><tbody>')
    active_accounts = [item for item in data["reconcile"]["accounts"] if item["days"] > 0]
    idle_accounts = len(data["reconcile"]["accounts"]) - len(active_accounts)
    for item in active_accounts:
        if item["reconciled"]:
            status = '<span class="tag ok">цепочка остатков сходится</span>'
        elif not item["has_balances"]:
            status = '<span class="tag ok">нет построчных остатков — проверено итогами банка</span>'
        else:
            status = f'<span class="tag bad">разрывов цепочки: {item["chain_breaks"]}</span>'
        parts.append(
            f'<tr><td>{esc(item["name"])}</td><td class="muted">{esc(item["bank"])}</td>'
            f'<td class="num">{esc(money(item["opening"], item["currency"]))}</td>'
            f'<td class="num pos">{esc(money(item["movement_in"], item["currency"]))}</td>'
            f'<td class="num neg">{esc(money(item["movement_out"], item["currency"]))}</td>'
            f'<td class="num">{esc(money(item["closing"], item["currency"]))}</td>'
            f'<td class="num">{esc(money(item["delta"], item["currency"]))}</td><td>{status}</td></tr>'
        )
    parts.append("</tbody></table>")
    if idle_accounts:
        parts.append(f'<p class="muted">Ещё {idle_accounts} счёт(ов) в конфиге без операций — '
                     f'по ним выписки не загружены, в расчёт они не входят.</p>')

    if checks:
        parts.append('<h3>Сверка с итогами банка</h3>')
        parts.append('<p class="muted">Банк сам печатает, сколько всего пришло и ушло за период. '
                     'Совпадение с нашими суммами до копейки означает, что разобраны все операции '
                     'и ни одна не потерялась при чтении PDF.</p>')
        parts.append('<table><thead><tr><th>Счёт</th><th>Владелец</th><th>Период</th>'
                     '<th class="num">Операций</th><th class="num">Поступления: банк / у нас</th>'
                     '<th class="num">Списания: банк / у нас</th><th>Итог</th></tr></thead><tbody>')
        names = {account["id"]: account["name"] for account in data["accounts"]}
        for check in checks:
            check_currency = check.get("currency") or currency
            if check["ok"]:
                verdict = '<span class="tag ok">совпало</span>'
            else:
                diff_income = check.get("income_diff")
                diff_expense = check.get("expense_diff")
                verdict = (f'<span class="tag bad">расхождение: '
                           f'приход {money(diff_income, check_currency) if diff_income is not None else "—"}, '
                           f'расход {money(diff_expense, check_currency) if diff_expense is not None else "—"}</span>')
            parts.append(
                f'<tr><td>{esc(names.get(check["account_id"], check["account_id"]))}'
                f'<div class="muted">{esc(check["file"])}</div></td>'
                f'<td class="muted">{esc(check["holder"])}</td>'
                f'<td class="muted">{esc(check["period"])}</td>'
                f'<td class="num">{check["operations"]}</td>'
                f'<td class="num">{esc(money(check["declared_income"], check_currency))}<div class="muted">'
                f'{esc(money(check["computed_income"], check_currency))}</div></td>'
                f'<td class="num">{esc(money(check["declared_expense"], check_currency))}<div class="muted">'
                f'{esc(money(check["computed_expense"], check_currency))}</div></td>'
                f'<td>{verdict}</td></tr>'
            )
        parts.append("</tbody></table>")

    if quality.get("skipped_files"):
        parts.append('<h3>Файлы, которые не попали в отчёт</h3><table><thead><tr><th>Файл</th>'
                     '<th>Почему</th></tr></thead><tbody>')
        for item in quality["skipped_files"]:
            parts.append(f'<tr><td class="muted">{esc(Path(item["file_path"]).name)}</td>'
                         f'<td>{esc(item["reason"])}</td></tr>')
        parts.append("</tbody></table>")
    if data["reconcile"]["issues"]:
        parts.append('<h3>Разрывы цепочки остатков</h3>'
                     '<p class="muted">Здесь «предыдущий остаток + операция» не совпал с остатком '
                     'в выписке. Это признак потерянной или задвоенной операции — либо неверно '
                     'прочитанной строки PDF.</p>'
                     '<table><thead><tr><th>Счёт</th><th>Дата</th>'
                     '<th class="num">Ожидалось</th><th class="num">В выписке</th><th class="num">Разница</th>'
                     '<th>Операция</th></tr></thead><tbody>')
        for issue in data["reconcile"]["issues"][:20]:
            parts.append(
                f'<tr><td>{esc(issue["account_id"])}</td><td>{esc(issue["op_date"])}</td>'
                f'<td class="num">{esc(money(issue["expected"], currency))}</td>'
                f'<td class="num">{esc(money(issue["actual"], currency))}</td>'
                f'<td class="num neg">{esc(money(issue["diff"], currency))}</td></tr>'
            )
        parts.append("</tbody></table>")
    if quality["quarantine_samples"]:
        parts.append('<h3>Нераспознанные строки (карантин)</h3><table><thead><tr><th>Строка</th><th>Причина</th>'
                     '</tr></thead><tbody>')
        for sample in quality["quarantine_samples"]:
            parts.append(f'<tr><td class="muted">{esc((sample["raw_line"] or "")[:160])}</td>'
                         f'<td>{esc(sample["reason"])}</td></tr>')
        parts.append("</tbody></table>")

    parts.append(
        '<footer>Отчёт собран локально из выписок в <code>data/raw</code>. '
        'Повторный прогон: <code>python -m fincash.cli all</code>. '
        'Обновить после новых выписок: положить файлы и запустить ту же команду — '
        'дубли отбросятся сами.</footer>'
    )

    html = (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Денежные потоки</title>"
        f"<style>{CSS}</style></head><body><div class=\"wrap\">"
        + "".join(parts)
        + "</div></body></html>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
#  Excel и JSON
# ---------------------------------------------------------------------------

def export_xlsx(conn, data: dict, path: str | Path) -> Path:
    import pandas as pd

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    transactions = load_transactions(conn)
    frame = pd.DataFrame([
        {
            "Дата": tx["op_date"],
            "Счёт": tx.get("account_name") or tx["account_id"],
            "Банк": tx.get("bank") or "",
            "Сумма": tx["amount"],
            "Валюта": tx["currency"],
            "Категория": tx["category"],
            "Тип": tx["category_type"],
            "Источник категории": tx["category_source"],
            "Перевод между своими": "да" if tx.get("is_transfer") else "",
            "Группа перевода": tx["transfer_group"] or "",
            "Назначение": (tx["purpose"] or "")[:300],
            "Контрагент": tx["counterparty"] or "",
            "MCC": tx["mcc"] or "",
            "Категория банка": tx["bank_category"] or "",
            "Остаток": tx["balance_after"],
            "Уверенность": tx["category_conf"],
            "ID": tx["id"],
        }
        for tx in transactions
    ])
    months = pd.DataFrame(data["months"])
    categories = pd.DataFrame(data["categories"])
    transfers = pd.DataFrame(data["transfers"]["flows"])
    clusters = pd.DataFrame([
        {
            "Ключ": cluster["key"],
            "Что это": cluster["representative"],
            "Вид": cluster["kind"],
            "Операций": cluster["n"],
            "Сумма": cluster["total"],
            "Подсказка": cluster.get("suggestion") or "",
            "LLM": (cluster.get("llm") or {}).get("category", ""),
            "LLM уверенность": (cluster.get("llm") or {}).get("confidence", ""),
        }
        for cluster in data["clusters"]
    ])
    reconcile_frame = pd.DataFrame(data["reconcile"]["accounts"])

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Операции", index=False)
        months.to_excel(writer, sheet_name="Месяцы", index=False)
        categories.to_excel(writer, sheet_name="Категории", index=False)
        if not transfers.empty:
            transfers.to_excel(writer, sheet_name="Переводы", index=False)
        if not clusters.empty:
            clusters.to_excel(writer, sheet_name="Разобрать", index=False)
        reconcile_frame.to_excel(writer, sheet_name="Сверка", index=False)
    return path


def export_json(data: dict, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "period": data["period"],
        "currency": data["currency"],
        "totals": data["totals"],
        "months": data["months"],
        "categories": data["categories"],
        "transfers": data["transfers"],
        "recurring": data["recurring"],
        "anomalies": data["anomalies"],
        "quality": data["quality"],
        "reconcile": data["reconcile"],
        "clusters": [
            {key: value for key, value in cluster.items() if key != "ids"}
            for cluster in data["clusters"]
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return path
