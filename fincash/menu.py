"""Интерактивное меню — чтобы запускать программу двойным кликом, без командной строки."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import categorize as categorize_mod
from . import db, reconcile as reconcile_mod, report as report_mod, transfers as transfers_mod
from .settings import Settings
from .sources import SUPPORTED_SUFFIXES
from .textutil import money

BANNER = """
==============================================================================
  fincash — анализ денежных потоков по выпискам из нескольких банков
  Папка проекта: {root}
==============================================================================

  1. Демо-прогон: посмотреть, как всё работает (тестовые выписки 3 банков)
  2. Анализ МОИХ выписок из data\\raw  → отчёт с графиками
  3. Разобрать непонятные операции (правила + внешняя LLM)
  4. Состояние базы: что уже импортировано
  5. Сверка остатков с выписками
  6. Открыть папку для выписок (data\\raw)
  7. Открыть последний отчёт
  0. Выход
"""


def _open_db(root: str, db_path: str | None):
    settings = Settings.load(root)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    settings.raw_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(Path(db_path) if db_path else settings.db_path)
    db.init_db(conn)
    db.sync_accounts(conn, settings)
    return conn, settings


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _pause() -> None:
    try:
        input("\nНажмите Enter, чтобы вернуться в меню... ")
    except (EOFError, KeyboardInterrupt):
        print()


def open_path(path: Path) -> None:
    """Открыть файл/папку тем, что есть в системе."""
    path = Path(path)
    try:
        os.startfile(str(path))  # Windows
        return
    except (AttributeError, OSError):
        pass
    try:
        import webbrowser

        webbrowser.open(path.resolve().as_uri())
    except Exception as error:  # noqa: BLE001
        print(f"  Откройте вручную: {path}  ({error})")


def run_pipeline(conn, settings, source_dir: Path, *, use_llm: bool, name: str,
                 xlsx: bool = True) -> dict:
    from .cli import _run_pipeline

    return _run_pipeline(conn, settings, source_dir, use_llm=use_llm,
                         llm_response=None, name=name, xlsx=xlsx)


# ---------------------------------------------------------------------------
#  Пункты меню
# ---------------------------------------------------------------------------

def action_demo(root: Path) -> None:
    from tests import fixtures

    print("\nГотовлю тестовые выписки трёх банков...")
    paths = fixtures.build_demo(root)
    for name, path in paths.items():
        print(f"  {name}: {'готово' if path else 'не создано'}")
    demo_db = root / "data" / "demo.sqlite"
    if demo_db.exists():
        demo_db.unlink()
    conn, settings = _open_db(str(root), str(demo_db))
    try:
        result = run_pipeline(conn, settings, root / "data" / "demo" / "raw",
                              use_llm=False, name="demo_report", xlsx=True)
    finally:
        conn.close()
    report = settings.reports_dir / "demo_report.html"
    print("\nДемо-отчёт собран. Открываю в браузере:")
    print(f"  {report}")
    open_path(report)


def action_my_statements(root: Path) -> None:
    conn, settings = _open_db(str(root), None)
    try:
        files = [path for path in settings.raw_dir.rglob("*")
                 if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES]
        print(f"\nСчетов в конфиге: {len(settings.accounts)} · правил: {len(settings.rules)} · "
              f"профилей банков: {len(settings.profiles)}")
        if not files:
            print(f"\nВ папке {settings.raw_dir} пока нет выписок.")
            print("Положите туда файлы выписок (CSV / XLSX / PDF) и запустите этот пункт снова.")
            print("Файлы можно раскладывать по подпапкам банков — обход рекурсивный.")
            if _ask("Открыть папку для выписок? (д/н) ").lower().startswith(("д", "y")):
                open_path(settings.raw_dir)
            return
        print(f"Найдено файлов: {len(files)}")
        result = run_pipeline(conn, settings, settings.raw_dir, use_llm=False,
                              name="report", xlsx=True)
    finally:
        conn.close()
    report = settings.reports_dir / "report.html"
    data = result["analytics"]
    unknown = data["quality"]["unknown_count"]
    print("\n" + "=" * 70)
    if unknown:
        print(f"Осталось непонятных операций: {unknown}. "
              f"Разберите их пунктом 3 — он же создаст правила для будущих выписок.")
    else:
        print("Все операции разобраны категориями.")
    print(f"Открываю отчёт: {report}")
    open_path(report)


def action_review(root: Path) -> None:
    conn, settings = _open_db(str(root), None)
    try:
        transfers_mod.rebuild_matches(conn, settings)
        print("\nСпрашиваю внешнюю LLM о непонятных операциях (можно выключить в config/llm.toml)...")
        stats = categorize_mod.categorize_all(conn, settings, use_llm=True)
        print(f"  подсказок модели применено: {stats.get('llm', 0)}")
        while True:
            clusters = categorize_mod.unknown_clusters(conn, settings)
            if not clusters:
                print("\nНепонятных операций не осталось.")
                break
            print(f"\nГрупп к разбору: {len(clusters)}")
            print(f"{'ключ':<16}{'оп.':>4}{'сумма':>16}  что это / примеры")
            print("-" * 78)
            for cluster in clusters[:12]:
                samples = "; ".join(
                    f'{sample["date"]} {money(sample["amount"])} {sample["purpose"][:34]}'
                    for sample in cluster["samples"][:2]
                )
                llm = cluster.get("llm") or {}
                hint = f'  [LLM: {llm.get("category")} {llm.get("confidence")}]' if llm else ""
                print(f'{cluster["key"]:<16}{cluster["n"]:>4}{money(cluster["total"]):>16}  '
                      f'{cluster["representative"][:28]}{hint}')
                print(f'{"":<16}{"":>4}{"":>16}  {samples[:100]}')
            key = _ask("\nКлюч группы для разбора (Enter — закончить): ")
            if not key:
                break
            cluster = next((item for item in clusters if item["key"] == key), None)
            if cluster is None:
                print("Такого ключа нет в списке — скопируйте его из таблицы выше.")
                continue
            categories = sorted(settings.category_names())
            print("\nКатегории:")
            for index, name in enumerate(categories, start=1):
                print(f"  {index:>3}. {name}")
            choice = _ask(f"\nНомер категории для «{cluster['representative'][:40]}» (Enter — отмена): ")
            if not choice.isdigit() or not 1 <= int(choice) <= len(categories):
                print("Отменено.")
                continue
            category = categories[int(choice) - 1]
            changed = categorize_mod.apply_cluster(conn, settings, key, category, add_rule=True)
            settings = Settings.load(str(root))          # перечитываем добавленное правило
            categorize_mod.categorize_all(conn, settings)
            print(f"\nРазмечено операций: {changed}. Правило добавлено в config/rules.csv — "
                  f"похожие операции теперь разберутся сами.")
    finally:
        conn.close()


def action_status(root: Path) -> None:
    from .cli import cmd_status

    conn, settings = _open_db(str(root), None)
    conn.close()
    cmd_status(argparse.Namespace(root=str(root), db=None))


def action_reconcile(root: Path) -> None:
    from .cli import cmd_reconcile

    conn, settings = _open_db(str(root), None)
    try:
        result = reconcile_mod.reconcile_accounts(conn, settings)
        for account in result["accounts"]:
            status = ("сходится" if account["reconciled"]
                      else ("нет остатков в выписке" if not account["has_balances"] else "РАСХОЖДЕНИЕ"))
            print(f'  {account["name"]:<24}{account["bank"]:<12}'
                  f'движение {money(account["movement"], account["currency"]):>16}   '
                  f'изменение остатка {money(account["delta"], account["currency"]):>16}   {status}')
        print(f"\nРасхождений: {len(result['issues'])}")
        for issue in result["issues"][:10]:
            print(f'  {issue["account_id"]} {issue["op_date"]}: ожидалось '
                  f'{money(issue["expected"])}, в выписке {money(issue["actual"])}')
        if not result["issues"]:
            print("Сверка чистая: движение денег совпадает с изменением остатков.")
    finally:
        conn.close()


def action_open_raw(root: Path) -> None:
    settings = Settings.load(str(root))
    settings.raw_dir.mkdir(parents=True, exist_ok=True)
    print(f"\nПапка для выписок: {settings.raw_dir}")
    print("Можно раскладывать по подпапкам: data\\raw\\sber\\, data\\raw\\tinkoff\\ ...")
    open_path(settings.raw_dir)


def action_open_report(root: Path) -> None:
    settings = Settings.load(str(root))
    reports = sorted(settings.reports_dir.glob("*.html"),
                     key=lambda path: path.stat().st_mtime, reverse=True)
    if not reports:
        print("\nОтчётов пока нет. Сначала выполните пункт 1 (демо) или 2 (свои выписки).")
        return
    print(f"\nОткрываю: {reports[0]}")
    open_path(reports[0])


# ---------------------------------------------------------------------------
#  Меню
# ---------------------------------------------------------------------------

ACTIONS = {
    "1": action_demo,
    "2": action_my_statements,
    "3": action_review,
    "4": action_status,
    "5": action_reconcile,
    "6": action_open_raw,
    "7": action_open_report,
}


def run_menu(root: str, db_path: str | None = None) -> int:
    root_path = Path(root).resolve()
    while True:
        print(BANNER.format(root=root_path))
        if not sys.stdin.isatty():
            print("(Ввод не интерактивный: пункты можно вызывать командами "
                  "python -m fincash.cli demo | all | review | status | reconcile | report)")
        choice = _ask("Выберите пункт: ")
        if choice in ("0", "q", "Q", ""):
            print("Готово. Отчёты лежат в папке reports.")
            return 0
        action = ACTIONS.get(choice)
        if action is None:
            print("Нет такого пункта — введите цифру от 0 до 7.")
            continue
        try:
            action(root_path)
        except KeyboardInterrupt:
            print("\nПрервано.")
        except Exception as error:  # noqa: BLE001 — пользователю нужен понятный текст, а не стек
            print(f"\nОшибка: {type(error).__name__}: {error}")
            import traceback

            traceback.print_exc()
            print("Пришлите этот текст — разберёмся.")
        _pause()
