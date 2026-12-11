"""Командный интерфейс: import → transfers → categorize → report."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import categorize as categorize_mod
from . import db, ingest, reconcile as reconcile_mod, report as report_mod, transfers as transfers_mod
from .settings import DEFAULT_CATEGORY, Settings
from .textutil import money


def _configure_stdio() -> None:
    """Windows-консоль ругается на «₽» в cp1251. При перенаправленном выводе
    переключаемся на UTF-8, в терминале — просто не роняем вывод."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _root_default() -> Path:
    return Path(__file__).resolve().parent.parent


def _open(args) -> tuple:
    settings = Settings.load(args.root)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    settings.raw_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(Path(args.db) if args.db else settings.db_path)
    db.init_db(conn)
    db.sync_accounts(conn, settings)
    return conn, settings


def print_table(headers: list[str], rows: list[list[str]], limit: int | None = None) -> None:
    rows = [[("" if cell is None else str(cell)) for cell in row] for row in rows]
    if limit:
        rows = rows[:limit]
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    line = "  ".join(header.ljust(widths[index]) for index, header in enumerate(headers))
    print(line)
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))


# ---------------------------------------------------------------------------
#  Команды
# ---------------------------------------------------------------------------

def cmd_init(args) -> int:
    conn, settings = _open(args)
    print(f"База: {settings.db_path if not args.db else args.db}")
    print(f"Счета из accounts.toml: {len(settings.accounts)}")
    print(f"Категорий: {len(settings.categories)} · правил: {len(settings.rules)}")
    print(f"Профилей банков: {len(settings.profiles)}")
    for profile in settings.profiles:
        print(f"  - {profile.name}: {profile.kind}, счёт {profile.account_id or '—'}")
    print(f"\nКладите выписки в {settings.raw_dir} и запускайте: python -m fincash.cli all")
    conn.close()
    return 0


def cmd_import(args) -> int:
    conn, settings = _open(args)
    results = []
    for target in args.paths:
        results.extend(ingest.import_path(conn, Path(target), settings, profile_name=args.profile, force=args.force))
    rows = [
        [item.file, item.account_id, item.period, item.parsed, item.inserted, item.duplicates,
         item.quarantined, item.status, item.note]
        for item in results
    ]
    if rows:
        print_table(["файл", "счёт", "период", "строк", "новых", "дублей", "карантин", "статус", "примечание"], rows)
    total_new = sum(item.inserted for item in results)
    total_dup = sum(item.duplicates for item in results)
    total_quar = sum(item.quarantined for item in results)
    print(f"\nИтого: новых операций {total_new}, отброшено дублей {total_dup}, в карантине {total_quar}")
    if total_dup:
        for record in conn.execute(
            """SELECT d.op_date, d.amount, d.purpose, d.reason FROM dedup_log d
               ORDER BY d.id DESC LIMIT 5"""
        ):
            print(f"  дубль: {record['op_date']} {record['amount']} — {record['reason']}")
    conn.close()
    return 0


def cmd_transfers(args) -> int:
    conn, settings = _open(args)
    if args.confirm is not None:
        ok = transfers_mod.confirm_candidate(conn, settings, args.confirm)
        print("пара подтверждена" if ok else "кандидат не найден")
    elif args.reject is not None:
        ok = transfers_mod.reject_candidate(conn, args.reject)
        print("кандидат отклонён" if ok else "кандидат не найден")
    else:
        stats = transfers_mod.rebuild_matches(conn, settings)
        print(f"Связано пар переводов: {stats['paired']} (объём {money(stats['volume'])})")
        print(f"Ждут решения человека: {stats['candidates']} · подтверждено вручную ранее: {stats['manual']}")
    candidates = transfers_mod.list_candidates(conn)
    if candidates:
        print("\nКандидаты (похожи на перевод между своими, но не хватает признака):")
        print_table(
            ["id", "оценка", "списание", "счёт", "зачисление", "почему"],
            [
                [
                    item["id"],
                    f"{item['score']:.2f}",
                    f"{item['out_date']} {money(item['out_amount'], item['out_currency'])} "
                    f"{(item['out_purpose'] or '')[:40]}",
                    item["out_account"],
                    f"{item['in_date']} {money(item['in_amount'], item['out_currency'])} "
                    f"{(item['in_purpose'] or '')[:40]}",
                    (item["reasons"] or "")[:60],
                ]
                for item in candidates
            ],
            limit=20,
        )
        print("\nПодтвердить: transfers --confirm ID · отклонить: transfers --reject ID")
    groups = transfers_mod.transfer_groups(conn)
    if groups:
        print(f"\nСвязанные переводы: {len(groups)} пар")
        print_table(
            ["дата", "сумма", "комиссия", "ног"],
            [[item["op_date"], money(item["out_amount"]), money(item["fee"] or 0), item["legs"]] for item in groups],
            limit=10,
        )
    conn.close()
    return 0


