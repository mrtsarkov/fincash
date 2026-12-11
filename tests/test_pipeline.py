"""Тесты конвейера на синтетических выписках.

Запуск:  python -m unittest discover -s tests -v   (из папки cashflow)
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fincash import categorize as categorize_mod  # noqa: E402
from fincash import db, ingest, reconcile as reconcile_mod, report as report_mod, transfers as transfers_mod  # noqa: E402
from fincash.model import ParsedRow  # noqa: E402
from fincash.settings import Settings  # noqa: E402
from tests import fixtures  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class PipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory(prefix="fincash-test-")
        cls.workdir = Path(cls.temp.name)
        cls.paths = fixtures.build_demo(ROOT)
        cls.db_path = cls.workdir / "test.sqlite"

        cls.settings = Settings.load(ROOT)
        cls.conn = db.connect(cls.db_path)
        db.init_db(cls.conn)
        db.sync_accounts(cls.conn, cls.settings)

        cls.import_results = ingest.import_path(cls.conn, ROOT / "data" / "demo" / "raw", cls.settings)
        cls.transfer_stats = transfers_mod.rebuild_matches(cls.conn, cls.settings)
        cls.cat_stats = categorize_mod.categorize_all(cls.conn, cls.settings)
        cls.analytics = report_mod.build_analytics(cls.conn, cls.settings)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls.temp.cleanup()

    # --- импорт и дедупликация -------------------------------------------------
    def test_all_files_imported(self) -> None:
        statuses = {Path(item.file).name: item.status for item in self.import_results}
        self.assertGreaterEqual(len(statuses), 5)
        for name, status in statuses.items():
            self.assertIn(status, ("импортирован", "дубли"), f"{name}: {status}")

    def test_pdf_parsed(self) -> None:
        if self.paths["vtb_pdf"] is None:
            self.skipTest("PDF-фикстуру не удалось сгенерировать (нет браузера)")
        rows = self.conn.execute(
            "SELECT COUNT(*) AS c FROM transactions WHERE account_id = 'vtb-usd'"
        ).fetchone()["c"]
        self.assertEqual(rows, len(fixtures.VTB_USD))
        quarantined = self.conn.execute(
            "SELECT COUNT(*) AS c FROM quarantine q JOIN imports i ON i.id = q.import_id "
            "WHERE i.account_id = 'vtb-usd'"
        ).fetchone()["c"]
        self.assertEqual(quarantined, 0)

    def test_same_file_skipped_by_hash(self) -> None:
        target = self.paths["sber_csv"]
        result = ingest.import_file(self.conn, target, self.settings)
        self.assertEqual(result.status, "пропущен")
        self.assertEqual(result.inserted, 0)

    def test_reexport_inserts_only_new_rows(self) -> None:
        """Перевыгрузка того же периода должна добавить ровно одну новую операцию."""
        result = next(
            item for item in self.import_results
            if Path(item.file).name.endswith("reexport.csv")
        )
        self.assertEqual(result.status, "импортирован")
        self.assertEqual(result.inserted, 1)
        self.assertGreater(result.duplicates, 0)
        self.assertEqual(result.inserted + result.duplicates, result.parsed)

    def test_identical_rows_without_balance_are_multiset(self) -> None:
        """Три одинаковые операции, две уже в базе → должна добавиться ровно одна."""
        conn = db.connect(self.workdir / "multiset.sqlite")
        try:
            db.init_db(conn)
            cursor = conn.execute(
                "INSERT INTO imports (file_path, imported_at) VALUES ('<тест>', '2026-01-01T00:00:00')"
            )
            import_id = int(cursor.lastrowid)
            conn.commit()
            row = ParsedRow(
                account_id="sber-main", op_date="2026-01-10", amount=-250.0, currency="RUB",
                purpose="KOFEYNYA", counterparty="KOFEYNYA",
            )
            inserted, _ = ingest._insert_rows(conn, [row, row], self.settings, import_id)
            conn.commit()
            self.assertEqual(inserted, 2)
            inserted_again, duplicates = ingest._insert_rows(conn, [row, row, row], self.settings, import_id)
            conn.commit()
            self.assertEqual(inserted_again, 1)
            self.assertEqual(duplicates, 2)
        finally:
            conn.close()

    def test_two_equal_purchases_same_day_kept(self) -> None:
        count = self.conn.execute(
            """SELECT COUNT(*) AS c FROM transactions
               WHERE account_id = 'sber-main' AND op_date = '2026-07-14' AND purpose LIKE 'KOFEYNYA%'"""
        ).fetchone()["c"]
        self.assertEqual(count, 2, "две одинаковые покупки в один день должны сохраниться")

    def test_bad_date_goes_to_quarantine(self) -> None:
        samples = self.conn.execute("SELECT raw_line, reason FROM quarantine").fetchall()
        self.assertTrue(samples, "битая дата должна попасть в карантин")
        self.assertTrue(any("дата" in (row["reason"] or "") for row in samples))
        self.assertIn("32.13.2026", samples[0]["raw_line"])

    # --- переводы --------------------------------------------------------------
    def test_transfer_pairs_are_linked(self) -> None:
        self.assertEqual(self.transfer_stats["paired"], fixtures.EXPECTED["transfer_pairs"])
        groups = transfers_mod.transfer_groups(self.conn)
        self.assertEqual(len(groups), fixtures.EXPECTED["transfer_pairs"])
        for group in groups:
            roles = {leg["transfer_role"] for leg in group["legs"]}
            self.assertEqual(roles, {"out", "in"})
            accounts = {leg["account_id"] for leg in group["legs"]}
            self.assertEqual(len(accounts), 2, "ноги перевода должны быть на разных счетах")

    def test_credit_card_repayment_is_transfer_not_expense(self) -> None:
        row = self.conn.execute(
            "SELECT * FROM transactions WHERE account_id = 'sber-main' AND amount = -30000"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["is_transfer"], 1)
        self.assertEqual(row["category_type"], "transfer")

    def test_card_purchases_are_expenses(self) -> None:
        row = self.conn.execute(
            "SELECT * FROM transactions WHERE account_id = 'tinkoff-credit' AND amount = -12000"
        ).fetchone()
        self.assertEqual(row["category"], "Одежда и обувь")
        self.assertEqual(row["category_type"], "expense")

    def test_weak_candidates_are_not_auto_paired(self) -> None:
        """Оплата в магазине и перевод людям не должны склеиваться автоматически."""
        auto = self.conn.execute(
            "SELECT COUNT(*) AS c FROM transfer_candidates WHERE status = 'auto'"
        ).fetchone()["c"]
        self.assertEqual(auto, fixtures.EXPECTED["transfer_pairs"])

    # --- категории -------------------------------------------------------------
    def test_cash_is_excluded_from_pnl(self) -> None:
        row = self.conn.execute(
            "SELECT * FROM transactions WHERE account_id = 'sber-main' AND amount = -20000"
        ).fetchone()
        self.assertEqual(row["category_type"], "cash")
        self.assertEqual(row["category"], self.settings.cash_category)

    def test_refund_is_not_income(self) -> None:
        row = self.conn.execute(
            "SELECT * FROM transactions WHERE amount = 1500 AND account_id = 'tinkoff-credit'"
        ).fetchone()
        self.assertEqual(row["category_type"], "refund")
        self.assertIsNotNone(row["is_refund_of"])
        self.assertEqual(row["category"], "Кафе и рестораны", "возврат должен гасить исходную категорию")

    def test_salary_rules(self) -> None:
        count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM transactions WHERE category = 'Зарплата'"
        ).fetchone()["c"]
        self.assertEqual(count, fixtures.EXPECTED["salary_count"])

    def test_mcc_rules_apply(self) -> None:
        row = self.conn.execute(
            "SELECT * FROM transactions WHERE purpose LIKE 'METRO%'"
        ).fetchone()
        self.assertEqual(row["category"], "Транспорт")

    def test_unknown_clusters_group_by_counterparty(self) -> None:
        clusters = categorize_mod.unknown_clusters(self.conn, self.settings)
        sidorov = [cluster for cluster in clusters if "SIDOROV" in cluster["representative"].upper()]
        self.assertTrue(sidorov, "непонятный контрагент должен попасть в кластер")
        self.assertEqual(sidorov[0]["n"], 2)

    def test_apply_cluster_writes_rule_and_recategorizes(self) -> None:
        cluster = next(
            cluster for cluster in categorize_mod.unknown_clusters(self.conn, self.settings)
            if "РОЛЬФ" in cluster["representative"].upper()
            or "ROLF" in cluster["representative"].upper()
            or any("AVTOSALON" in (sample["purpose"] or "").upper() for sample in cluster["samples"])
        )
        temp_root = self.workdir / "rule-test"
        (temp_root / "config").mkdir(parents=True, exist_ok=True)
        original_root = self.settings.root
        try:
            self.settings.root = temp_root
            changed = categorize_mod.apply_cluster(
                self.conn, self.settings, cluster["key"], "Автомобиль", add_rule=True
            )
        finally:
            self.settings.root = original_root
        self.assertGreaterEqual(changed, 1)
        rules_file = temp_root / "config" / "rules.csv"
        self.assertTrue(rules_file.exists())
        self.assertIn("Автомобиль", rules_file.read_text(encoding="utf-8-sig"))
        row = self.conn.execute(
            "SELECT * FROM transactions WHERE purpose LIKE 'AVTOSALON%'"
        ).fetchone()
        self.assertEqual(row["category"], "Автомобиль")
        self.assertEqual(row["category_source"], "manual")
        # возвращаем демо-состояние, чтобы не влиять на другие тесты
        categorize_mod.categorize_all(self.conn, self.settings)

    # --- сверка и отчёт --------------------------------------------------------
    def test_reconcile_is_clean(self) -> None:
        result = reconcile_mod.reconcile_accounts(self.conn, self.settings)
        self.assertEqual(result["issues"], [], f"расхождения сверки: {result['issues'][:3]}")
        active = [account for account in result["accounts"] if account["days"] > 0]
        self.assertTrue(active, "в демо-базе должны быть счета с операциями")
        for account in active:
            if account["has_balances"]:
                self.assertTrue(account["reconciled"],
                                f"{account['account_id']}: разрывов цепочки {account['chain_breaks']}")

    def test_totals(self) -> None:
        totals = self.analytics["totals"]
        self.assertAlmostEqual(totals["income"], fixtures.EXPECTED["income"], places=2)
        self.assertAlmostEqual(totals["expense"], fixtures.EXPECTED["expense"], places=2)
        self.assertAlmostEqual(totals["refunds"], fixtures.EXPECTED["refunds"], places=2)
        self.assertAlmostEqual(totals["cash"], fixtures.EXPECTED["cash"], places=2)
        self.assertAlmostEqual(totals["transfers"], fixtures.EXPECTED["transfers"], places=2)

    def test_transfers_not_counted_as_income_or_expense(self) -> None:
        for operation in self.analytics["months"]:
            self.assertLess(operation["income"], 200000, "перевод не должен попадать в доходы")

    def test_report_renders(self) -> None:
        path = report_mod.render_html(self.analytics, self.settings, self.workdir / "report.html")
        content = path.read_text(encoding="utf-8")
        for marker in ("Доверие к отчёту", "Категории расходов", "Переводы между своими счетами",
                       "Сверка остатков", "Регулярные платежи", "<svg"):
            self.assertIn(marker, content)
        self.assertGreater(len(content), 20000)

    def test_excel_export(self) -> None:
        path = report_mod.export_xlsx(self.conn, self.analytics, self.workdir / "report.xlsx")
        self.assertTrue(path.exists())
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True)
        self.assertIn("Операции", workbook.sheetnames)
        self.assertIn("Сверка", workbook.sheetnames)
        workbook.close()

    def test_recurring_detected(self) -> None:
        names = " ".join(item["name"] for item in self.analytics["recurring"])
        self.assertIn("Смирнов", names, "аренда должна попасть в регулярные платежи")
        self.assertIn("YANDEX", names.upper())

    def test_anomaly_detected(self) -> None:
        purposes = " ".join(item["purpose"] for item in self.analytics["anomalies"])
        self.assertIn("AVTOSALON", purposes, "крупная разовая трата должна попасть в аномалии")
        reasons = " ".join(item.get("reason", "") for item in self.analytics["anomalies"])
        self.assertIn("крупная разовая трата", reasons)


class LlmMaskingTest(unittest.TestCase):
    def test_mask_hides_requisites(self) -> None:
        from fincash import categorize_llm

        settings = Settings.load(ROOT)
        text = "Перевод на счёт 4081781000000004417, карта *4417, тел +7 900 123-45-67"
        masked = categorize_llm.mask_text(text, settings)
        self.assertNotIn("4081781000000004417", masked)
        self.assertNotIn("+7 900 123-45-67", masked)
        self.assertIn("<ТЕЛЕФОН>", masked)

    def test_parse_suggestions_filters_unknown_categories(self) -> None:
        from fincash import categorize_llm

        items = [{"key": "m:1"}, {"key": "m:2"}]
        content = '{"items": [{"n": 1, "category": "Продукты", "confidence": 0.9}, {"n": 2, "category": "Выдумка", "confidence": 0.9}]}'
        result = categorize_llm.parse_suggestions(content, items, ["Продукты", "Такси"])
        self.assertEqual(list(result), ["m:1"])
        self.assertEqual(result["m:1"]["category"], "Продукты")


class RuleTest(unittest.TestCase):
    def test_first_matching_rule_wins(self) -> None:
        settings = Settings.load(ROOT)
        tx = {"purpose_norm": "зачисление заработной платы", "counterparty": "ООО РОМАШКА",
              "mcc": "", "account_id": "sber-main", "direction": "in", "amount": 180000}
        rule = categorize_mod.match_rule(settings.rules, tx)
        self.assertIsNotNone(rule)
        self.assertEqual(rule["category"], "Зарплата")

    def test_mcc_rule(self) -> None:
        settings = Settings.load(ROOT)
        tx = {"purpose_norm": "неизвестный магазин", "counterparty": "", "mcc": "5411",
              "account_id": "sber-main", "direction": "out", "amount": -500}
        rule = categorize_mod.match_rule(settings.rules, tx)
        self.assertEqual(rule["category"], "Продукты")


if __name__ == "__main__":
    unittest.main(verbosity=2)
