"""Синтетические выписки трёх «банков» — для проверки конвейера без реальных данных.

Сценарий специально содержит все сложные случаи:
  * перевод между своими счетами (Сбер → Тинькофф) и повторная выгрузка периода;
  * погашение кредитной карты (иначе расходы посчитались бы дважды);
  * снятие наличных (слепая зона);
  * возврат покупки (не доход);
  * две одинаковые покупки в один день (дедупликация не должна их съесть);
  * валютный перевод Сбер → ВТБ (суммы не сверяются, работает признак «свой счёт»);
  * нетипично крупная трата, непонятный мерчант, строка с битой датой.
"""

from __future__ import annotations

import html
import subprocess
import tempfile
from pathlib import Path

BROWSERS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)

SALARY_ID = "ООО РОМАШКА"

SBER = [
    ("2026-07-05", 180000, "Зачисление заработной платы", SALARY_ID, "", "Зарплата"),
    ("2026-07-08", -45000, "Аренда квартиры", "ИП Смирнов", "", "Аренда"),
    ("2026-07-10", -50000, "Перевод на карту *9021", "Перевод на карту", "", "Переводы"),
    ("2026-07-12", -3200, "PYATEROCHKA 1234", "PYATEROCHKA", "5411", "Супермаркеты"),
    ("2026-07-14", -250, "KOFEYNYA NA LENINA", "KOFEYNYA", "5814", "Кафе"),
    ("2026-07-14", -250, "KOFEYNYA NA LENINA", "KOFEYNYA", "5814", "Кафе"),
    ("2026-07-15", -299, "YANDEX PLUS", "YANDEX PLUS", "5815", "Развлечения"),
    ("2026-07-18", -20000, "Выдача наличных ATM 001234", "Банкомат", "", "Наличные"),
    ("2026-08-05", 180000, "Зачисление заработной платы", SALARY_ID, "", "Зарплата"),
    ("2026-08-08", -45000, "Аренда квартиры", "ИП Смирнов", "", "Аренда"),
    ("2026-08-10", -92500, "Перевод на счёт 4081781000000004417 в валюте USD", "ВТБ", "", "Переводы"),
    ("2026-08-12", -30000, "Погашение кредитной карты *3312", "Тинькофф", "", "Погашение"),
    ("2026-08-14", -5400, "MAGNIT MM KOSMOS", "MAGNIT", "5411", "Супермаркеты"),
    ("2026-08-16", -299, "YANDEX PLUS", "YANDEX PLUS", "5815", "Развлечения"),
    ("2026-08-20", -120000, "AVTOSALON ROLF", "РОЛЬФ", "", "Авто"),
    ("2026-08-25", -1200, "METRO STATION", "МЕТРО", "4111", "Транспорт"),
    ("2026-09-05", 180000, "Зачисление заработной платы", SALARY_ID, "", "Зарплата"),
    ("2026-09-08", -45000, "Аренда квартиры", "ИП Смирнов", "", "Аренда"),
    ("2026-09-09", -299, "YANDEX PLUS", "YANDEX PLUS", "5815", "Развлечения"),
    ("2026-09-11", -4100, "APTEKA 36.6", "АПТЕКА 36,6", "5912", "Аптека"),
    ("2026-09-15", -2800, "YANDEX*GO", "YANDEX GO", "4121", "Такси"),
    ("2026-09-28", -15000, "Перевод на карту *9021", "Перевод на карту", "", "Переводы"),
    ("2026-10-05", 180000, "Зачисление заработной платы", SALARY_ID, "", "Зарплата"),
    ("2026-10-07", -299, "YANDEX PLUS", "YANDEX PLUS", "5815", "Развлечения"),
]

SBER_REEXPORT_EXTRA = ("2026-10-09", -250, "KOFEYNYA NA LENINA", "KOFEYNYA", "5814", "Кафе")

TINKOFF_DEBIT = [
    ("2026-07-10", 50000, "Перевод с карты *4417", "Перевод с карты", "", "Переводы"),
    ("2026-07-11", -4500, "WILDBERRIES", "WILDBERRIES", "5651", "Одежда"),
    ("2026-07-20", -2900, "IVI.RU", "IVI", "5815", "Развлечения"),
    ("2026-08-02", -6200, "OZON", "OZON", "5651", "Одежда"),
    ("2026-08-15", -1800, "IP SIDOROV A.A.", "IP SIDOROV A.A.", "", ""),
    ("2026-09-02", -3300, "IP SIDOROV A.A.", "IP SIDOROV A.A.", "", ""),
    ("2026-09-28", 15000, "Перевод с карты *4417", "Перевод с карты", "", "Переводы"),
    ("2026-10-01", -7800, "DNS", "DNS", "5732", "Электроника"),
]