def cmd_categorize(args) -> int:
    conn, settings = _open(args)
    stats = categorize_mod.categorize_all(
        conn, settings, use_llm=args.llm, llm_response_path=args.llm_response
    )
    print("Категоризация:")
    print(f"  по правилам: {stats['rules']}")
    print(f"  наличные:    {stats['cash']}")
    print(f"  категория банка: {stats['bank']}")
    print(f"  возвраты найдены: {stats.get('refunds', 0)}")
    print(f"  подсказки LLM применены: {stats.get('llm', 0)}")
    print(f"  ручных решений сохранено: {stats['kept_manual']}")
    print(f"  осталось непонятных: {stats['unknown']}")
    conn.close()
    return 0


def cmd_review(args) -> int:
    conn, settings = _open(args)
    if args.apply:
        if not args.category:
            print("нужно указать --category", file=sys.stderr)
            return 2
        changed = categorize_mod.apply_cluster(
            conn, settings, args.apply, args.category, add_rule=not args.no_rule
        )
        print(f"Кластер {args.apply}: размечено операций {changed}, категория «{args.category}»"
              f"{'' if args.no_rule else ', правило добавлено в config/rules.csv'}")
        if not args.no_rule:
            settings = Settings.load(args.root)  # перечитываем правила
            stats = categorize_mod.categorize_all(conn, settings)
            print(f"Правила переприменены: по правилам разобрано {stats['rules']}, непонятных {stats['unknown']}")
        conn.close()
        return 0

    if args.llm or args.llm_response or args.export:
        applied = categorize_mod.apply_llm_suggestions(conn, settings, response_path=args.llm_response)
        print(f"Подсказок применено: {applied}")

    clusters = categorize_mod.unknown_clusters(conn, settings)
    if args.export:
        items = categorize_mod.clusters_for_llm(clusters, limit=settings.llm.max_purposes)
        count = categorize_llm_export(settings, items, args.export)
        print(f"Запрос для внешней LLM выгружен: {args.export} ({count} групп)")
        print(f"Положите ответ в reports/llm_response.json и запустите: "
              f"python -m fincash.cli review --llm-response reports/llm_response.json")

    if args.json:
        print(json.dumps([
            {key: value for key, value in cluster.items() if key != "ids"} for cluster in clusters
        ], ensure_ascii=False, indent=2, default=str))
    else:
        if not clusters:
            print("Непонятных операций нет — всё разобрано.")
        else:
            print_table(
                ["ключ", "что это", "вид", "оп.", "сумма", "примеры", "подсказка"],
                [
                    [
                        cluster["key"],
                        cluster["representative"][:40],
                        cluster["kind"],
                        cluster["n"],
                        money(cluster["total"]),
                        " | ".join(
                            f'{sample["date"]} {money(sample["amount"])} {sample["purpose"][:40]}'
                            for sample in cluster["samples"][:2]
                        ),
                        cluster.get("suggestion") or "",
                    ]
                    for cluster in clusters
                ],
            )
            print("\nРазобрать группу: review --apply <ключ> --category \"Продукты\" [--no-rule]")
            print("Подсказать через LLM: review --llm  (внешняя модель из config/llm.toml)")
    conn.close()
    return 0


def categorize_llm_export(settings, items, path) -> int:
    from . import categorize_llm

    return categorize_llm.export_request(settings, items, path)


