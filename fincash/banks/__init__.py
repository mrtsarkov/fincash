"""Специализированные парсеры выписок по банкам.

Общий разбор из sources.py («дата в начале, суммы в конце строки») подходит для
простых выписок, но настоящие PDF банков устроены сложнее: многострочные описания,
направление операции определяется колонкой (а не знаком), номера документов
переносятся на другую строку. Для таких форматов пишется отдельный парсер.

Контракт парсера:

    def parse(path: Path, profile: Profile, settings: Settings) -> ParseOutcome

    * возвращает ParseOutcome с rows (ParsedRow), quarantine и реквизитами,
      которые удалось прочитать в самой выписке (account_hint, holder, totals);
    * account_id в строках заполняет вызывающий (ingest) — по номеру счёта
      из account_hint; парсер счёта не знает;
    * amount знаковый: плюс — поступление, минус — списание;
    * всё, что не удалось разобрать, идёт в quarantine с причиной, а не теряется.

Как подключить: в config/profiles/<банк>.toml указать
    [source]
    kind = "pdf"
    parser = "bks"          # имя из PARSERS
    detect = "БКС Банк"     # по этой строке файл опознаётся по содержимому
    account_from_file = true
"""

from __future__ import annotations

import importlib
from typing import Callable

# имя парсера -> модуль внутри пакета
_MODULES = {
    "bks": ".bks",
    "sber": ".sber",
    "ozon": ".ozon",
}


def get_parser(name: str) -> Callable | None:
    """Ленивая загрузка: отсутствующий модуль не ломает остальные парсеры."""
    key = (name or "").strip().lower()
    module_name = _MODULES.get(key)
    if module_name is None:
        return None
    try:
        module = importlib.import_module(module_name, __package__)
    except ImportError:
        return None
    return getattr(module, "parse", None)


def available() -> list[str]:
    return sorted(key for key in _MODULES if get_parser(key) is not None)
