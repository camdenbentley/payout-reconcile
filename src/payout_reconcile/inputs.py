"""Load Shopify Payments, payout, order and bank exports."""
from __future__ import annotations

import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .core import (
    ZERO, InputError, Issue, Options, Row, Table, currency, identifier, money,
    optional_date, parse_date, read_tables, token,
)


@dataclass
class Transaction:
    day: date
    kind: str
    order: str
    status: str
    payout_day: Optional[date]
    payout_id: str
    amount: Decimal
    fee: Decimal
    net: Decimal
    currency: str
    where: str
    present_amount: Optional[Decimal] = None
    present_currency: str = ""
    entity: str = ""
    raw: Tuple[Tuple[str, str], ...] = ()


@dataclass
class Summary:
    day: date
    status: str
    total: Decimal
    currency: str
    reference: str
    payout_id: str
    where: str
    entity: str = ""
    raw: Tuple[Tuple[str, str], ...] = ()


@dataclass
class Order:
    name: str
    key: str
    day: date
    status: str
    currency: str
    total: Decimal
    refunded: Optional[Decimal]
    payment: str
    where: str
    source: str = ""


@dataclass
class BankEntry:
    id: str
    day: date
    amount: Decimal
    currency: str
    description: str
    reference: str
    where: str


def status_group(status: str) -> str:
    s = token(status)
    if s in ("paid", "deposited", "withdrawn", "sent", "completed", "success", "succeeded"):
        return "sent"
    if s in ("in_transit", "processing"):
        return "sent"
    if s in ("pending", "available"):
        return "pending"
    if s in ("scheduled", "upcoming"):
        return "scheduled"
    if s in ("failed", "canceled", "cancelled"):
        return "failed"
    return "unknown"


def order_key(name: str, opts: Options) -> str:
    s = name.strip()
    if s.startswith("#"):
        s = s[1:]
    if opts.order_prefix:
        prefix = opts.order_prefix
        if s.lower().startswith(prefix.lower()):
            s = s[len(prefix):]
    if opts.order_suffix:
        suffix = opts.order_suffix
        if s.lower().endswith(suffix.lower()):
            s = s[:-len(suffix)]
    return s.strip().casefold()


def _amount(row: Row, col: Optional[str], default: Optional[Decimal] = None) -> Decimal:
    value = row.get(col)
    if not value:
        if default is not None:
            return default
        raise InputError(f"{row.where}: missing {col or 'amount'}")
    return money(value, f"{row.where} {col}")


def _raw(row: Row) -> Tuple[Tuple[str, str], ...]:
    return tuple(sorted((k, v.strip()) for k, v in row.values.items()))


def merge_exports(groups: List[List[Any]], opts: Options, issues: List[Issue], label: str,
                  signature) -> List[Any]:
    """Keep legitimate duplicates within a file; remove overlap between files.

    For each signature the merged data contains the largest number of copies
    found in any one file.
    """
    result: List[Any] = []
    maximum: Counter = Counter()
    removed = 0
    for group in groups:
        counts: Counter = Counter()
        for item in group:
            key = signature(item)
            counts[key] += 1
            if opts.keep_duplicates or counts[key] > maximum[key]:
                result.append(item)
            else:
                removed += 1
        for key, count in counts.items():
            maximum[key] = max(maximum[key], count)
    if removed:
        issues.append(Issue("info", "overlap_removed", label,
                            f"Removed {removed} identical {label} across overlapping exports; use --keep-duplicates to retain them."))
    return result