def cmd_reconcile(args) -> int:
    conn, settings = _open(args)
    result = reconcile_mod.reconcile_accounts(conn, settings)
    print_table(
        ["счёт", "банк", "начало", "приход", "расход", "конец", "изменение", "сверка"],
        [
            [
                item["name"], item["bank"],
                money(item["opening"], item["currency"]),
                money(item["movement_in"], item["currency"]),
                money(item["movement_out"], item["currency"]),
                money(item["closing"], item["currency"]),
                money(item["delta"], item["currency"]),
                "сходится" if item["reconciled"] else ("нет остатков" if not item["has_balances"] else "РАСХОЖДЕНИЕ"),
            ]
            for item in result["accounts"]
        ],
    )
    if result["issues"]:
        print(f"\nРасхождений: {len(result['issues'])}")
        print_table(
            ["счёт", "дата", "ожидалось", "в выписке", "разница"],
            [[issue["account_id"], issue["op_date"], money(issue["expected"]), money(issue["actual"]),
              money(issue["diff"])] for issue in result["issues"]],
            limit=20,
        )
        print("\nЭто значит: в выписке пропущены или задвоены операции, либо парсер что-то не так прочитал.")
    else:
        print("\nСверка чистая: движение денег совпадает с изменением остатков.")
    conn.close()
    return 0


def cmd_report(args) -> int:
    conn, settings = _open(args)
    data = report_mod.build_analytics(conn, settings)
    html_path = settings.reports_dir / (args.name + ".html")
    report_mod.render_html(data, settings, html_path)
    written = [str(html_path)]
    if args.xlsx:
        xlsx_path = settings.reports_dir / (args.name + ".xlsx")
        report_mod.export_xlsx(conn, data, xlsx_path)
        written.append(str(xlsx_path))
    json_path = settings.reports_dir / (args.name + ".json")
    report_mod.export_json(data, json_path)
    written.append(str(json_path))
    totals = data["totals"]
    print(f"Период: {data['period']['start']} — {data['period']['end']} · операций {totals['operations']}")
    print(f"Доходы {money(totals['income'])} · расходы {money(totals['expense'])} · сальдо {money(totals['net'])}")
    print(f"Переводы между своими: {money(totals['transfers'])} (вне доходов и расходов)")
    print(f"Непонятных операций: {data['quality']['unknown_count']} на {money(data['quality']['unknown_sum'])}")
    print("Готово:")
    for path in written:
        print(f"  {path}")
    if args.open:
        import webbrowser

        webbrowser.open(html_path.as_uri())
    conn.close()
    return 0


def cmd_all(args) -> int:
    conn, settings = _open(args)
    _run_pipeline(
        conn, settings, settings.raw_dir,
        use_llm=args.llm, llm_response=args.llm_response,
        name=args.name, xlsx=args.xlsx, force=args.force,
        open_report=getattr(args, "open", False),
    )
    conn.close()
    return 0


def cmd_menu(args) -> int:
    from .menu import run_menu

    return run_menu(args.root, args.db)


