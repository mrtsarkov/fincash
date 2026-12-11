"""Единая модель транзакции: во что превращается любая строка выписки."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ParsedRow:
    """Строка выписки после разбора, ещё до дедупликации."""

    account_id: str
    op_date: str                      # ISO: 2026-10-14
    amount: float                     # знаковая: +поступление, -списание
    currency: str = "RUB"
    op_ts: str = ""                   # ISO datetime, если в выписке есть время
    value_date: str = ""              # дата проводки / обработки
    purpose: str = ""                 # назначение платежа / описание
    counterparty: str = ""
    counterparty_inn: str = ""
    mcc: str = ""
    bank_category: str = ""
    balance_after: float | None = None
    card_mask: str = ""
    doc_number: str = ""
    raw_line: str = ""
    seq: int = 0                       # порядок строки внутри файла выписки

    def as_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "op_date": self.op_date,
            "amount": self.amount,
            "currency": self.currency,
            "op_ts": self.op_ts,
            "value_date": self.value_date,
            "purpose": self.purpose,
            "counterparty": self.counterparty,
            "counterparty_inn": self.counterparty_inn,
            "mcc": self.mcc,
            "bank_category": self.bank_category,
            "balance_after": self.balance_after,
            "card_mask": self.card_mask,
            "doc_number": self.doc_number,
            "raw_line": self.raw_line,
        }


@dataclass
class ParseOutcome:
    """Результат разбора одного файла: строки + всё, что не удалось понять."""

    rows: list[ParsedRow] = field(default_factory=list)
    quarantine: list[tuple[str, str]] = field(default_factory=list)  # (строка, причина)
    note: str = ""
    # Реквизиты, найденные в самой выписке (для профилей с account_from_file):
    account_hint: str = ""            # номер счёта из выписки
    holder: str = ""                  # владелец счёта по данным банка
    currency: str = ""
    period_start: str = ""
    period_end: str = ""
    totals: dict = field(default_factory=dict)   # входящий/исходящий остаток, поступления, списания
    cards: list[str] = field(default_factory=list)
