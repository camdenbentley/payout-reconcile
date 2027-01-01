"""Shared types and strict parsing for money, dates and CSV exports."""
from __future__ import annotations

import csv
import io
import re
import zipfile
from functools import lru_cache
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ZERO = Decimal("0.00")
MAX_BYTES = 100 * 1024 * 1024


class InputError(ValueError):
    """An input file or option cannot be used."""


def header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower().lstrip("\ufeff"))


def token(value: str) -> str:
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def money(value: str, where: str = "amount") -> Decimal:
    s = value.strip().replace("\u2212", "-").replace("\u00a0", "").replace(" ", "")
    negative_parens = s.startswith("(") and s.endswith(")")
    if negative_parens:
        s = s[1:-1]
    s = re.sub(r"^(?:USD|EUR|GBP|CAD|AUD)\s*", "", s, flags=re.I)
    sign = ""
    if s[:1] in ("+", "-") and s:
        sign, s = s[0], s[1:]
    s = re.sub(r"^[$€£]", "", s)
    if s[:1] in ("+", "-") and s:
        if sign:
            raise InputError(f"{where}: invalid amount {value!r}")
        sign, s = s[0], s[1:]
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,3})?", s):
        raise InputError(f"{where}: invalid amount {value!r}; expected a decimal such as -1234.56")
    try:
        d = Decimal(sign + s.replace(",", ""))
    except InvalidOperation as exc:
        raise InputError(f"{where}: invalid amount {value!r}") from exc
    if abs(d) > Decimal("1000000000000"):
        raise InputError(f"{where}: amount is too large")
    if negative_parens:
        if sign:
            raise InputError(f"{where}: invalid amount {value!r}")
        d = -d
    return d


def fmt(d: Optional[Decimal]) -> str:
    if d is None:
        return ""
    if d == 0:
        d = abs(d)
    text = format(d, "f")
    if "." not in text:
        return text + ".00"
    whole, frac = text.split(".")
    return whole + "." + frac.ljust(2, "0")


def currency(value: str, where: str, default: Optional[str] = None) -> str:
    c = (value.strip() or default or "").upper()
    if not re.fullmatch(r"[A-Z]{3}", c):
        if not c:
            raise InputError(f"{where}: missing currency; include a Currency column or use --default-currency")
        raise InputError(f"{where}: invalid currency {value!r}")
    return c


def parse_date(value: str, where: str = "date", date_format: Optional[str] = None) -> date:
    s = value.strip()
    try:
        if date_format:
            return datetime.strptime(s, date_format).date()
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:$|[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z| ?[+-]\d{2}:?\d{2})?$)", s)
        if m:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            rest = s[11:]
            if rest:
                cleaned = rest.replace("Z", "+00:00").replace(" ", "")
                if re.search(r"[+-]\d{4}$", cleaned):
                    cleaned = cleaned[:-2] + ":" + cleaned[-2:]
                datetime.fromisoformat(s[:10] + "T" + cleaned)
            return d
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", s):
            return datetime.strptime(s, "%m/%d/%Y").date()
    except InputError:
        raise
    except ValueError as exc:
        raise InputError(f"{where}: invalid date {value!r}") from exc
    raise InputError(f"{where}: invalid date {value!r}; use YYYY-MM-DD or specify --date-format")


def optional_date(value: str, where: str, date_format: Optional[str] = None) -> Optional[date]:
    return parse_date(value, where, date_format) if value.strip() else None


@lru_cache(maxsize=16384)
def _add_business_days(start: date, days: int, closed: frozenset) -> date:
    current = start
    remaining = days
    while remaining > 0:
        current += timedelta(days=1)
        if current.weekday() < 5 and current not in closed:
            remaining -= 1
    return current


def add_business_days(start: date, days: int, holidays: Iterable[date] = ()) -> date:
    closed = holidays if isinstance(holidays, frozenset) else frozenset(holidays)
    return _add_business_days(start, days, closed)


def business_days_since(start: date, end: date, holidays: Iterable[date] = ()) -> int:
    closed = set(holidays)
    count = 0
    current = start
    while current < end:
        current += timedelta(days=1)
        if current.weekday() < 5 and current not in closed:
            count += 1
    return count


def identifier(value: str) -> str:
    s = value.strip()
    if s.startswith("'"):
        s = s[1:]
    if re.fullmatch(r'="([^"]*)"', s):
        s = s[2:-1]
    if re.fullmatch(r"\d+(?:\.\d+)?[eE]\+?\d+", s):
        raise InputError(f"identifier {value!r} is in scientific notation and may have lost digits; re-export it as text")
    return s


@dataclass
class Row:
    values: Dict[str, str]
    where: str
    source: str = ""

    def get(self, col: Optional[str]) -> str:
        if not col:
            return ""
        return self.values.get(col, "").strip()


@dataclass
class Table:
    source: str
    columns: List[str]
    rows: List[Row]

    def find(self, *aliases: str) -> Optional[str]:
        for alias in aliases:
            h = header(alias)
            if h in self.columns:
                return h
        return None

    def require(self, *aliases: str) -> str:
        found = self.find(*aliases)
        if found is None:
            raise InputError(f"{self.source}: missing column {aliases[0]!r}")
        return found