def _run_pipeline(conn, settings, source_dir, *, use_llm: bool = False,
                  llm_response: str | None = None, name: str = "report",
                  xlsx: bool = False, force: bool = False, open_report: bool = False) -> dict:
    print("1/5 Импорт выписок")
    results = ingest.import_path(conn, source_dir, settings=settings, force=force)
    for item in results:
        print(f"   {Path(item.file).name}: +{item.inserted} новых, {item.duplicates} дублей, "
              f"{item.quarantined} в карантине ({item.status})")
    if not results:
        print(f"   в {source_dir} нет файлов выписок")

    print("2/5 Переводы между своими счетами")
    transfer_stats = transfers_mod.rebuild_matches(conn, settings)
    print(f"   связано пар: {transfer_stats['paired']} на {money(transfer_stats['volume'])}; "
          f"ждут решения: {transfer_stats['candidates']}")

    print("3/5 Категоризация")
    cat_stats = categorize_mod.categorize_all(conn, settings, use_llm=use_llm,
                                              llm_response_path=llm_response)
    print(f"   по правилам: {cat_stats['rules']}, наличные: {cat_stats['cash']}, "
          f"возвраты: {cat_stats.get('refunds', 0)}, LLM: {cat_stats.get('llm', 0)}, "
          f"непонятных: {cat_stats['unknown']}")

    print("4/5 Сверка остатков")
    reconcile_result = reconcile_mod.reconcile_accounts(conn, settings)
    print(f"   расхождений: {len(reconcile_result['issues'])}")

    print("5/5 Отчёт")
    data = report_mod.build_analytics(conn, settings)
    html_path = settings.reports_dir / (name + ".html")
    report_mod.render_html(data, settings, html_path)
    report_mod.export_json(data, settings.reports_dir / (name + ".json"))
    if xlsx:
        report_mod.export_xlsx(conn, data, settings.reports_dir / (name + ".xlsx"))
    totals = data["totals"]
    print(f"   доходы {money(totals['income'])} · расходы {money(totals['expense'])} · "
          f"сальдо {money(totals['net'])} · непонятных {data['quality']['unknown_count']}")
    print(f"   {html_path}")
    if open_report:
        import webbrowser

        try:
            webbrowser.open(html_path.resolve().as_uri())
        except Exception as error:  # noqa: BLE001
            print(f"   откройте вручную: {html_path} ({error})")
    return {"imports": results, "transfers": transfer_stats, "categories": cat_stats,
            "reconcile": reconcile_result, "analytics": data}


def cmd_status(args) -> int:
    conn, settings = _open(args)
    imports = conn.execute("SELECT COUNT(*) AS c FROM imports").fetchone()["c"]
    transactions = conn.execute("SELECT COUNT(*) AS c FROM transactions").fetchone()["c"]
    unknown = conn.execute(
        "SELECT COUNT(*) AS c FROM transactions WHERE category = ?", (DEFAULT_CATEGORY,)
    ).fetchone()["c"]
    transfers = conn.execute("SELECT COUNT(*) AS c FROM transactions WHERE is_transfer = 1").fetchone()["c"]
    quarantine = conn.execute("SELECT COUNT(*) AS c FROM quarantine").fetchone()["c"]
    dedup = conn.execute("SELECT COUNT(*) AS c FROM dedup_log").fetchone()["c"]
    with_balance = conn.execute("SELECT COUNT(*) AS c FROM transactions WHERE balance_after IS NOT NULL").fetchone()["c"]
    print(f"База: {args.db or settings.db_path}")
    print(f"Импортов: {imports} · операций: {transactions} (из них с остатком: {with_balance})")
    print(f"Переводов между своими: {transfers} ног · дублей отброшено: {dedup} · в карантине: {quarantine}")
    print(f"Непонятных операций: {unknown}")
    print("\nПоследние импорты:")
    print_table(
        ["id", "файл", "счёт", "период", "строк", "новых", "дублей", "карантин", "когда"],
        [
            [row["id"], Path(row["file_path"]).name, row["account_id"],
             f"{row['period_start'] or ''}..{row['period_end'] or ''}",
             row["rows_parsed"], row["rows_inserted"], row["rows_duplicate"],
             row["rows_quarantined"], row["imported_at"]]
            for row in conn.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 10")
        ],
    )
    conn.close()
    return 0


