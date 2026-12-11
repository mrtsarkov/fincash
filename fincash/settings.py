"""Загрузка конфигурации: счета, категории, правила, профили банков, LLM."""

from __future__ import annotations

import csv
import fnmatch
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CATEGORY = "Без категории"
TRANSFER_CATEGORY = "Переводы между своими счетами"
CASH_CATEGORY = "Наличные (не разобрано)"

CATEGORY_TYPES = {
    "income",     # доход
    "expense",    # расход
    "fee",        # комиссия/банковский сбор — тоже расход, но видно отдельно
    "transfer",   # перемещение между своими счетами — вне P&L
    "cash",       # снятие наличных — вне P&L, но видно как «слепая зона»
    "refund",     # возврат — уменьшает расход, а не увеличивает доход
    "investment", # перевод в инвестиции — вне P&L по умолчанию
    "excluded",   # служебное, не считается
    "uncertain",  # непонятное: считается по направлению, но помечается флагом
}

RULE_COLUMNS = (
    "priority",
    "enabled",
    "purpose_contains",
    "purpose_regex",
    "counterparty_contains",
    "bank_category_contains",
    "mcc_in",
    "account_id",
    "direction",
    "amount_abs_min",
    "amount_abs_max",
    "category",
    "tags",
    "note",
)


@dataclass
class Account:
    id: str
    bank: str
    name: str
    kind: str = "debit"          # debit | credit | savings | cash | invest
    currency: str = "RUB"
    opening_balance: float | None = None
    include_in_pnl: bool = True
    note: str = ""
    owner: str = ""
    numbers: list[str] = field(default_factory=list)   # номера счёта, как их печатает банк

    @property
    def digits(self) -> list[str]:
        return [re.sub(r"\D", "", number) for number in self.numbers if number]


@dataclass
class LlmConfig:
    mode: str = "external"       # external | local | off
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout_sec: int = 120
    max_purposes: int = 40
    send_context: str = "purpose"  # purpose | full
    label: str = "external"

    @property
    def enabled(self) -> bool:
        return self.mode != "off" and bool(self.base_url and self.model)


@dataclass
class Profile:
    name: str
    path: Path
    source: dict = field(default_factory=dict)
    header: dict = field(default_factory=dict)
    pdf: dict = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return str(self.source.get("kind", "csv")).lower()

    @property
    def account_id(self) -> str:
        return str(self.source.get("account_id", ""))

    @property
    def file_patterns(self) -> list[str]:
        raw = self.source.get("file_patterns") or self.source.get("file_pattern") or ""
        if isinstance(raw, str):
            raw = [raw] if raw else []
        return [str(item) for item in raw]

    @property
    def parser(self) -> str:
        """Имя специализированного парсера из fincash.banks (пусто — общий разбор)."""
        return str(self.source.get("parser", "")).strip()

    @property
    def detect(self) -> list[str]:
        """Регулярки для определения банка по СОДЕРЖИМОМУ файла (шапка выписки)."""
        raw = self.source.get("detect") or []
        if isinstance(raw, str):
            raw = [raw] if raw else []
        return [str(item) for item in raw]

    @property
    def accept_any(self) -> bool:
        """Явно разрешить брать файлы этого типа без совпадения по имени."""
        return bool(self.source.get("accept_any", False))

    @property
    def account_from_file(self) -> bool:
        """Номер счёта берётся из самой выписки, а не из профиля."""
        return bool(self.source.get("account_from_file", False))


ACCOUNTS_FILE = "accounts.toml"
# Личные реквизиты (ФИО, телефоны, номера счетов) — в отдельном файле, который
# не попадает в git. Если он есть, его значения объединяются с accounts.toml:
# списки «своих» признаков дополняются, счета с тем же id заменяются.
ACCOUNTS_LOCAL_FILE = "accounts.local.toml"