def load_transactions(paths: Sequence[str], opts: Options, issues: List[Issue]) -> List[Transaction]:
    tables = read_tables(paths, ["Transaction Date", "Type", "Amount", "Payout Status", "Payout Date"],
                         opts.encoding, [["Transaction Date"], ["Type"], ["Amount"]])
    groups = []
    for t in tables:
        c = {
            "day": t.require("Transaction Date"),
            "kind": t.require("Type"),
            "order": t.find("Order", "Order Name"),
            "status": t.require("Payout Status"),
            "pday": t.find("Payout Date"),
            "pid": t.find("Payout ID"),
            "amount": t.require("Amount"),
            "fee": t.find("Fee"),
            "net": t.find("Net"),
            "currency": t.find("Currency"),
            "present": t.find("Presentment Amount"),
            "pcurr": t.find("Presentment Currency"),
            "entity": t.find("Business Entity ID"),
        }
        group = []
        for r in t.rows:
            try:
                amount = _amount(r, c["amount"])
                fee = _amount(r, c["fee"], ZERO)
                net = _amount(r, c["net"], amount - fee)
                cur = currency(r.get(c["currency"]), r.where, opts.default_currency)
                pa = r.get(c["present"])
                pc = r.get(c["pcurr"])
                if bool(pa) != bool(pc):
                    raise InputError(f"{r.where}: Presentment Amount and Presentment Currency must both be present or both empty")
                kind = token(r.get(c["kind"]))
                status = token(r.get(c["status"]))
                if not kind or not status:
                    raise InputError(f"{r.where}: Type and Payout Status cannot be empty")
                group.append(Transaction(
                    day=parse_date(r.get(c["day"]), r.where, opts.date_format),
                    kind=kind, order=identifier(r.get(c["order"])), status=status,
                    payout_day=optional_date(r.get(c["pday"]), r.where, opts.date_format),
                    payout_id=identifier(r.get(c["pid"])),
                    amount=amount, fee=fee, net=net, currency=cur, where=r.where,
                    present_amount=money(pa, r.where) if pa else None,
                    present_currency=currency(pc, r.where) if pc else "",
                    entity=identifier(r.get(c["entity"])), raw=_raw(r),
                ))
            except InputError as exc:
                if str(exc).startswith(r.where):
                    raise
                raise InputError(f"{r.where}: {exc}") from exc
        groups.append(group)

    def sig(t: Transaction):
        # Exclude export-specific extras so a single-payout export can overlap an all-transactions export.
        return (t.day, t.kind, t.order, t.status, t.payout_day, t.payout_id, t.amount,
                t.fee, t.net, t.currency, t.present_amount, t.present_currency, t.entity, t.raw)

    # Use full rows when exports share columns. If column sets differ, compare the normalized shared fields.
    column_sets = {tuple(sorted(t.columns)) for t in tables}
    if len(column_sets) > 1:
        common = set(tables[0].columns)
        for t in tables[1:]:
            common.intersection_update(t.columns)

        def sig(t: Transaction):  # type: ignore[misc]
            return (t.day, t.kind, t.order, t.status, t.payout_day, t.payout_id, t.amount,
                    t.fee, t.net, t.currency, t.present_amount, t.present_currency, t.entity,
                    tuple((k, v) for k, v in t.raw if k in common))

    return merge_exports(groups, opts, issues, "transactions", sig)


def load_summaries(paths: Sequence[str], opts: Options, issues: List[Issue]) -> List[Summary]:
    tables = read_tables(paths, ["Payout Date", "Status", "Total", "Charges", "Bank Reference"],
                         opts.encoding, [["Payout Date"], ["Status"], ["Total"]])
    groups = []
    for t in tables:
        day, status, total = t.require("Payout Date"), t.require("Status"), t.require("Total")
        cur, ref, pid = t.find("Currency"), t.find("Bank Reference"), t.find("Payout ID")
        entity = t.find("Business Entity ID")
        group = []
        for r in t.rows:
            try:
                st = token(r.get(status))
                if not st:
                    raise InputError(f"{r.where}: Status cannot be empty")
                group.append(Summary(
                    parse_date(r.get(day), r.where, opts.date_format), st, _amount(r, total),
                    currency(r.get(cur), r.where, opts.default_currency),
                    identifier(r.get(ref)), identifier(r.get(pid)), r.where,
                    identifier(r.get(entity)), _raw(r),
                ))
            except InputError as exc:
                if str(exc).startswith(r.where):
                    raise
                raise InputError(f"{r.where}: {exc}") from exc
        groups.append(group)
    return merge_exports(groups, opts, issues, "payout summaries",
                         lambda s: (s.day, s.status, s.total, s.currency, s.reference, s.payout_id, s.entity,
                                    tuple((k, v) for k, v in s.raw if k in ("retriedinpayoutid", "retryof") and v)))