TINKOFF_CREDIT = [
    ("2026-07-06", -12000, "MOVIDA", "MOVIDA", "5651", "Одежда"),
    ("2026-07-25", -3500, "KAFE PUSHKIN", "KAFE PUSHKIN", "5812", "Кафе"),
    ("2026-08-12", 30000, "Погашение задолженности по кредитной карте", "Тинькофф", "", "Погашение"),
    ("2026-08-13", -2990, "OZON", "OZON", "5651", "Одежда"),
    ("2026-08-18", -1500, "OOO ROMASHKA", SALARY_ID, "5812", "Кафе"),
    ("2026-09-04", 1500, "Возврат покупки OOO ROMASHKA", SALARY_ID, "5399", "Возврат"),
    ("2026-10-02", -6700, "WILDBERRIES", "WILDBERRIES", "5651", "Одежда"),
]

VTB_USD = [
    ("2026-08-10", 1000, "Перевод со счёта 4081781000000004417, покупка USD", "Сбербанк"),
    ("2026-09-06", -120, "AMAZON MARKETPLACE", "AMAZON"),
]

OPENINGS = {"sber-main": 120000.0, "tinkoff-main": 45000.0, "tinkoff-credit": 0.0, "vtb-usd": 500.0}

# Ожидаемые итоги (для тестов): только базовая валюта RUB, переводы и наличные вне P&L.
EXPECTED = {
    "income": 720000.0,          # 4 зарплаты
    "expense": 326836.0,         # расходы в RUB без переводов, наличных и возврата
                                 # (включая 250 ₽ кофе из повторной выгрузки Сбера)
    "refunds": 1500.0,
    "cash": 20000.0,
    "transfers": 187500.0,       # 50 000 + 30 000 + 15 000 + 92 500 (USD-нога вне RUB-итогов)
    "transfer_pairs": 4,
    "unknown_operations": 4,     # AVTOSALON, 2× IP SIDOROV, AMAZON (USD)
    "salary_count": 4,
}


def _with_balance(script: list[tuple], opening: float) -> list[dict]:
    balance = float(opening)
    rows = []
    for item in script:
        op_date, amount, purpose = item[0], item[1], item[2]
        counterparty = item[3] if len(item) > 3 else ""
        mcc = item[4] if len(item) > 4 else ""
        bank_category = item[5] if len(item) > 5 else ""
        balance = round(balance + float(amount), 2)
        rows.append(
            {
                "date": op_date,
                "amount": float(amount),
                "purpose": purpose,
                "counterparty": counterparty,
                "mcc": mcc,
                "bank_category": bank_category,
                "balance": balance,
            }
        )
    return rows


def _money(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _pdf_money(value: float) -> str:
    """1 000,00 — как в настоящих выписках (пробел как разделитель тысяч)."""
    return f"{abs(float(value)):,.2f}".replace(",", " ").replace(".", ",")


def write_sber_csv(path: Path, rows: list[dict], broken_row: bool = False) -> Path:
    """Сбербанк: cp1251, разделитель «;», две служебные строки сверху и «Итого» снизу."""
    lines = [
        "Выписка по счёту 4081781000000004417 за период",
        "Клиент: ИВАНОВ ДМИТРИЙ СЕРГЕЕВИЧ",
        "Дата операции;Дата проводки;Категория;Сумма операции;Валюта операции;Описание;Контрагент;Номер карты;MCC;Остаток",
    ]
    for row in rows:
        lines.append(
            ";".join(
                [
                    row["date"], row["date"], row["bank_category"], _money(row["amount"]), "RUB",
                    row["purpose"], row["counterparty"], "*4417", row["mcc"], _money(row["balance"]),
                ]
            )
        )
    if broken_row:
        lines.append("32.13.2026;32.13.2026;Прочее;-999,00;RUB;БИТАЯ ДАТА;ТЕСТ;;;0,00")
    lines.append("Итого;;;0,00;;;;;;")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("cp1251"))
    return path