@dataclass
class Issue:
    severity: str
    code: str
    reference: str
    message: str
    currency: str = ""
    amount: Optional[Decimal] = None


@dataclass
class Options:
    as_of: date = field(default_factory=date.today)
    default_currency: Optional[str] = None
    bank_days: int = 5
    early_days: int = 0
    order_days: int = 3
    pending_days: int = 10
    tolerance: Decimal = ZERO
    order_tolerance: Decimal = ZERO
    holidays: Tuple[date, ...] = ()
    bank_pattern: Optional[str] = None
    bank_currency: Optional[str] = None
    order_prefix: str = ""
    order_suffix: str = ""
    date_format: Optional[str] = None
    encoding: str = "utf-8-sig"
    keep_duplicates: bool = False
    combine: bool = True
    max_combine: int = 3
    bank_map: Dict[str, str] = field(default_factory=dict)
    link_retries: bool = False


def _decode(data: bytes, encoding: str, source: str) -> str:
    if len(data) > MAX_BYTES:
        raise InputError(f"{source}: file exceeds 100 MiB")
    try:
        return data.decode(encoding)
    except (UnicodeError, LookupError) as exc:
        raise InputError(f"{source}: cannot decode as {encoding}; use --encoding to choose another encoding") from exc


def _files(path: str, encoding: str) -> List[Tuple[str, str]]:
    p = Path(path)
    try:
        if p.stat().st_size > MAX_BYTES:
            raise InputError(f"{path}: file exceeds 100 MiB")
        data = p.read_bytes()
    except OSError as exc:
        raise InputError(f"{path}: {exc.strerror or exc}") from exc
    if data[:4] == b"PK\x03\x04" or p.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                members = [
                    m for m in z.infolist()
                    if not m.is_dir()
                    and m.filename.lower().endswith((".csv", ".tsv", ".txt"))
                    and not m.filename.startswith("__MACOSX/")
                    and not Path(m.filename).name.startswith("._")
                ]
                if not members:
                    raise InputError(f"{path}: ZIP archive contains no CSV files")
                if sum(m.file_size for m in members) > MAX_BYTES:
                    raise InputError(f"{path}: uncompressed ZIP contents exceed 100 MiB")
                return [(f"{path}!{m.filename}", _decode(z.read(m), encoding, f"{path}!{m.filename}")) for m in members]
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
            raise InputError(f"{path}: cannot read ZIP archive: {exc}") from exc
    return [(str(path), _decode(data, encoding, str(path)))]


def read_tables(paths: Sequence[str], expected: Sequence[str], encoding: str = "utf-8-sig",
                required_groups: Sequence[Sequence[str]] = ()) -> List[Table]:
    tables: List[Table] = []
    for path in paths:
        for source, text in _files(str(path), encoding):
            text = text.lstrip("\ufeff")
            if not text.strip():
                raise InputError(f"{source}: file is empty")
            chosen = None
            lines = text.splitlines(keepends=True)
            # Some banks put an account summary above the actual header.
            for i, line in enumerate(lines[:20]):
                for delimiter in (",", ";", "\t"):
                    try:
                        cells = next(csv.reader([line], delimiter=delimiter))
                    except (csv.Error, StopIteration):
                        continue
                    cols = [header(c.strip()) for c in cells]
                    score = sum(1 for e in {header(x) for x in expected} if e in cols)
                    matches = all(any(header(a) in cols for a in group) for group in required_groups)
                    if matches and score >= 2:
                        candidate = (score, i, delimiter)
                        if chosen is None or score > chosen[0]:
                            chosen = candidate
                if chosen is not None:
                    break
            if chosen is None:
                names = ", ".join(group[0] for group in required_groups) or ", ".join(expected)
                raise InputError(f"{source}: could not find a CSV header containing {names}")
            _, start, delimiter = chosen
            reader = csv.reader(io.StringIO("".join(lines[start:]), newline=""), delimiter=delimiter, strict=True)
            rows: List[Row] = []
            try:
                raw = next(reader)
                columns = [header(c.strip()) for c in raw]
                nonempty = [c for c in columns if c]
                if len(nonempty) != len(set(nonempty)):
                    dup = sorted({c for c in nonempty if nonempty.count(c) > 1})
                    raise InputError(f"{source}: duplicate column names: {', '.join(dup)}")
                for cells in reader:
                    if not cells or all(not c.strip() for c in cells):
                        continue
                    where = f"{source}:{reader.line_num + start}"
                    if len(cells) > len(columns) and any(c.strip() for c in cells[len(columns):]):
                        raise InputError(f"{where}: row has more fields than the header")
                    values = {c: (cells[j] if j < len(cells) else "") for j, c in enumerate(columns) if c}
                    rows.append(Row(values, where, source))
            except csv.Error as exc:
                raise InputError(f"{source}: malformed CSV near line {reader.line_num + start}: {exc}") from exc
            tables.append(Table(source, [c for c in columns if c], rows))
    return tables