def load_orders(paths: Sequence[str], opts: Options, issues: List[Issue]) -> List[Order]:
    tables = read_tables(paths, ["Name", "Order Name", "Total", "Financial Status", "Created at"],
                         opts.encoding, [["Name", "Order Name", "Order"], ["Total"]])
    result: "OrderedDict[str, Order]" = OrderedDict()
    duplicates = 0
    for t in tables:
        name = t.require("Name", "Order Name", "Order")
        cols = {
            "created": t.find("Created at", "Date"),
            "paid": t.find("Paid at"),
            "status": t.find("Financial Status"),
            "currency": t.find("Currency"),
            "total": t.require("Total"),
            "refund": t.find("Refunded Amount"),
            "payment": t.find("Payment Method", "Payment Gateway"),
        }
        if not cols["created"] and not cols["paid"]:
            raise InputError(f"{t.source}: missing column 'Created at'")
        grouped: "OrderedDict[str, List[Row]]" = OrderedDict()
        for r in t.rows:
            n = r.get(name)
            if not n:
                raise InputError(f"{r.where}: missing order name")
            key = order_key(n, opts)
            if not key:
                raise InputError(f"{r.where}: order name is empty after removing prefix or suffix")
            grouped.setdefault(key, []).append(r)
        for key, rows in grouped.items():
            where = rows[0].where

            def get(k: str) -> str:
                values = [r.get(cols[k]) for r in rows if r.get(cols[k])]
                if not values:
                    return ""
                normalized = set()
                for v in values:
                    if k in ("total", "refund"):
                        normalized.add(money(v, where))
                    elif k in ("created", "paid"):
                        normalized.add(v)
                    else:
                        normalized.add(v.casefold())
                if len(normalized) > 1:
                    raise InputError(f"{where}: order {rows[0].get(name)} has conflicting {cols[k]} values")
                return values[0]

            day_value = get("paid") or get("created")
            status = token(get("status"))
            order = Order(
                name=rows[0].get(name), key=key,
                day=parse_date(day_value, where, opts.date_format),
                status=status,
                currency=currency(get("currency"), where, opts.default_currency),
                total=money(get("total"), where) if get("total") else _amount(rows[0], cols["total"]),
                refunded=abs(money(get("refund"), where)) if get("refund") else (ZERO if cols["refund"] else None),
                payment=get("payment"), where=where, source=t.source,
            )
            if key in result:
                old = result[key]
                fields = ("day", "status", "currency", "total", "refunded", "payment")
                if old.source != t.source and not opts.keep_duplicates and all(getattr(old, f) == getattr(order, f) for f in fields):
                    duplicates += 1
                    continue
                raise InputError(f"{where}: duplicate or conflicting order {order.name}; first seen at {old.where}")
            result[key] = order
    if duplicates:
        issues.append(Issue("info", "overlap_removed", "orders",
                            f"Removed {duplicates} identical orders across overlapping exports."))
    return list(result.values())


BANK_ALIASES = {
    "date": ["Date", "Posting Date", "Posted Date", "Transaction Date", "Booking Date", "Value Date"],
    "amount": ["Amount", "Transaction Amount"],
    "credit": ["Credit", "Credits", "Deposit", "Deposits", "Money In"],
    "debit": ["Debit", "Debits", "Withdrawal", "Withdrawals", "Money Out"],
    "description": ["Description", "Name", "Memo", "Details", "Payee", "Transaction Description"],
    "reference": ["Reference", "Reference Number", "Bank Reference", "Transaction ID"],
    "currency": ["Currency", "Currency Code"],
}


def load_bank(paths: Sequence[str], opts: Options, known_currencies: Sequence[str]) -> List[BankEntry]:
    aliases = {k: ([opts.bank_map[k]] if k in opts.bank_map else list(v)) for k, v in BANK_ALIASES.items()}
    tables = read_tables(paths, [a for v in aliases.values() for a in v], opts.encoding,
                         [aliases["date"], aliases["amount"] + aliases["credit"] + aliases["debit"]])
    result: List[BankEntry] = []
    for t in tables:
        c = {k: t.find(*v) for k, v in aliases.items()}
        for k, v in opts.bank_map.items():
            if not c.get(k):
                raise InputError(f"{t.source}: mapped bank column {v!r} was not found")
        for r in t.rows:
            if c["amount"]:
                amount = _amount(r, c["amount"])
            else:
                credit = _amount(r, c["credit"], ZERO)
                debit = _amount(r, c["debit"], ZERO)
                if not r.get(c["credit"]) and not r.get(c["debit"]):
                    raise InputError(f"{r.where}: missing credit and debit amounts")
                if credit and debit:
                    raise InputError(f"{r.where}: both credit and debit are nonzero")
                amount = credit - abs(debit)
            cur = r.get(c["currency"])
            fallback = opts.bank_currency
            if not cur and not fallback:
                unique = sorted(set(known_currencies))
                if len(unique) == 1:
                    fallback = unique[0]
                elif opts.default_currency:
                    fallback = opts.default_currency
                else:
                    raise InputError(f"{r.where}: bank currency is unknown; use --bank-currency")
            result.append(BankEntry(
                id=f"bank-{len(result) + 1}",
                day=parse_date(r.get(c["date"]), r.where, opts.date_format),
                amount=amount, currency=currency(cur, r.where, fallback),
                description=r.get(c["description"]), reference=r.get(c["reference"]),
                where=r.where,
            ))
    return result
