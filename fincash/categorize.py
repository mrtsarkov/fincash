"""Категоризация: правила, наличные, возвраты, кластеры непонятного, LLM-подсказки.

Порядок разбора одной операции:
  1. перевод между своими счетами — уже проставлен матчером (не трогаем);
  2. наличные (банкомат) — отдельный тип, выключен из P&L, но виден в отчёте;
  3. ручное решение человека (category_source='manual') — не переопределяется;
  4. правила из config/rules.csv по возрастанию priority (первое совпадение);
  5. категория банка, если она точно совпадает с нашей;
  6. возврат к найденной ранее покупке (уменьшает расход, а не создаёт доход);
  7. подсказка LLM для непонятного (только если включена);
  8. «Без категории» — честный флаг, а не молчаливое отнесение к расходу.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path

from . import categorize_llm, db
from .settings import DEFAULT_CATEGORY, append_rule
from .textutil import merchant_key, normalize_text, short_hash

LLM_MIN_CONFIDENCE = 0.6


def rule_matches(rule: dict, tx: dict) -> bool:
    if not rule.get("enabled", True):
        return False
    purpose = tx.get("purpose_norm") or normalize_text(tx.get("purpose"))
    counterparty = normalize_text(tx.get("counterparty") or "")
    mcc = str(tx.get("mcc") or "")

    if rule.get("purpose_contains"):
        if rule["purpose_contains"].lower() not in purpose:
            return False
    if rule.get("purpose_regex"):
        try:
            if not re.search(rule["purpose_regex"], purpose, re.IGNORECASE):
                return False
        except re.error:
            return False
    if rule.get("counterparty_contains"):
        if rule["counterparty_contains"].lower() not in counterparty and rule["counterparty_contains"].lower() not in purpose:
            return False
    if rule.get("bank_category_contains"):
        bank_category = normalize_text(tx.get("bank_category") or "")
        if rule["bank_category_contains"].lower() not in bank_category:
            return False
    if rule.get("mcc_in"):
        allowed = {item.strip() for item in re.split(r"[,;\s]+", rule["mcc_in"]) if item.strip()}
        if mcc not in allowed:
            return False
    if rule.get("account_id"):
        if str(tx.get("account_id")) != rule["account_id"]:
            return False
    if rule.get("direction"):
        if str(tx.get("direction")) != rule["direction"]:
            return False
    amount_abs = abs(float(tx.get("amount") or 0))
    if rule.get("amount_abs_min"):
        try:
            if amount_abs < float(rule["amount_abs_min"]):
                return False
        except ValueError:
            return False
    if rule.get("amount_abs_max"):
        try:
            if amount_abs > float(rule["amount_abs_max"]):
                return False
        except ValueError:
            return False
    return True


def match_rule(rules: list[dict], tx: dict) -> dict | None:
    for rule in rules:
        if rule_matches(rule, tx):
            return rule
    return None


def effective_type(category: str, amount: float, settings) -> str:
    """Тип операции для отчёта. «Без категории» считаем по направлению, но помечаем."""
    ctype = settings.category_type(category)
    if ctype == "uncertain":
        return "expense" if amount < 0 else "income"
    return ctype


def categorize_all(conn, settings, use_llm: bool = False, llm_response_path: str | Path | None = None) -> dict:
    from .transfers import cash_evidence, own_evidence, weak_marker_evidence, TRANSFER_SOURCE

    rows = [dict(row) for row in conn.execute(
        """SELECT id, account_id, op_date, amount, currency, direction, purpose, purpose_norm,
                  counterparty, counterparty_key, mcc, bank_category, category, category_source, is_transfer
           FROM transactions ORDER BY op_date, id"""
    )]

    stats = {"rules": 0, "cash": 0, "bank": 0, "unknown": 0, "llm": 0, "kept_manual": 0,
             "own_unmatched": 0, "total": len(rows)}
    for tx in rows:
        if tx.get("is_transfer"):
            continue
        if tx.get("category_source") == "manual":
            stats["kept_manual"] += 1
            continue

        category = None
        source = None
        confidence = None

        if cash_evidence(tx, settings):
            category, source, confidence = settings.cash_category, "cash_marker", 0.95
            stats["cash"] += 1
        else:
            rule = match_rule(settings.rules, tx)
            if rule is not None:
                category, source = rule["category"], f"rule:{rule.get('priority')}"
                confidence = 1.0
                stats["rules"] += 1
            else:
                bank_category = str(tx.get("bank_category") or "").strip()
                if bank_category and bank_category in settings.categories:
                    category, source, confidence = bank_category, "bank_category", 0.8
                    stats["bank"] += 1

        # Деньги ушли/пришли между СВОИМИ счетами, но пары в выписках нет
        # (счёт другого банка не загружен) — это перемещение, а не расход.
        # Делаем это ПОСЛЕ правил: явные доходы (зарплата, проценты, возвраты)
        # не переопределяются, а вот «Прочие доходы» и расходные категории —
        # могут: если в операции есть своё имя/карта/счёт, это перемещение.
        # Делаем это ПОСЛЕ правил: явные доходы (зарплата, проценты, возвраты)
        # не переопределяются, а «Прочие доходы» и расходные категории — могут.
        protected_income = {"Зарплата", "Проценты и кэшбэк", "Возвраты"}
        override_allowed = category is None or category not in protected_income
        if override_allowed and own_evidence(tx, settings) and weak_marker_evidence(tx, settings):
            category = settings.unmatched_transfer_category
            source, confidence = "own_transfer_unmatched", 0.6
            stats["own_unmatched"] += 1

        if category is None:
            category, source, confidence = DEFAULT_CATEGORY, "unknown", None
            stats["unknown"] += 1

        ctype = effective_type(category, float(tx["amount"]), settings)
        # Положительная сумма в «расходной» категории — это возврат:
        # он уменьшает расход по этой категории, а не создаёт отрицательный расход.
        if float(tx["amount"]) > 0 and ctype in ("expense", "fee"):
            ctype = "refund"
        conn.execute(
            """UPDATE transactions SET category = ?, category_type = ?, category_source = ?,
                      category_conf = ? WHERE id = ?""",
            (category, ctype, source, confidence, tx["id"]),
        )

    refunds = detect_refunds(conn, settings)
    stats["refunds"] = refunds

    if use_llm or llm_response_path:
        stats["llm"] = apply_llm_suggestions(conn, settings, response_path=llm_response_path)
    conn.commit()
    return stats


def detect_refunds(conn, settings) -> int:
    """Поступление, которое является возвратом за покупку, гасит расход и не создаёт доход."""
    expenses = [dict(row) for row in conn.execute(
        """SELECT id, op_date, amount, counterparty_key, purpose_norm, category
           FROM transactions
           WHERE amount < 0 AND is_transfer = 0 AND category IS NOT NULL
             AND category_type IN ('expense', 'fee')
           ORDER BY op_date"""
    )]
    incomes = [dict(row) for row in conn.execute(
        """SELECT id, op_date, amount, counterparty_key, purpose_norm, category, category_source
           FROM transactions
           WHERE amount > 0 AND is_transfer = 0 AND (category = ? OR category = 'Возвраты' OR category IS NULL)
           ORDER BY op_date""",
        (DEFAULT_CATEGORY,),
    )]

    matched = 0
    used: set[str] = set()
    for income in incomes:
        best = None
        best_score = 0.0
        for expense in reversed(expenses):
            if expense["id"] in used:
                continue
            if expense["op_date"] > income["op_date"]:
                continue
            days = _days_between(expense["op_date"], income["op_date"])
            if days < 0 or days > int(settings.refund_max_days):
                continue
            if float(expense["amount"]) + float(income["amount"]) > 0.01:
                continue  # возврат не может быть больше покупки
            score = 0.0
            if expense["counterparty_key"] and expense["counterparty_key"] == income["counterparty_key"]:
                score += 0.6
            similarity = difflib.SequenceMatcher(
                None, expense["purpose_norm"] or "", income["purpose_norm"] or ""
            ).ratio()
            score += 0.4 * similarity
            if score > best_score:
                best, best_score = expense, score
        if best is None or best_score < 0.7:
            continue
        used.add(best["id"])
        matched += 1
        # Наследуем категорию покупки, чтобы возврат гасил именно её.
        # Если покупка была не разобрана — оставляем служебную «Возвраты»,
        # чтобы возврат всё равно не превратился в доход.
        inherited = best["category"] if best["category"] and best["category"] != DEFAULT_CATEGORY else "Возвраты"
        conn.execute(
            """UPDATE transactions SET category = ?, category_type = 'refund', category_source = 'refund_match',
                      category_conf = ?, is_refund_of = ? WHERE id = ?""",
            (inherited, round(min(best_score, 1.0), 2), best["id"], income["id"]),
        )
    conn.commit()
    return matched


def _days_between(first: str, second: str) -> int:
    from datetime import date

    try:
        return (date.fromisoformat(second) - date.fromisoformat(first)).days
    except (ValueError, TypeError):
        return -1


# ---------------------------------------------------------------------------
#  Кластеры непонятных операций
# ---------------------------------------------------------------------------

def unknown_clusters(conn, settings, threshold: float | None = None) -> list[dict]:
    """Группируем непонятное: сначала по контрагенту, потом по похожести назначения.

    Смысл: разобрать 30 групп вместо 300 операций.
    """
    threshold = threshold or float(settings.cluster_similarity)
    rows = [dict(row) for row in conn.execute(
        f"""SELECT id, op_date, amount, direction, purpose, purpose_norm, counterparty, counterparty_key,
                   mcc, bank_category, category_source, category, account_id
            FROM transactions
            WHERE is_transfer = 0 AND (category = '{DEFAULT_CATEGORY}' OR category IS NULL)
            ORDER BY op_date"""
    )]

    clusters: dict[str, dict] = {}
    unmatched: list[dict] = []
    for row in rows:
        key_source = row["counterparty_key"] or ""
        if key_source:
            key = "m:" + short_hash(key_source)[:12]
            cluster = clusters.setdefault(key, _new_cluster(key, "контрагент", key_source))
            _add_to_cluster(cluster, row)
        else:
            unmatched.append(row)

    for row in unmatched:
        text = row["purpose_norm"] or normalize_text(row["purpose"])
        # Цифры (даты, суммы, номера документов) в сигнатуру не берём: иначе
        # одинаковые покупки в разные дни никогда не склеятся в одну группу.
        text = re.sub(r"\d+", "#", text)
        if not text.strip("# "):
            key = "x:" + short_hash(row["id"])[:12]
            cluster = clusters.setdefault(key, _new_cluster(key, "без описания", "(пусто)"))
            _add_to_cluster(cluster, row)
            continue
        placed = False
        for cluster in clusters.values():
            if cluster["kind"] != "назначение" or cluster["direction"] != row["direction"]:
                continue
            ratio = difflib.SequenceMatcher(None, cluster["representative"], text).ratio()
            if ratio >= threshold:
                _add_to_cluster(cluster, row)
                placed = True
                break
        if not placed:
            key = "p:" + short_hash(text)[:12]
            cluster = clusters.setdefault(key, _new_cluster(key, "назначение", text))
            _add_to_cluster(cluster, row)

    result = sorted(clusters.values(), key=lambda item: (-item["n"], -item["total"]))
    saved = {
        row["cluster_key"]: {"category": row["category"], "confidence": row["confidence"],
                             "model": row["model"]}
        for row in conn.execute("SELECT cluster_key, category, confidence, model FROM llm_suggestions")
    }
    for cluster in result:
        cluster["suggestion"] = _suggest_by_hints(cluster)
        cluster["llm"] = saved.get(cluster["key"])
    return result


def _new_cluster(key: str, kind: str, representative: str) -> dict:
    return {
        "key": key,
        "kind": kind,
        "representative": representative,
        "n": 0,
        "total": 0.0,
        "direction": None,
        "samples": [],
        "ids": [],
        "accounts": set(),
        "mcc": {},
        "bank_category": {},
    }


def _add_to_cluster(cluster: dict, row: dict) -> None:
    cluster["n"] += 1
    cluster["total"] += abs(float(row["amount"]))
    cluster["direction"] = row["direction"]
    cluster["ids"].append(row["id"])
    cluster["accounts"].add(row["account_id"])
    if len(cluster["samples"]) < 3:
        cluster["samples"].append(
            {
                "date": row["op_date"],
                "amount": row["amount"],
                "purpose": (row["purpose"] or "")[:120],
                "counterparty": (row["counterparty"] or "")[:80],
            }
        )
    if row.get("mcc"):
        cluster["mcc"][row["mcc"]] = cluster["mcc"].get(row["mcc"], 0) + 1
    if row.get("bank_category"):
        name = row["bank_category"]
        cluster["bank_category"][name] = cluster["bank_category"].get(name, 0) + 1


def _suggest_by_hints(cluster: dict) -> str:
    """Подсказка без LLM: MCC, потом категория банка, потом пусто."""
    from .mcc import MCC_RU

    if cluster["mcc"]:
        mcc = max(cluster["mcc"], key=cluster["mcc"].get)
        if mcc in MCC_RU:
            return MCC_RU[mcc]
    if cluster["bank_category"]:
        return max(cluster["bank_category"], key=cluster["bank_category"].get)
    return ""


def clusters_for_llm(clusters: list[dict], limit: int = 40, valid_categories: set[str] | None = None) -> list[dict]:
    """Готовим группы к отправке в модель. Группы с уже известной подсказкой
    (MCC/категория банка) не отправляем — но только если подсказка совпадает
    с нашей категорией, иначе она бесполезна и модель должна решить сама."""
    items = []
    for cluster in clusters[:limit]:
        hint = cluster.get("suggestion")
        if hint and valid_categories and hint in valid_categories:
            continue
        items.append(
            {
                "key": cluster["key"],
                "purpose": cluster["representative"][:160],
                "mcc": max(cluster["mcc"], key=cluster["mcc"].get) if cluster["mcc"] else "",
                "direction": cluster["direction"] or "",
            }
        )
    return items


def apply_llm_suggestions(conn, settings, response_path=None) -> int:
    """Применяем подсказки LLM: уверенные — сразу, сомнительные оставляем человеку."""
    clusters = unknown_clusters(conn, settings)
    items = clusters_for_llm(clusters, limit=settings.llm.max_purposes,
                             valid_categories=set(settings.category_names()))
    if not items:
        return 0

    if response_path:
        suggestions = categorize_llm.import_response(settings, items, response_path)
        note = f"agent: {Path(response_path).name}"
    else:
        suggestions, note = categorize_llm.suggest_categories(conn, settings, items)

    applied = 0
    by_key = {cluster["key"]: cluster for cluster in clusters}
    for key, suggestion in suggestions.items():
        cluster = by_key.get(key)
        if cluster is None:
            continue
        cluster["llm"] = suggestion
        conn.execute(
            """INSERT OR REPLACE INTO llm_suggestions (cluster_key, category, confidence, model, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (key, suggestion["category"], suggestion["confidence"], note[:60], db.now_iso()),
        )
        if suggestion["category"] == DEFAULT_CATEGORY or suggestion["confidence"] < LLM_MIN_CONFIDENCE:
            continue
        for tx_id in cluster["ids"]:
            conn.execute(
                """UPDATE transactions SET category = ?, category_type = ?, category_source = ?,
                          category_conf = ? WHERE id = ?""",
                (suggestion["category"], effective_type(suggestion["category"], -1.0, settings),
                 f"llm:{note}"[:60], suggestion["confidence"], tx_id),
            )
            applied += 1
    conn.commit()
    return applied