@dataclass
class Settings:
    root: Path
    base_currency: str = "RUB"
    transfer_max_days: int = 3
    transfer_max_days_fx: int = 5
    fee_tolerance_abs: float = 50.0
    fee_tolerance_pct: float = 0.005
    auto_pair_score: float = 0.75
    review_score: float = 0.50
    dedup_slack_days: int = 2
    cluster_similarity: float = 0.86
    refund_max_days: int = 120
    transfer_category: str = TRANSFER_CATEGORY
    cash_category: str = CASH_CATEGORY
    unmatched_transfer_category: str = "Переводы вне выписок"
    own_names: list[str] = field(default_factory=list)
    own_inns: list[str] = field(default_factory=list)
    own_phones: list[str] = field(default_factory=list)
    own_cards: list[str] = field(default_factory=list)
    own_accounts: list[str] = field(default_factory=list)
    transfer_markers: list[str] = field(default_factory=list)
    strong_markers: list[str] = field(default_factory=list)
    cash_markers: list[str] = field(default_factory=list)
    salary_markers: list[str] = field(default_factory=list)
    accounts: dict[str, Account] = field(default_factory=dict)
    categories: dict[str, dict] = field(default_factory=dict)
    rules: list[dict] = field(default_factory=list)
    profiles: list[Profile] = field(default_factory=list)
    llm: LlmConfig = field(default_factory=LlmConfig)
    llm_fallback_local: LlmConfig | None = None

    # --- пути -------------------------------------------------------------
    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def raw_dir(self) -> Path:
        return self.root / "data" / "raw"

    @property
    def db_path(self) -> Path:
        override = os.environ.get("FINCASH_DB")
        return Path(override) if override else self.root / "data" / "fincash.sqlite"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    # --- загрузка ---------------------------------------------------------
    @classmethod
    def load(cls, root: str | Path) -> "Settings":
        root = Path(root).resolve()
        config_dir = root / "config"
        settings = cls(root=root)

        accounts_file = config_dir / ACCOUNTS_FILE
        if accounts_file.exists():
            settings._load_accounts(accounts_file)
        local_accounts_file = config_dir / ACCOUNTS_LOCAL_FILE
        if local_accounts_file.exists():
            settings._load_accounts(local_accounts_file)

        categories_file = config_dir / "categories.toml"
        if categories_file.exists():
            with open(categories_file, "rb") as handle:
                data = tomllib.load(handle)
            for item in data.get("categories", []):
                ctype = str(item.get("type", "expense")).lower()
                if ctype not in CATEGORY_TYPES:
                    raise ValueError(f"categories.toml: неизвестный type={ctype!r} у {item.get('name')!r}")
                settings.categories[str(item["name"])] = {
                    "name": str(item["name"]),
                    "type": ctype,
                    "group": str(item.get("group", "")),
                    "keywords": [str(x).lower() for x in item.get("keywords", [])],
                }

        rules_file = config_dir / "rules.csv"
        if rules_file.exists():
            settings.rules = load_rules(rules_file)

        profiles_dir = config_dir / "profiles"
        if profiles_dir.exists():
            for profile_file in sorted(profiles_dir.glob("*.toml")):
                with open(profile_file, "rb") as handle:
                    data = tomllib.load(handle)
                settings.profiles.append(
                    Profile(
                        name=str(data.get("name", profile_file.stem)),
                        path=profile_file,
                        source=dict(data.get("source", {})),
                        header=dict(data.get("header", {})),
                        pdf=dict(data.get("pdf", {})),
                    )
                )

        llm_file = config_dir / "llm.toml"
        if llm_file.exists():
            with open(llm_file, "rb") as handle:
                data = tomllib.load(handle)
            mode = str(data.get("mode", "external")).lower()
            external = dict(data.get("external", {}))
            local = dict(data.get("local", {}))
            settings.llm = cls._make_llm(mode, external, "external")
            if local:
                settings.llm_fallback_local = cls._make_llm("local", local, "local")

        return settings

    def _load_accounts(self, path: Path) -> None:
        """Прочитать accounts.toml или accounts.local.toml и наложить на настройки.

        Файлы можно держать раздельно: в accounts.toml — шаблон и демо-счета,
        в accounts.local.toml — свои реквизиты. Списки «своих» признаков
        объединяются (без повторов), счёт с тем же id заменяется целиком.
        """
        with open(path, "rb") as handle:
            data = tomllib.load(handle)

        general = data.get("settings", {})
        self.base_currency = str(general.get("base_currency", self.base_currency))
        for key in (
            "transfer_max_days",
            "transfer_max_days_fx",
            "fee_tolerance_abs",
            "fee_tolerance_pct",
            "auto_pair_score",
            "review_score",
            "dedup_slack_days",
            "cluster_similarity",
            "refund_max_days",
        ):
            if key in general:
                setattr(self, key, type(getattr(self, key))(general[key]))
        for key in ("transfer_category", "cash_category"):
            if key in general:
                setattr(self, key, str(general[key]))

        own = data.get("own", {})
        for key in ("names", "inns", "phones", "cards", "accounts"):
            values = [str(item) for item in own.get(key, [])]
            current = getattr(self, f"own_{key}")
            setattr(self, f"own_{key}", _merge_unique(current, values))

        markers = data.get("markers", {})
        for key, attribute in (
            ("transfer", "transfer_markers"),
            ("strong_transfer", "strong_markers"),
            ("cash", "cash_markers"),
            ("salary", "salary_markers"),
        ):
            values = [str(item) for item in markers.get(key, [])]
            setattr(self, attribute, _merge_unique(getattr(self, attribute), values))

        for item in data.get("accounts", []):
            account = Account(
                id=str(item["id"]),
                bank=str(item.get("bank", "")),
                name=str(item.get("name", item["id"])),
                kind=str(item.get("kind", "debit")),
                currency=str(item.get("currency", self.base_currency)),
                opening_balance=(
                    float(item["opening_balance"]) if item.get("opening_balance") is not None else None
                ),
                include_in_pnl=bool(item.get("include_in_pnl", True)),
                note=str(item.get("note", "")),
                owner=str(item.get("owner", "")),
                numbers=[str(number) for number in item.get("numbers", [])],
            )
            self.accounts[account.id] = account

    @staticmethod
    def _make_llm(mode: str, block: dict, label: str) -> LlmConfig:
        api_key = ""
        env_name = block.get("api_key_env")
        if env_name:
            api_key = os.environ.get(str(env_name), "")
        if not api_key and block.get("api_key"):
            api_key = str(block["api_key"])
        if not api_key and block.get("api_key_file"):
            key_path = Path(os.path.expanduser(str(block["api_key_file"])))
            if key_path.exists():
                api_key = key_path.read_text(encoding="utf-8").strip()
        return LlmConfig(
            mode=mode,
            base_url=str(block.get("base_url", "")).rstrip("/"),
            model=str(block.get("model", "")),
            api_key=api_key,
            timeout_sec=int(block.get("timeout_sec", 120)),
            max_purposes=int(block.get("max_purposes_per_call", 40)),
            send_context=str(block.get("send_context", "purpose")),
            label=label,
        )

    # --- выбор профиля ----------------------------------------------------
    def profile_for_file(self, path: str | Path, explicit: str | None = None) -> Profile | None:
        """Профиль подбирается ТОЛЬКО по имени файла или по явному accept_any.

        Угадывание «единственный профиль такого типа» убрано: именно оно однажды
        свалило пять разных выписок в один счёт. Если файл не опознан — импорт
        честно пропускается с подсказкой, а не превращается в мусор.
        """
        path = Path(path)
        if explicit:
            for profile in self.profiles:
                if profile.name == explicit or profile.path.stem == explicit:
                    return profile
            raise KeyError(f"профиль {explicit!r} не найден в config/profiles")
        for profile in self.profiles:
            for pattern in profile.file_patterns:
                if fnmatch.fnmatch(path.name.lower(), pattern.lower()):
                    return profile
        suffix = path.suffix.lower()
        kind = {".csv": "csv", ".txt": "csv", ".xlsx": "xlsx", ".xls": "xlsx", ".pdf": "pdf"}.get(suffix)
        if kind:
            for profile in self.profiles:
                if profile.kind == kind and profile.accept_any:
                    return profile
        return None

    def account_by_number(self, number: str) -> Account | None:
        """Найти счёт по номеру, который напечатан в выписке."""
        digits = re.sub(r"\D", "", number or "")
        if not digits:
            return None
        for account in self.accounts.values():
            for candidate in account.digits:
                if candidate and (candidate == digits or candidate.endswith(digits[-8:])
                                  or digits.endswith(candidate[-8:])):
                    return account
        return None

    def category_type(self, name: str) -> str:
        item = self.categories.get(name)
        if not item:
            return "uncertain"
        return str(item["type"])

    def category_names(self) -> list[str]:
        return list(self.categories.keys())