def cmd_demo(args) -> int:
    """Собрать синтетические выписки 3 банков и прогнать весь конвейер."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tests import fixtures  # type: ignore

    root = Path(args.root)
    paths = fixtures.build_demo(root)
    print("Сгенерированы демо-выписки:")
    for name, path in paths.items():
        print(f"  {name}: {path.relative_to(root) if path else 'не создано (нет браузера для PDF)'}")
    if not args.db:
        args.db = str(root / "data" / "demo.sqlite")
    if Path(args.db).exists() and args.reset:
        Path(args.db).unlink()
    conn, settings = _open(args)
    _run_pipeline(
        conn, settings, root / "data" / "demo" / "raw",
        use_llm=getattr(args, "llm", False), llm_response=None,
        name=args.name or "demo_report", xlsx=True,
        open_report=getattr(args, "open", False),
    )
    conn.close()
    return 0


# ---------------------------------------------------------------------------
#  Разбор аргументов
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fincash",
        description="Локальный анализ денежных потоков по выпискам из нескольких банков",
    )
    parser.add_argument("--root", default=str(_root_default()), help="папка проекта (по умолчанию — эта)")
    parser.add_argument("--db", default=None, help="путь к базе SQLite (по умолчанию data/fincash.sqlite)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="создать базу и показать конфигурацию").set_defaults(func=cmd_init)
    sub.add_parser("status", help="что уже импортировано").set_defaults(func=cmd_status)

    imp = sub.add_parser("import", help="импортировать файлы или папки с выписками")
    imp.add_argument("paths", nargs="+")
    imp.add_argument("--profile", default=None, help="имя профиля банка из config/profiles")
    imp.add_argument("--force", action="store_true", help="импортировать даже уже известный файл")
    imp.set_defaults(func=cmd_import)

    tr = sub.add_parser("transfers", help="найти/проверить переводы между своими счетами")
    tr.add_argument("--confirm", type=int, default=None, help="подтвердить кандидата по id")
    tr.add_argument("--reject", type=int, default=None, help="отклонить кандидата по id")
    tr.set_defaults(func=cmd_transfers)

    cat = sub.add_parser("categorize", help="разложить операции по категориям")
    cat.add_argument("--llm", action="store_true", help="спросить LLM про непонятные операции")
    cat.add_argument("--llm-response", default=None, help="файл с ответом внешней LLM (режим agent)")
    cat.set_defaults(func=cmd_categorize)

    rev = sub.add_parser("review", help="разбор непонятных операций (кластеры) и подсказки LLM")
    rev.add_argument("--apply", default=None, help="ключ кластера, который размечаем")
    rev.add_argument("--category", default=None, help="категория для кластера")
    rev.add_argument("--no-rule", action="store_true", help="не создавать правило из решения")
    rev.add_argument("--llm", action="store_true", help="получить подсказки от LLM")
    rev.add_argument("--llm-response", default=None, help="файл с ответом внешней LLM")
    rev.add_argument("--export", default=None, help="выгрузить запрос для внешней LLM в файл")
    rev.add_argument("--json", action="store_true", help="вывести кластеры как JSON")
    rev.set_defaults(func=cmd_review)

    sub.add_parser("reconcile", help="сверить движение денег с остатками").set_defaults(func=cmd_reconcile)

    rep = sub.add_parser("report", help="собрать HTML-отчёт (и Excel)")
    rep.add_argument("--xlsx", action="store_true", help="дополнительно выгрузить Excel")
    rep.add_argument("--open", action="store_true", help="открыть отчёт в браузере")
    rep.add_argument("--name", default="report", help="имя файла отчёта")
    rep.set_defaults(func=cmd_report)

    all_cmd = sub.add_parser("all", help="импорт + переводы + категории + сверка + отчёт")
    all_cmd.add_argument("--llm", action="store_true", help="спросить LLM про непонятные операции")
    all_cmd.add_argument("--llm-response", default=None, help="файл с ответом внешней LLM")
    all_cmd.add_argument("--xlsx", action="store_true", help="дополнительно выгрузить Excel")
    all_cmd.add_argument("--force", action="store_true", help="переимпортировать файлы")
    all_cmd.add_argument("--open", action="store_true", help="открыть отчёт в браузере")
    all_cmd.add_argument("--name", default="report", help="имя файла отчёта")
    all_cmd.set_defaults(func=cmd_all)

    sub.add_parser("menu", help="интерактивное меню (запуск двойным кликом)").set_defaults(func=cmd_menu)

    demo = sub.add_parser("demo", help="сгенерировать демо-выписки и прогнать всё на них")
    demo.add_argument("--reset", action="store_true", help="пересоздать демо-базу")
    demo.add_argument("--llm", action="store_true", help="использовать LLM на демо-данных")
    demo.add_argument("--open", action="store_true", help="открыть отчёт в браузере")
    demo.add_argument("--name", default="demo_report")
    demo.add_argument("--xlsx", action="store_true", default=True)
    demo.set_defaults(func=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        args.xlsx = True
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