def apply_cluster(conn, settings, cluster_key: str, category: str, add_rule: bool = True,
                  rule_pattern: str | None = None) -> int:
    """Решение человека по кластеру: категория + (опционально) новое правило."""
    clusters = {cluster["key"]: cluster for cluster in unknown_clusters(conn, settings)}
    cluster = clusters.get(cluster_key)
    if cluster is None:
        return 0

    for tx_id in cluster["ids"]:
        row = conn.execute("SELECT amount FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        amount = float(row["amount"]) if row else -1.0
        conn.execute(
            """UPDATE transactions SET category = ?, category_type = ?, category_source = 'manual',
                      category_conf = 1.0 WHERE id = ?""",
            (category, effective_type(category, amount, settings), tx_id),
        )

    rule_added = 0
    if add_rule:
        pattern = rule_pattern
        field = "counterparty_contains"
        if not pattern:
            if cluster["kind"] == "контрагент" and cluster["representative"]:
                pattern = " ".join(cluster["representative"].split()[:2])
            else:
                words = [word for word in re.split(r"[^0-9a-zа-я]+", cluster["representative"]) if len(word) >= 4]
                pattern = max(words, key=len) if words else ""
                field = "purpose_contains"
        if pattern:
            append_rule(
                settings.config_dir / "rules.csv",
                priority=500,
                enabled=1,
                category=category,
                note=f"добавлено из разбора кластера {cluster_key}",
                **{field: pattern},
            )
            rule_added = 1

    conn.execute(
        """INSERT INTO review_decisions (cluster_key, category, rule_added, payload, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (cluster_key, category, rule_added,
         f'{{"n": {cluster["n"]}, "total": {round(cluster["total"], 2)}, "rule": "{pattern or ""}"}}',
         db.now_iso()),
    )
    conn.commit()
    return len(cluster["ids"])
