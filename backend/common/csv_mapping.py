"""Turn an arbitrary bank or broker CSV into NestFeather's ledger CSV by column mapping (#12332).

The mapped file is then read by the existing importer
(:mod:`backend.common.ledger_csv`), so its validation, duplicate detection and
dry-run preview apply unchanged. A row that cannot be converted is reported
with its line in the uploaded file and left out; nothing is guessed.

- Dates are read with an explicit ``strptime`` format (default ``%d/%m/%Y``,
  the UK order); an ambiguous format is never auto-detected.
- Money is read with :class:`~decimal.Decimal`, in pounds. Either one signed
  ``amount`` column (positive = money in) or separate ``debit``/``credit``
  columns. ``invert`` flips the sign for statements that show spending as
  positive (credit cards).
- With ``ticker`` and ``units`` mapped a row is a trade (``BUY``/``SELL``,
  from the ``type`` column through ``type_map``, else from the sign of the
  amount); otherwise it is a ``DEPOSIT`` or ``WITHDRAWAL``.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.common.csv_safety import escape_cell
from backend.common.ledger_csv import COLUMNS, EXTRA_COLUMN, MAX_ROWS, LedgerCsvError

_TRADE_TYPES = {"BUY", "SELL"}


class ColumnMapping(BaseModel):
    """Which source column feeds which ledger field. Columns are matched by header text."""

    model_config = ConfigDict(extra="forbid")

    date: str
    date_format: str = "%d/%m/%Y"
    amount: Optional[str] = None
    debit: Optional[str] = None
    credit: Optional[str] = None
    invert: bool = False
    description: Optional[str] = None
    type: Optional[str] = None
    type_map: Dict[str, str] = Field(default_factory=dict)
    ticker: Optional[str] = None
    units: Optional[str] = None
    price: Optional[str] = None
    fees: Optional[str] = None
    external_id: Optional[str] = None

    @model_validator(mode="after")
    def _money_source(self) -> "ColumnMapping":
        if self.amount and (self.debit or self.credit):
            raise ValueError("Map either amount or debit/credit, not both")
        if not self.amount and not (self.debit or self.credit):
            raise ValueError("Map an amount column, or debit and/or credit columns")
        if self.ticker and not self.units:
            raise ValueError("A ticker column needs a units column")
        return self


@dataclass
class RowProblem:
    line: int
    message: str


def detect_headers(data: bytes) -> List[str]:
    """The header cells of ``data``, for the mapping screen."""
    return _read(data)[0]


def _read(data: bytes) -> Tuple[List[str], List[Tuple[int, List[str]]]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise LedgerCsvError("The file is not UTF-8 text; save it as CSV UTF-8") from None
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    records: List[Tuple[int, List[str]]] = []
    start = 1
    try:
        for cells in reader:
            if any(c.strip() for c in cells):
                records.append((start, cells))
                if len(records) > MAX_ROWS + 1:
                    raise LedgerCsvError(f"At most {MAX_ROWS} rows can be imported at once")
            start = reader.line_num + 1
    except csv.Error as exc:
        raise LedgerCsvError(f"Not a readable CSV file (line {start}): {exc}") from None
    if not records:
        raise LedgerCsvError("The file is empty")
    return [h.strip() for h in records[0][1]], records[1:]


def _money(text: str) -> Optional[Decimal]:
    """``text`` as a Decimal, tolerating £, thousands commas and (negative) brackets; ``None`` if blank."""
    cleaned = text.strip().replace("£", "").replace(",", "").replace(" ", "")
    if not cleaned:
        return None
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        raise ValueError(f"'{text.strip()}' is not a number") from None
    if not value.is_finite():
        raise ValueError(f"'{text.strip()}' is not a number")
    return -value if negative else value


def _signed_amount(mapping: ColumnMapping, get: Any) -> Decimal:
    if mapping.amount:
        value = _money(get(mapping.amount))
    else:
        credit = _money(get(mapping.credit)) if mapping.credit else None
        debit = _money(get(mapping.debit)) if mapping.debit else None
        if credit is not None and debit is not None and credit and debit:
            raise ValueError("Both debit and credit are filled in")
        if credit:
            value = abs(credit)
        elif debit:
            value = -abs(debit)
        else:
            # A real 0.00 posting is kept; only two blank cells mean no amount.
            value = Decimal(0) if credit is not None or debit is not None else None
    if value is None:
        raise ValueError("No amount")
    return -value if mapping.invert else value


def _row_type(mapping: ColumnMapping, get: Any, has_trade: bool, amount: Decimal) -> str:
    if mapping.type:
        raw = get(mapping.type).strip()
        mapped = {k.strip().casefold(): v.strip().upper() for k, v in mapping.type_map.items()}
        tx_type = mapped.get(raw.casefold(), raw.upper())
        if not tx_type:
            raise ValueError("No transaction type")
        return tx_type
    if has_trade:
        return "BUY" if amount < 0 else "SELL"
    return "DEPOSIT" if amount > 0 else "WITHDRAWAL"


def _convert_row(mapping: ColumnMapping, get: Any) -> Dict[str, str]:
    try:
        day = datetime.strptime(get(mapping.date).strip(), mapping.date_format).date()
    except ValueError:
        raise ValueError(f"'{get(mapping.date).strip()}' is not a date in the format {mapping.date_format}") from None
    amount = _signed_amount(mapping, get)
    has_trade = bool(mapping.ticker and get(mapping.ticker).strip())
    tx_type = _row_type(mapping, get, has_trade, amount)
    out: Dict[str, str] = {"date": day.isoformat(), "type": tx_type}
    if mapping.description:
        out["reason"] = escape_cell(get(mapping.description).strip())
    if mapping.external_id and get(mapping.external_id).strip():
        out["external_id"] = escape_cell(get(mapping.external_id).strip())
    if tx_type in _TRADE_TYPES:
        units = _money(get(mapping.units)) if mapping.units else None
        if not has_trade or not units:
            raise ValueError(f"{tx_type} needs a ticker and units")
        out["ticker"] = escape_cell(get(mapping.ticker).strip())
        out["units"] = format(abs(units), "f")
        price = _money(get(mapping.price)) if mapping.price else None
        if price is not None:
            out["price_gbp"] = format(abs(price), "f")
        else:
            out["amount_gbp"] = format(abs(amount), "f")
        fees = _money(get(mapping.fees)) if mapping.fees else None
        if fees:
            out["fees"] = format(abs(fees), "f")
    else:
        out["amount_gbp"] = format(abs(amount), "f")
    return out


def apply_mapping(data: bytes, mapping: ColumnMapping) -> Tuple[bytes, List[RowProblem]]:
    """``data`` as ledger CSV bytes, plus the source rows that could not be converted."""
    header, records = _read(data)
    for column in (
        mapping.date, mapping.amount, mapping.debit, mapping.credit, mapping.description, mapping.type,
        mapping.ticker, mapping.units, mapping.price, mapping.fees, mapping.external_id,
    ):  # fmt: skip
        if column and column not in header:
            raise LedgerCsvError(f"Column '{column}' is not in the file; columns are: {', '.join(header)}")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(list(COLUMNS) + [EXTRA_COLUMN])
    problems: List[RowProblem] = []
    for line, cells in records:
        row: Mapping[str, str] = dict(zip(header, cells))

        def get(name: Optional[str], _row: Mapping[str, str] = row) -> str:
            return _row.get(name or "", "")

        try:
            converted = _convert_row(mapping, get)
        except ValueError as exc:
            problems.append(RowProblem(line, str(exc)))
            continue
        writer.writerow([converted.get(c, "") for c in COLUMNS] + [""])
    return out.getvalue().encode("utf-8"), problems