def _merge_unique(base: list[str], extra: list[str]) -> list[str]:
    """Дополнить список без повторов (регистр не важен, порядок сохраняется)."""
    result = list(base)
    seen = {item.casefold() for item in result}
    for item in extra:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def load_rules(path: str | Path) -> list[dict]:
    """Правила категоризации из CSV. Пустые строки и # — комментарии."""
    rules: list[dict] = []
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [col for col in ("priority", "category") if col not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"rules.csv: нет обязательных колонок {missing}")
        for index, row in enumerate(reader):
            if not any((value or "").strip() for value in row.values()):
                continue
            if str(row.get("priority", "")).strip().startswith("#"):
                continue
            rule = {key: (row.get(key) or "").strip() for key in RULE_COLUMNS}
            rule["priority"] = int(float(rule["priority"] or 1000))
            rule["enabled"] = rule["enabled"].lower() not in {"0", "false", "no", "нет", ""}
            rule["_row"] = index + 2  # номер строки в файле — для понятных ошибок
            rule["_source"] = str(path)
            if rule["category"]:
                rules.append(rule)
    rules.sort(key=lambda item: (item["priority"], item["_row"]))
    return rules


def append_rule(path: str | Path, **fields) -> None:
    """Дописать правило в rules.csv (используется командой review --rule)."""
    path = Path(path)
    row = {col: "" for col in RULE_COLUMNS}
    row.update({key: value for key, value in fields.items() if key in RULE_COLUMNS})
    row["enabled"] = row["enabled"] or "1"
    row["priority"] = row["priority"] or "500"
    exists = path.exists()
    with open(path, "a", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(RULE_COLUMNS))
        if not exists:
            writer.writeheader()
        writer.writerow(row)
