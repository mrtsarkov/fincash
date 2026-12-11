"""Хранилище: SQLite. Один файл, никаких серверов, легко бэкапить."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    id              TEXT PRIMARY KEY,
    bank            TEXT,
    name            TEXT,
    kind            TEXT,
    currency        TEXT,
    opening_balance REAL,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS imports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path        TEXT,
    file_sha256      TEXT UNIQUE,
    profile          TEXT,
    bank             TEXT,
    account_id       TEXT,
    period_start     TEXT,
    period_end       TEXT,
    rows_parsed      INTEGER DEFAULT 0,
    rows_inserted    INTEGER DEFAULT 0,
    rows_duplicate   INTEGER DEFAULT 0,
    rows_quarantined INTEGER DEFAULT 0,
    imported_at      TEXT,
    note             TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
    id                TEXT PRIMARY KEY,
    fingerprint       TEXT NOT NULL,
    account_id        TEXT NOT NULL,
    import_id         INTEGER REFERENCES imports(id),
    op_date           TEXT NOT NULL,
    op_ts             TEXT,
    value_date        TEXT,
    amount            REAL NOT NULL,
    currency          TEXT NOT NULL,
    direction         TEXT NOT NULL,
    purpose           TEXT,
    purpose_norm      TEXT,
    counterparty      TEXT,
    counterparty_key  TEXT,
    counterparty_inn  TEXT,
    mcc               TEXT,
    bank_category     TEXT,
    balance_after     REAL,
    card_mask         TEXT,
    doc_number        TEXT,
    is_transfer       INTEGER DEFAULT 0,
    transfer_group    TEXT,
    transfer_role     TEXT,
    transfer_fee      REAL,
    category          TEXT,
    category_type     TEXT,
    category_source   TEXT,
    category_conf     REAL,
    is_refund_of      TEXT,
    tags              TEXT,
    note              TEXT,
    raw_line          TEXT,
    source_seq        INTEGER,
    created_at        TEXT
);

CREATE INDEX IF NOT EXISTS idx_tx_account_date ON transactions(account_id, op_date);
CREATE INDEX IF NOT EXISTS idx_tx_fingerprint  ON transactions(fingerprint);
CREATE INDEX IF NOT EXISTS idx_tx_category     ON transactions(category);
CREATE INDEX IF NOT EXISTS idx_tx_group        ON transactions(transfer_group);
CREATE INDEX IF NOT EXISTS idx_tx_order        ON transactions(account_id, import_id, source_seq);

CREATE TABLE IF NOT EXISTS dedup_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id     INTEGER REFERENCES imports(id),
    fingerprint   TEXT,
    kept_tx_id    TEXT,
    reason        TEXT,
    op_date       TEXT,
    amount        REAL,
    purpose       TEXT,
    existing_ref  TEXT,
    created_at    TEXT
);

CREATE TABLE IF NOT EXISTS quarantine (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id  INTEGER REFERENCES imports(id),
    raw_line   TEXT,
    reason     TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS transfer_candidates (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    out_tx     TEXT NOT NULL,
    in_tx      TEXT NOT NULL,
    score      REAL,
    reasons    TEXT,
    fee_diff   REAL,
    status     TEXT DEFAULT 'candidate',
    created_at TEXT,
    UNIQUE(out_tx, in_tx)
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    mode       TEXT,
    model      TEXT,
    endpoint   TEXT,
    sent       TEXT,
    received   TEXT,
    ok         INTEGER,
    error      TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS review_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_key TEXT,
    category    TEXT,
    rule_added  INTEGER DEFAULT 0,
    payload     TEXT,
    created_at  TEXT
);

CREATE TABLE IF NOT EXISTS llm_suggestions (
    cluster_key TEXT PRIMARY KEY,
    category    TEXT,
    confidence  REAL,
    model       TEXT,
    created_at  TEXT
);

-- Итоги, которые банк сам печатает в шапке выписки. Нужны для сверки:
-- сошлась ли наша сумма операций с суммой банка.
CREATE TABLE IF NOT EXISTS statement_totals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id     INTEGER REFERENCES imports(id),
    account_id    TEXT,
    account_number TEXT,
    holder        TEXT,
    currency      TEXT,
    period_start  TEXT,
    period_end    TEXT,
    opening       REAL,
    closing       REAL,
    income_total  REAL,
    expense_total REAL,
    cards         TEXT,
    created_at    TEXT
);

-- Файлы, которые не попали в отчёт, и почему. Чтобы «тихо не пропадало».
CREATE TABLE IF NOT EXISTS import_skipped (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path   TEXT,
    reason      TEXT,
    created_at  TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def sync_accounts(conn: sqlite3.Connection, settings) -> None:
    """Переносим счета из accounts.toml в БД (источник правды — конфиг)."""
    for account in settings.accounts.values():
        conn.execute(
            """
            INSERT INTO accounts (id, bank, name, kind, currency, opening_balance, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                bank=excluded.bank, name=excluded.name, kind=excluded.kind,
                currency=excluded.currency, opening_balance=excluded.opening_balance,
                note=excluded.note
            """,
            (account.id, account.bank, account.name, account.kind, account.currency,
             account.opening_balance, account.note),
        )
    conn.commit()


def account_map(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row["id"]: row for row in conn.execute("SELECT * FROM accounts")}


def row_to_dict(row: sqlite3.Row | None) -> dict:
    return dict(row) if row is not None else {}