def write_tinkoff_xlsx(path: Path, rows: list[dict]) -> Path:
    """Тинькофф: XLSX, сверху четыре служебные строки, таблица начинается с пятой."""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Операции"
    sheet.append(["Тинькофф Банк"])
    sheet.append(["Выписка по операциям"])
    sheet.append([f"Клиент: ИВАНОВ ДМИТРИЙ СЕРГЕЕВИЧ"])
    sheet.append([])
    sheet.append(["Дата операции", "Сумма операции", "Валюта операции", "Описание", "Контрагент",
                  "MCC", "Категория", "Остаток"])
    for row in rows:
        sheet.append([
            row["date"], row["amount"], "RUB", row["purpose"], row["counterparty"],
            row["mcc"], row["bank_category"], row["balance"],
        ])
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(str(path))
    return path


def write_vtb_pdf(path: Path, rows: list[dict], currency: str = "USD") -> Path | None:
    """ВТБ: PDF-выписка. Генерируем через headless-браузер (он есть на Windows)."""
    header = f"{'Дата':<10} {'Операция':<56} {'Сумма':>14} {'Остаток':>14}"
    lines = [
        "Выписка по счёту 4081781000000005555",
        f"Валюта счёта: {currency}",
        "",
        header,
        "-" * len(header),
    ]
    for row in rows:
        sign = "+" if row["amount"] > 0 else "-"
        amount = f"{sign}{_pdf_money(row['amount'])}"
        balance = _pdf_money(row["balance"])
        lines.append(f"{row['date']:<10} {row['purpose']:<56} {amount:>14} {balance:>14}")
    lines.append("")
    lines.append("Остаток на конец периода: " + _money(rows[-1]["balance"]))

    body = "<pre>" + html.escape("\n".join(lines)) + "</pre>"
    path.parent.mkdir(parents=True, exist_ok=True)
    html_path = path.with_suffix(".html")
    html_path.write_text(
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<style>body{margin:24px;}pre{font-family:Consolas,'Courier New',monospace;font-size:10px;"
        "line-height:1.5;white-space:pre;}</style></head><body>" + body + "</body></html>",
        encoding="utf-8",
    )

    for browser in BROWSERS:
        if not Path(browser).exists():
            continue
        with tempfile.TemporaryDirectory(prefix="fincash-edge-") as profile_dir:
            command = [
                browser, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                f"--user-data-dir={profile_dir}", f"--print-to-pdf={path}", html_path.as_uri(),
            ]
            try:
                subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=180, check=False)
            except (subprocess.SubprocessError, OSError):
                continue
        if path.exists() and path.stat().st_size > 0:
            return path
    return None


def build_demo(root: str | Path) -> dict[str, Path | None]:
    """Собрать демо-выписки в <root>/data/demo/raw и вернуть пути."""
    root = Path(root)
    raw = root / "data" / "demo" / "raw"

    sber_rows = _with_balance(SBER, OPENINGS["sber-main"])
    sber_extra = _with_balance(SBER + [SBER_REEXPORT_EXTRA], OPENINGS["sber-main"])
    debit_rows = _with_balance(TINKOFF_DEBIT, OPENINGS["tinkoff-main"])
    credit_rows = _with_balance(TINKOFF_CREDIT, OPENINGS["tinkoff-credit"])
    usd_rows = _with_balance(VTB_USD, OPENINGS["vtb-usd"])

    paths: dict[str, Path | None] = {
        "sber_csv": write_sber_csv(raw / "sber" / "sber_2026-07_10.csv", sber_rows, broken_row=True),
        "sber_reexport_csv": write_sber_csv(raw / "sber" / "sber_2026-07_10_reexport.csv", sber_extra, broken_row=True),
        "tinkoff_debit_xlsx": write_tinkoff_xlsx(raw / "tinkoff" / "tinkoff_debit_2026-07_10.xlsx", debit_rows),
        "tinkoff_credit_xlsx": write_tinkoff_xlsx(raw / "tinkoff" / "tinkoff_credit_2026-07_10.xlsx", credit_rows),
        "vtb_pdf": write_vtb_pdf(raw / "vtb" / "vtb_2026-07_10.pdf", usd_rows),
    }
    return paths


if __name__ == "__main__":
    for name, path in build_demo(Path(__file__).resolve().parent.parent).items():
        print(name, path)
