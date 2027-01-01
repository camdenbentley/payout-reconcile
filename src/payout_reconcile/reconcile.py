"""Three-way reconciliation between orders, Shopify Payments and bank activity."""
from __future__ import annotations

import itertools
import re
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .core import InputError, Issue, Options, ZERO, add_business_days, business_days_since, currency, fmt
from .retries import link_retries, load_retry_links, summary_retry_links
from .inputs import (
    BankEntry, Order, Summary, Transaction, load_bank, load_orders, load_summaries,
    load_transactions, order_key, status_group,
)

CATEGORIES = {
    "charge": "charges",
    "capture": "charges",
    "refund": "refunds",
    "refund_failure": "refund_failures",
    "chargeback": "chargebacks",
    "dispute": "chargebacks",
    "chargeback_won": "chargeback_reversals",
    "dispute_won": "chargeback_reversals",
    "reserved_funds": "reserves",
    "reserve": "reserves",
    "bill_payment": "bills",
    "bill_refund": "bills",
    "marketplace_sales_tax": "marketplace_tax",
    "adjustment": "adjustments",
    "fraud_protect_adjustment": "adjustments",
    "shop_cash_credit": "adjustments",
    "shop_cash": "adjustments",
    "fee": "adjustments",
    "shipping_label": "adjustments",
    "advance": "adjustments",
}
BREAKDOWN = [
    "charges", "refunds", "refund_failures", "chargebacks", "chargeback_reversals",
    "reserves", "bills", "marketplace_tax", "adjustments", "fees",
]


def total(values: Iterable[Decimal]) -> Decimal:
    return sum(values, ZERO)


def breakdown(transactions: Iterable[Transaction]) -> Dict[str, Decimal]:
    b = {k: ZERO for k in BREAKDOWN}
    b["net"] = ZERO
    b["rounding_difference"] = ZERO
    for t in transactions:
        b[CATEGORIES.get(t.kind, "adjustments")] += t.amount
        b["fees"] -= t.fee
        b["net"] += t.net
        b["rounding_difference"] += t.net - (t.amount - t.fee)
    return b


@dataclass
class Payout:
    id: str
    day: Optional[date]
    currency: str
    status: str
    amount: Decimal
    entity: str = ""
    transactions: List[Transaction] = field(default_factory=list)
    summary_total: Optional[Decimal] = None
    reference: str = ""
    bank_status: str = "not_checked"
    bank_ids: List[str] = field(default_factory=list)
    bank_day: Optional[date] = None
    match_method: str = ""
    has_breakdown: bool = True
    shopify_id: str = ""
    carried: Decimal = ZERO
    retry_ids: List[str] = field(default_factory=list)
    carried_transactions: List[Transaction] = field(default_factory=list)
    carried_complete: bool = True
    total_issue: Optional[Issue] = field(default=None, repr=False)
    missing_issue: Optional[Issue] = field(default=None, repr=False)
    summary_where: str = ""


def _group_transactions(transactions: List[Transaction], issues: List[Issue]) -> List[Payout]:
    groups: "OrderedDict[Tuple, List[Transaction]]" = OrderedDict()
    unknown_types: Counter = Counter()
    seen: Dict[Tuple, str] = {}
    for i, t in enumerate(transactions):
        ref = t.payout_id or t.where
        if t.amount - t.fee != t.net:
            issues.append(Issue("error", "transaction_imbalance", t.where,
                                f"Amount {fmt(t.amount)} minus fee {fmt(t.fee)} does not equal net {fmt(t.net)}.",
                                t.currency, t.net - (t.amount - t.fee)))
        if t.kind not in CATEGORIES:
            unknown_types[t.kind] += 1
        if (t.kind in ("refund", "chargeback", "dispute") and t.amount > 0) or (t.kind in ("charge", "capture") and t.amount < 0):
            issues.append(Issue("warning", "unexpected_sign", t.where,
                                f"{t.kind} has an unusual amount sign ({fmt(t.amount)}); the exported sign was preserved.",
                                t.currency, t.amount))
        sg = status_group(t.status)
        if sg == "unknown":
            issues.append(Issue("warning", "unknown_status", t.where, f"Unknown payout status {t.status!r}."))
        if t.payout_id:
            key = ("id", t.entity, t.payout_id, t.currency)
        elif sg in ("pending", "scheduled") or t.payout_day is None:
            key = ("unassigned",)
        else:
            key = ("date", t.entity, t.payout_day, t.currency, sg)
        if key != ("unassigned",):
            groups.setdefault(key, []).append(t)
        signature = (t.day, t.kind, t.order, t.status, t.payout_id, t.payout_day,
                     t.amount, t.fee, t.net, t.currency, t.present_amount, t.present_currency, t.entity)
        if signature in seen:
            issues.append(Issue("info", "identical_transaction", t.where,
                                f"Identical to {seen[signature]}; both were retained because they may be separate transactions.",
                                t.currency, t.net))
        else:
            seen[signature] = t.where

    id_currencies: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    payouts: List[Payout] = []
    for idx, (key, items) in enumerate(groups.items(), 1):
        first = items[0]
        if first.payout_id:
            id_currencies[(first.entity, first.payout_id)].add(first.currency)
        days = sorted({t.payout_day for t in items if t.payout_day is not None})
        groups_status = {status_group(t.status) for t in items}
        if len(days) > 1 or any(t.payout_day is None for t in items) and days:
            issues.append(Issue("error", "inconsistent_payout_date", first.payout_id,
                                "Transactions in the same payout have different or missing payout dates.", first.currency))
        if len(groups_status) > 1:
            issues.append(Issue("error", "inconsistent_payout_status", first.payout_id,
                                "Transactions in the same payout have conflicting statuses: " +
                                ", ".join(sorted({t.status for t in items})), first.currency))
        payouts.append(Payout(
            id=first.payout_id or f"date-{first.payout_day.isoformat() if first.payout_day else 'unknown'}-{first.currency}-{idx}",
            day=days[0] if days else None, currency=first.currency,
            status=first.status, amount=total(t.net for t in items), entity=first.entity,
            transactions=list(items), shopify_id=first.payout_id,
        ))
    for (entity, pid), curs in id_currencies.items():
        if len(curs) > 1:
            issues.append(Issue("error", "mixed_payout_currency", pid,
                                "Payout contains multiple currencies: " + ", ".join(sorted(curs)) + "."))
    for kind, count in sorted(unknown_types.items()):
        issues.append(Issue("warning", "unknown_transaction_type", kind,
                            f"{count} transaction(s) of unfamiliar type were included under adjustments."))
    return payouts


def _attach(p: Payout, s: Summary, issues: List[Issue]) -> None:
    p.summary_total = s.total
    p.reference = s.reference
    p.summary_where = s.where
    if p.amount != s.total:
        p.total_issue = Issue("error", "payout_total_mismatch", p.id,
                            f"Transaction net {fmt(p.amount)} differs from payout summary {fmt(s.total)} ({s.where}).",
                            p.currency, s.total - p.amount)
        issues.append(p.total_issue)
    if p.day != s.day:
        issues.append(Issue("error", "payout_date_mismatch", p.id,
                            f"Transaction payout date {p.day} differs from summary date {s.day}.", p.currency))
    if status_group(p.status) != status_group(s.status):
        issues.append(Issue("error", "payout_status_mismatch", p.id,
                            f"Transaction status {p.status!r} differs from summary status {s.status!r}.", p.currency))
        p.status = s.status


def _summary_payout(s: Summary, idx: int) -> Payout:
    return Payout(
        id=s.payout_id or f"summary-{s.day.isoformat()}-{idx}",
        day=s.day, currency=s.currency, status=s.status, amount=s.total,
        entity=s.entity, summary_total=s.total, reference=s.reference,
        has_breakdown=False, shopify_id=s.payout_id,
    )


def _merge_summaries(payouts: List[Payout], summaries: List[Summary], issues: List[Issue]) -> List[Payout]:
    remaining_p = list(range(len(payouts)))
    remaining_s = list(range(len(summaries)))
    removed: Set[int] = set()
    added: List[Payout] = []

    def pair(pi: int, si: int) -> None:
        _attach(payouts[pi], summaries[si], issues)
        remaining_p.remove(pi)
        remaining_s.remove(si)

    for si in list(remaining_s):
        s = summaries[si]
        if s.payout_id:
            candidates = [pi for pi in remaining_p if payouts[pi].shopify_id == s.payout_id
                          and payouts[pi].currency == s.currency and payouts[pi].entity == s.entity]
            if candidates:
                pair(candidates[0], si)

    def compatible(p: Payout, s: Summary) -> bool:
        return (p.day == s.day and p.currency == s.currency and p.entity == s.entity
                and not (p.shopify_id and s.payout_id and p.shopify_id != s.payout_id))

    # Exact totals first disambiguate several payouts sent on the same day.
    for exact in (True, False):
        for si in list(remaining_s):
            s = summaries[si]
            candidates = [pi for pi in remaining_p if compatible(payouts[pi], s)
                          and (not exact or payouts[pi].amount == s.total)]
            if not candidates:
                continue
            if not exact:
                # A date-only transaction group can represent several summary payouts.
                aggregate = False
                for pi in candidates:
                    p = payouts[pi]
                    same = [j for j in remaining_s if compatible(p, summaries[j])]
                    if not p.shopify_id and len(same) > 1:
                        aggregate = True
                        actual = total(summaries[j].total for j in same)
                        if actual != p.amount:
                            issues.append(Issue("error", "payout_total_mismatch", p.id,
                                                f"Transaction net {fmt(p.amount)} differs from combined payout summaries {fmt(actual)}.",
                                                p.currency, actual - p.amount))
                        issues.append(Issue("info", "payout_split_by_summary", p.id,
                                            "Transactions had no payout IDs; individual payouts were taken from the summary. No per-payout journal entries are available."))
                        removed.add(pi)
                        remaining_p.remove(pi)
                        for j in same:
                            added.append(_summary_payout(summaries[j], j + 1))
                            remaining_s.remove(j)
                        break
                if aggregate:
                    if si not in remaining_s:
                        continue
                    candidates = [pi for pi in remaining_p if compatible(payouts[pi], s)]
                    if not candidates:
                        continue
            candidates.sort(key=lambda pi: (status_group(payouts[pi].status) != status_group(s.status),
                                            abs(payouts[pi].amount - s.total), pi))
            pair(candidates[0], si)

    for pi in remaining_p:
        p = payouts[pi]
        sev = "warning" if status_group(p.status) in ("pending", "scheduled") else "error"
        issues.append(Issue(sev, "missing_payout_summary", p.id,
                            "No matching row in the payout summary export.", p.currency, p.amount))
    for si in remaining_s:
        p = _summary_payout(summaries[si], si + 1)
        added.append(p)
        p.summary_where = summaries[si].where
        p.missing_issue = Issue("error", "missing_payout_transactions", p.id,
                            f"Payout summary row {summaries[si].where} has no matching transactions.",
                            p.currency, p.amount)
        issues.append(p.missing_issue)
    result = [p for i, p in enumerate(payouts) if i not in removed] + added

    # Make report identifiers unique even for conflicting currencies or repeated summary rows.
    used: Set[str] = set()
    for p in result:
        original = p.id
        if p.id in used:
            n = 2
            while f"{original}:{n}" in used:
                n += 1
            p.id = f"{original}:{n}"
        used.add(p.id)
    return result


def _references(p: Payout, b: BankEntry) -> bool:
    text = f"{b.reference} {b.description}".casefold()
    for value in (p.reference, p.shopify_id):
        v = value.strip().casefold()
        if len(v) < 4:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(v) + r"(?![a-z0-9])", text):
            return True
    return False


def _in_window(p: Payout, b: BankEntry, opts: Options) -> bool:
    if p.day is None or p.currency != b.currency:
        return False
    return p.day - timedelta(days=opts.early_days) <= b.day <= add_business_days(p.day, opts.bank_days, opts.holidays)


def maximum_matching(edges: Dict[int, List[int]]) -> Dict[int, int]:
    """Maximum-cardinality bipartite matching; returns left -> right."""
    owner: Dict[int, int] = {}
    assigned: Dict[int, int] = {}

    # Iterative augmenting-path search avoids recursion limits on large statements.
    for start in sorted(edges):
        queue = [start]
        visited_left = {start}
        parent: Dict[int, int] = {}
        found: Optional[int] = None
        head = 0
        while head < len(queue) and found is None:
            left = queue[head]
            head += 1
            for right in edges[left]:
                if right in parent:
                    continue
                parent[right] = left
                if right not in owner:
                    found = right
                    break
                nxt = owner[right]
                if nxt not in visited_left:
                    visited_left.add(nxt)
                    queue.append(nxt)
        previous_owner: List[Tuple[int, int]] = []
        while found is not None:
            left = parent[found]
            previous = assigned.get(left)
            previous_owner.append((found, left))
            found = previous
        for right, left in previous_owner:
            owner[right] = left
            assigned[left] = right
    return assigned


def _match_bank(payouts: List[Payout], bank: List[BankEntry], opts: Options,
                issues: List[Issue]) -> Dict[str, dict]:
    bank_results: Dict[str, dict] = {}
    pattern = re.compile(opts.bank_pattern, re.I) if opts.bank_pattern else None
    active: List[int] = []
    for bi, b in enumerate(bank):
        bank_results[b.id] = {"id": b.id, "date": b.day, "currency": b.currency,
                              "amount": b.amount, "description": b.description,
                              "status": "unmatched", "payouts": [], "source": b.where}
        if b.day > opts.as_of:
            bank_results[b.id]["status"] = "after_as_of"
        elif pattern and not pattern.search(f"{b.description} {b.reference}"):
            bank_results[b.id]["status"] = "ignored"
        elif b.amount == 0:
            bank_results[b.id]["status"] = "ignored"
        else:
            active.append(bi)

    eligible: List[int] = []
    for pi, p in enumerate(payouts):
        sg = status_group(p.status)
        if sg == "failed":
            p.bank_status = "failed"
            issues.append(Issue("error", "failed_payout", p.id,
                                f"Payout is {p.status}; check Shopify for a retry.", p.currency, p.amount))
        elif p.amount == 0:
            p.bank_status = "zero"
        elif sg == "pending":
            p.bank_status = "pending"
        elif sg == "scheduled":
            p.bank_status = "scheduled"
        elif p.day is None:
            p.bank_status = "missing"
            issues.append(Issue("error", "missing_payout_date", p.id, "Payout has no date.", p.currency, p.amount))
        elif p.day > opts.as_of:
            p.bank_status = "scheduled"
        elif sg == "unknown":
            p.bank_status = "unknown"
        else:
            eligible.append(pi)

    used_p: Set[int] = set()
    used_b: Set[int] = set()

    def record(pis: Sequence[int], bi: int, method: str) -> None:
        b = bank[bi]
        for pi in pis:
            p = payouts[pi]
            used_p.add(pi)
            p.bank_status = "matched"
            p.bank_ids = [b.id]
            p.bank_day = b.day
            p.match_method = method
        used_b.add(bi)
        bank_results[b.id]["status"] = "matched"
        bank_results[b.id]["payouts"] = [payouts[pi].id for pi in pis]
        difference = b.amount - total(payouts[pi].amount for pi in pis)
        if difference:
            issues.append(Issue("warning", "bank_amount_difference", ",".join(payouts[pi].id for pi in pis),
                                f"Bank entry {b.id} differs within the allowed tolerance.", b.currency, difference))

    # Index payout identifiers so bank descriptions can be resolved without
    # comparing every deposit with every payout.
    reference_index: Dict[str, List[Tuple[int, str]]] = defaultdict(list)
    for pi in eligible:
        p = payouts[pi]
        for value in set((p.reference, p.shopify_id)):
            v = value.strip().casefold()
            if len(v) >= 4:
                words = re.findall(r"[a-z0-9]+", v)
                reference_index[words[0] if words else ""].append((pi, v))
    bank_refs: Dict[int, Set[int]] = {}
    for bi in active:
        b = bank[bi]
        text = f"{b.reference} {b.description}".casefold()
        found_refs: Set[int] = set()
        keys = set(re.findall(r"[a-z0-9]+", text))
        keys.add("")
        for key in keys:
            for pi, v in reference_index.get(key, ()):
                if v in text and re.search(r"(?<![a-z0-9])" + re.escape(v) + r"(?![a-z0-9])", text):
                    found_refs.add(pi)
        bank_refs[bi] = found_refs

    def run_pass(method: str) -> None:
        edges: Dict[int, List[int]] = {}
        for pi in eligible:
            if pi in used_p:
                continue
            p = payouts[pi]
            candidates = []
            for bi in active:
                if bi in used_b:
                    continue
                b = bank[bi]
                if not _in_window(p, b, opts):
                    continue
                diff = abs(p.amount - b.amount)
                if method == "reference":
                    ok = pi in bank_refs[bi] and (diff == 0 or diff <= opts.tolerance)
                elif method == "exact":
                    ok = diff == 0
                else:
                    ok = opts.tolerance > 0 and diff <= opts.tolerance
                # Do not assign a deposit carrying another payout's explicit reference.
                if ok and method != "reference":
                    refs = bank_refs[bi]
                    conflicting = bool(refs) and pi not in refs
                    if conflicting:
                        ok = False
                if ok:
                    candidates.append(bi)
            candidates.sort(key=lambda bi: (abs((bank[bi].day - p.day).days), bi))  # type: ignore[operator]
            if candidates:
                edges[pi] = candidates
        matched = maximum_matching(edges)
        for pi, bi in sorted(matched.items()):
            record([pi], bi, method)

        # Report connected components that permit more than one interpretation.
        seen_p: Set[int] = set()
        reverse: Dict[int, List[int]] = defaultdict(list)
        for pi, values in edges.items():
            for bi in values:
                reverse[bi].append(pi)
        for pi in sorted(matched):
            if pi in seen_p:
                continue
            cp: Set[int] = set()
            cb: Set[int] = set()
            stack = [pi]
            while stack:
                current = stack.pop()
                if current in cp:
                    continue
                cp.add(current)
                seen_p.add(current)
                for bi in edges.get(current, []):
                    cb.add(bi)
                    stack.extend(other for other in reverse[bi] if other not in cp)
            edges_count = sum(len(edges[k]) for k in cp)
            match_count = sum(1 for k in cp if k in matched)
            if edges_count > match_count:
                ids = [payouts[k].id for k in sorted(cp)]
                issues.append(Issue("warning", "ambiguous_bank_match", ",".join(ids),
                                    "Multiple bank matches are possible; review " +
                                    ", ".join(bank[k].id for k in sorted(cb)) + ".",
                                    payouts[pi].currency))
                for k in cp:
                    if k in matched:
                        payouts[k].match_method += " (ambiguous)"

    run_pass("reference")
    run_pass("exact")

    if opts.combine:
        truncated = False
        for bi in active:
            if bi in used_b:
                continue
            b = bank[bi]
            candidates = [
                pi for pi in eligible if pi not in used_p and _in_window(payouts[pi], b, opts)
                and (payouts[pi].amount > 0) == (b.amount > 0)
            ]
            candidates = [
                pi for pi in candidates
                if not bank_refs[bi] or pi in bank_refs[bi]
            ]
            if len(candidates) < 2:
                continue
            # Bound the combinatorial search for unusually busy days.
            budget = 50000
            solutions: List[Tuple[int, ...]] = []
            stop = False
            for size in range(2, min(opts.max_combine, len(candidates)) + 1):
                for combo in itertools.combinations(candidates, size):
                    budget -= 1
                    if budget < 0:
                        stop = True
                        break
                    if total(payouts[pi].amount for pi in combo) == b.amount:
                        solutions.append(combo)
                        if len(solutions) > 1:
                            stop = True
                            break
                if stop:
                    break
            if budget < 0:
                truncated = True
                continue
            if len(solutions) == 1:
                combo = solutions[0]
                # If another unmatched deposit could use the same combination, flag ambiguity.
                rivals = [
                    other for other in active if other != bi and other not in used_b
                    and bank[other].amount == b.amount
                    and all(_in_window(payouts[pi], bank[other], opts) for pi in combo)
                ]
                record(combo, bi, "combined (ambiguous)" if rivals else "combined")
                if rivals:
                    issues.append(Issue("warning", "ambiguous_bank_match",
                                        ",".join(payouts[pi].id for pi in combo),
                                        f"Combined payouts could also match " + ", ".join(bank[k].id for k in rivals) + ".",
                                        b.currency))
            elif len(solutions) > 1:
                issues.append(Issue("warning", "ambiguous_combined_deposit", b.id,
                                    "More than one combination of payouts equals this bank entry; no automatic match was made.",
                                    b.currency, b.amount))
        if truncated:
            issues.append(Issue("warning", "combined_search_limited", "bank",
                                "Some combined-payout searches exceeded the search limit; split the input into shorter periods."))

    if opts.tolerance > 0:
        run_pass("tolerance")

    for pi in eligible:
        if pi in used_p:
            continue
        p = payouts[pi]
        assert p.day is not None
        deadline = add_business_days(p.day, opts.bank_days, opts.holidays)
        near = []
        for bi in active:
            if bi in used_b:
                continue
            b = bank[bi]
            if b.currency == p.currency and abs((b.day - p.day).days) <= 14:
                if b.amount == p.amount or _references(p, b):
                    near.append(f"{b.id} on {b.day.isoformat()} for {fmt(b.amount)} {b.currency}")
        hint = (" Possible bank entries: " + "; ".join(near[:3]) + ".") if near else ""
        if opts.as_of <= deadline:
            p.bank_status = "in_transit"
            issues.append(Issue("info", "payout_in_transit", p.id,
                                f"No bank match yet; allow until {deadline.isoformat()}.{hint}", p.currency, p.amount))
        else:
            p.bank_status = "missing"
            issues.append(Issue("error", "missing_bank_deposit", p.id,
                                f"No bank match by {deadline.isoformat()}.{hint}", p.currency, p.amount))

    for bi in active:
        if bi not in used_b:
            b = bank[bi]
            severity = "warning" if pattern else "info"
            issues.append(Issue(severity, "unmatched_bank_entry", b.id,
                                f"Bank entry on {b.day.isoformat()} ({b.description or 'no description'}) was not matched to a payout.",
                                b.currency, b.amount))
    return bank_results


def _payment_methods(payment: str) -> List[str]:
    return [re.sub(r"[\s]+", "_", p.strip().lower()) for p in re.split(r"\s*\+\s*|\s*,\s*|\s*;\s*", payment) if p.strip()]


def _is_shopify(method: str) -> bool:
    return method in ("shopify_payments", "shopify payments", "shopify")


def _order_values(order: Order, items: List[Transaction]) -> Tuple[Optional[Decimal], str]:
    """Return comparable values in the order currency."""
    if all(t.currency == order.currency for t in items):
        return total(t.amount for t in items), "payout"
    values = []
    for t in items:
        if t.currency == order.currency:
            values.append(t.amount)
        elif t.present_amount is not None and t.present_currency == order.currency:
            value = t.present_amount
            # Presentment amounts may be exported as magnitudes.
            if t.amount < 0:
                value = -abs(value)
            elif t.amount > 0:
                value = abs(value)
            values.append(value)
        else:
            return None, "unavailable"
    return total(values), "presentment"


def _reconcile_orders(orders: List[Order], transactions: List[Transaction], opts: Options,
                      issues: List[Issue]) -> List[dict]:
    linked: Dict[str, List[Transaction]] = defaultdict(list)
    for t in transactions:
        if t.order and t.kind in ("charge", "capture", "refund", "refund_failure", "chargeback", "dispute", "chargeback_won", "dispute_won"):
            linked[order_key(t.order, opts)].append(t)
    result = []
    known = {o.key for o in orders}
    paid_states = {"paid", "partially_refunded", "refunded"}
    unpaid_states = {"pending", "authorized", "voided", "expired"}

    for o in orders:
        items = linked.get(o.key, [])
        if o.day > opts.as_of:
            issues.append(Issue("warning", "order_after_as_of", o.name,
                                f"Order date {o.day.isoformat()} is after the as-of date.", o.currency))
        charges = [t for t in items if t.kind in ("charge", "capture")]
        refunds = [t for t in items if t.kind in ("refund", "refund_failure")]
        charged, basis = _order_values(o, charges)
        refund_signed, _ = _order_values(o, refunds)
        refunded = -refund_signed if refund_signed is not None else None
        methods = _payment_methods(o.payment)
        shopify = any(_is_shopify(m) for m in methods)
        mixed = bool(shopify and any(not _is_shopify(m) for m in methods))
        other = bool(methods and not shopify)
        state = "matched"
        diff = charged - o.total if charged is not None else None

        def issue(sev: str, code: str, message: str, amount: Optional[Decimal] = None) -> None:
            nonlocal state
            issues.append(Issue(sev, code, o.name, message, o.currency, amount))
            if sev == "error":
                state = "discrepancy"
            elif sev == "warning" and state != "discrepancy":
                state = "review"

        if other and not items:
            state = "other_gateway"
        elif not items and (o.status in unpaid_states or o.total == 0):
            state = "not_applicable"
        elif not items and not methods and not o.status:
            issue("warning", "missing_order_payment", "No Shopify Payments transaction was found for this order.", -o.total)
        elif not items:
            if not methods:
                # Without a payment method, avoid presenting another gateway as a definite error.
                if not o.payment:
                    issue("warning", "missing_order_payment",
                          "No Shopify Payments transaction was found; the order has no payment method.", -o.total)
            elif opts.as_of <= add_business_days(o.day, opts.order_days, opts.holidays):
                state = "pending"
                issues.append(Issue("info", "order_payment_pending", o.name,
                                    "No Shopify Payments transaction yet; the order is within the grace period.",
                                    o.currency, -o.total))
            else:
                issue("error", "missing_order_payment",
                      "No Shopify Payments transaction was found for this order.", -o.total)
        elif charged is None or refunded is None:
            issue("warning", "order_currency_mismatch",
                  "Cannot compare order and payments because their currencies differ and no matching presentment amount is available.")
        else:
            if other:
                issue("warning", "unexpected_order_gateway",
                      f"Order payment method is {o.payment!r}, but Shopify Payments transactions exist.")
            if o.status in unpaid_states:
                if charged != 0:
                    issue("warning", "payment_for_unpaid_order",
                          f"Order status is {o.status}, but {fmt(charged)} was charged.", charged)
            elif o.status == "partially_paid":
                if charged > o.total + opts.order_tolerance:
                    issue("error", "order_charge_mismatch",
                          f"Charged {fmt(charged)}, which exceeds order total {fmt(o.total)}.", diff)
                elif state == "matched":
                    state = "partial"
            elif not charges and refunds:
                issue("warning", "order_charge_missing",
                      "Refund or dispute activity exists, but the original charge is not in the transaction export.", -o.total)
            elif mixed:
                if charged > o.total + opts.order_tolerance:
                    issue("error", "order_charge_mismatch",
                          f"Charged {fmt(charged)}, which exceeds mixed-payment order total {fmt(o.total)}.", diff)
                elif state == "matched":
                    state = "mixed"
            elif abs(charged - o.total) > opts.order_tolerance:
                code = "possible_duplicate_charge" if len(charges) > 1 and charged > o.total else "order_charge_mismatch"
                issue("error", code,
                      f"Charged {fmt(charged)} across {len(charges)} charge(s); order total is {fmt(o.total)}.", diff)

            if o.refunded is not None and refunded is not None:
                rd = refunded - o.refunded
                if mixed:
                    if refunded > o.refunded + opts.order_tolerance:
                        issue("error", "order_refund_mismatch",
                              f"Shopify Payments refunds {fmt(refunded)} exceed order refunds {fmt(o.refunded)}.", rd)
                elif abs(rd) > opts.order_tolerance:
                    issue("error", "order_refund_mismatch",
                          f"Net Shopify Payments refunds are {fmt(refunded)}; order records {fmt(o.refunded)}.", rd)
            if len(charges) > 1 and state == "matched":
                issues.append(Issue("info", "multiple_charges", o.name,
                                    f"{len(charges)} charges together equal the order total; treated as partial captures.",
                                    o.currency, charged))

        result.append({
            "order": o.name, "date": o.day, "currency": o.currency, "payment_method": o.payment,
            "total": o.total, "charged": charged, "difference": diff,
            "order_refunded": o.refunded, "payment_refunded": refunded,
            "status": state, "comparison": basis,
        })

    for key, items in linked.items():
        if key not in known:
            by_currency: Dict[str, List[Transaction]] = defaultdict(list)
            for t in items:
                by_currency[t.currency].append(t)
            for cur, group in by_currency.items():
                issues.append(Issue("warning", "transaction_order_not_found", group[0].order,
                                    f"{len(group)} payment transaction(s) refer to an order absent from the order export; it may belong to an earlier period.",
                                    cur, total(t.amount for t in group)))
    return result


ACCOUNTS = {
    "charges": "Shopify Sales Clearing",
    "refunds": "Sales Refunds",
    "refund_failures": "Sales Refunds",
    "chargebacks": "Chargebacks",
    "chargeback_reversals": "Chargebacks",
    "reserves": "Shopify Reserves",
    "bills": "Shopify Bills",
    "marketplace_tax": "Marketplace Sales Tax",
    "adjustments": "Shopify Adjustments",
    "fees": "Payment Processing Fees",
    "rounding_difference": "Reconciliation Differences",
}


def make_journal(payouts: List[Payout]) -> List[dict]:
    rows: List[dict] = []
    for p in payouts:
        if status_group(p.status) != "sent" or not p.has_breakdown or p.day is None:
            continue

        def add(account: str, signed: Decimal) -> None:
            if signed:
                rows.append({
                    "journal_id": f"shopify-{p.id}", "date": p.day, "currency": p.currency,
                    "account": account, "debit": signed if signed > 0 else ZERO,
                    "credit": -signed if signed < 0 else ZERO,
                    "bank_status": p.bank_status,
                })

        if not p.carried_complete:
            continue
        b = breakdown(p.transactions + p.carried_transactions)
        add("Bank", p.amount)
        amounts: "OrderedDict[str, Decimal]" = OrderedDict()
        for key in BREAKDOWN + ["rounding_difference"]:
            account = ACCOUNTS[key]
            amounts[account] = amounts.get(account, ZERO) + b[key]
        for account, value in amounts.items():
            add(account, -value)
    return rows


def apply_retries(payouts: List[Payout], linked: Dict[int, Tuple[int, str]], issues: List[Issue]) -> None:
    """Carry failed payout amounts and transaction details into later payouts."""
    if not linked:
        return
    incoming: Dict[int, List[int]] = defaultdict(list)
    for fi, (ri, _) in sorted(linked.items()):
        incoming[ri].append(fi)

    totals: Dict[int, Tuple[Decimal, List[Transaction], bool]] = {}

    def resolve(start: int) -> None:
        stack = [(start, False)]
        while stack:
            i, ready = stack.pop()
            if i in totals:
                continue
            if not ready:
                stack.append((i, True))
                stack.extend((j, False) for j in incoming.get(i, []) if j not in totals)
                continue
            p = payouts[i]
            carried = ZERO
            carried_tx: List[Transaction] = []
            complete = True
            for j in incoming.get(i, []):
                a, ts, c = totals[j]
                carried += a
                carried_tx.extend(ts)
                complete = complete and c
            if incoming.get(i):
                p.carried = carried
                p.retry_ids = [payouts[j].id for j in incoming[i]]
                p.carried_transactions = carried_tx
                p.carried_complete = complete
                if p.has_breakdown:
                    p.amount += carried
                    if p.summary_total is not None:
                        old = p.total_issue
                        replacement = None
                        if p.amount != p.summary_total:
                            replacement = Issue(
                                "error", "payout_total_mismatch", p.id,
                                f"Transaction net {fmt(p.amount - carried)} plus retried payouts {fmt(carried)} "
                                f"differs from payout summary {fmt(p.summary_total)} ({p.summary_where}).",
                                p.currency, p.summary_total - p.amount)
                        if old is not None:
                            idx = next(k for k, item in enumerate(issues) if item is old)
                            issues.pop(idx)
                            if replacement is not None:
                                issues.insert(idx, replacement)
                        elif replacement is not None:
                            issues.append(replacement)
                        p.total_issue = replacement
                else:
                    # Summary-only retry: its summary is already the amount sent to the bank.
                    if p.missing_issue is not None:
                        idx = next(k for k, item in enumerate(issues) if item is p.missing_issue)
                        issues.pop(idx)
                    if p.amount != carried:
                        issues.append(Issue(
                            "error", "payout_total_mismatch", p.id,
                            f"Retried payouts total {fmt(carried)} differs from payout summary {fmt(p.amount)} ({p.summary_where}).",
                            p.currency, p.amount - carried))
                    elif p.carried_complete:
                        p.has_breakdown = True
                    if p.carried_complete and p.amount != carried:
                        p.carried_complete = False
            totals[i] = (p.amount, list(p.transactions) + list(carried_tx),
                         p.has_breakdown and p.carried_complete)

    for i in sorted(incoming):
        resolve(i)


def report_retries(payouts: List[Payout], linked: Dict[int, Tuple[int, str]], opts: Options,
                   issues: List[Issue], bank_checked: bool) -> List[dict]:
    if not linked:
        return []
    rows = []
    for fi, (ri, method) in sorted(linked.items()):
        f, r = payouts[fi], payouts[ri]
        end = ri
        chain = [r.id]
        while end in linked:
            end = linked[end][0]
            chain.append(payouts[end].id)
        final = payouts[end]
        sg = status_group(final.status)
        future = final.day is not None and final.day > opts.as_of
        if future:
            state, severity = "after_as_of", "warning"
        elif sg == "failed":
            state, severity = "failed", "error"
        elif sg in ("pending", "scheduled"):
            state, severity = sg, "warning"
        elif sg != "sent":
            state, severity = "unknown", "error"
        elif not bank_checked:
            state, severity = "sent", "info"
        elif final.bank_status == "matched":
            state, severity = "matched", "info"
        elif final.bank_status == "zero":
            state, severity = "offset", "warning"
        else:
            state, severity = final.bank_status, "warning"

        amount = f.amount
        rows.append({
            "failed_payout": f.id, "retry_payout": r.id, "final_payout": final.id,
            "failed_date": f.day, "retry_date": r.day, "currency": f.currency,
            "amount": amount, "method": method, "status": state,
            "bank_ids": list(final.bank_ids),
        })
        path = " -> ".join([f.id] + chain)
        issues[:] = [
            item for item in issues
            if not (item.code == "failed_payout" and item.reference == f.id and item.currency == f.currency)
        ]
        if not future:
            f.bank_status = "retried"
        detail = {
            "after_as_of": "the retry is later than the as-of date",
            "failed": "the final payout also failed",
            "sent": "the final payout was sent; no bank statement was checked",
            "matched": "the final payout matched the bank",
            "offset": "the final payout is zero; review how the amounts offset each other",
        }.get(state, f"the final payout bank status is {state}")
        issues.append(Issue(severity, "payout_retried", f.id,
                            f"Failed payout carried forward: {path} ({method}); {detail}.",
                            f.currency, amount))
    return rows


def reconcile_files(transactions: Sequence[str], payouts: Sequence[str] = (),
                    orders: Sequence[str] = (), bank: Optional[Sequence[str]] = None,
                    options: Optional[Options] = None,
                    retries: Sequence[str] = ()) -> dict:
    """Load local exports and return a reconciliation report with Decimal and date values."""
    opts = options or Options()
    if isinstance(transactions, str):
        transactions = [transactions]
    if isinstance(payouts, str):
        payouts = [payouts]
    if isinstance(orders, str):
        orders = [orders]
    if isinstance(bank, str):
        bank = [bank]
    if isinstance(retries, str):
        retries = [retries]
    for name in ("bank_days", "early_days", "order_days", "pending_days"):
        value = getattr(opts, name)
        if value < 0 or value > 366:
            raise InputError(f"{name} must be between 0 and 366")
    if not 2 <= opts.max_combine <= 5:
        raise InputError("max_combine must be between 2 and 5")
    if opts.tolerance < 0 or opts.order_tolerance < 0:
        raise InputError("tolerances cannot be negative")
    if opts.default_currency:
        currency(opts.default_currency, "--default-currency")
    if opts.bank_currency:
        currency(opts.bank_currency, "--bank-currency")
    if opts.bank_pattern:
        try:
            re.compile(opts.bank_pattern)
        except re.error as exc:
            raise InputError(f"invalid bank pattern: {exc}") from exc
    if not transactions:
        raise InputError("at least one transaction file is required")

    issues: List[Issue] = []
    tx = load_transactions(transactions, opts, issues)
    summaries = load_summaries(payouts, opts, issues) if payouts else []
    order_list = load_orders(orders, opts, issues) if orders else []
    groups = _group_transactions(tx, issues)
    if payouts:
        groups = _merge_summaries(groups, summaries, issues)
    else:
        used: Set[str] = set()
        for p in groups:
            original = p.id
            n = 2
            while p.id in used:
                p.id = f"{original}:{n}"
                n += 1
            used.add(p.id)
    groups.sort(key=lambda p: (p.day or date.max, p.currency, p.id))

    retry_links = load_retry_links(retries, opts)
    for s in summaries:
        retry_links.extend(summary_retry_links(s))
    linked = link_retries(groups, retry_links, opts, issues) if retry_links or opts.link_retries else {}
    apply_retries(groups, linked, issues)

    pending = [t for t in tx if not t.payout_id and (status_group(t.status) in ("pending", "scheduled") or t.payout_day is None)]
    for t in tx:
        if t.day > opts.as_of:
            issues.append(Issue("warning", "transaction_after_as_of", t.where,
                                "Transaction date is after the as-of date; it remains included.", t.currency, t.net))
    for t in pending:
        age = (opts.as_of - t.day).days
        if age > opts.pending_days:
            issues.append(Issue("warning", "aged_pending_transaction", t.order or t.where,
                                f"Transaction from {t.day.isoformat()} has had no payout for {age} days.",
                                t.currency, t.net))

    bank_entries: List[BankEntry] = []
    bank_results: Dict[str, dict] = {}
    if bank is not None and len(bank) > 0:
        known = [p.currency for p in groups] or [t.currency for t in tx]
        bank_entries = load_bank(bank, opts, known)
        bank_results = _match_bank(groups, bank_entries, opts, issues)
    else:
        for p in groups:
            if status_group(p.status) == "failed":
                issues.append(Issue("error", "failed_payout", p.id,
                                    f"Payout is {p.status}; check Shopify for a retry.", p.currency, p.amount))

    retry_rows = report_retries(groups, linked, opts, issues, bool(bank))
    for p in groups:
        if p.retry_ids and not p.carried_complete and status_group(p.status) == "sent":
            issues.append(Issue("warning", "retry_journal_unavailable", p.id,
                                "Some failed payouts included in this retry have no transaction details; no journal entry was created.",
                                p.currency, p.amount))

    order_results = _reconcile_orders(order_list, tx, opts, issues) if orders else []

    currencies: Dict[str, dict] = {}
    all_currencies = sorted(set([t.currency for t in tx] + [p.currency for p in groups] + [b.currency for b in bank_entries]))
    monthly: Dict[Tuple[str, str], List[Transaction]] = defaultdict(list)
    for t in tx:
        monthly[(t.day.strftime("%Y-%m"), t.currency)].append(t)
    for cur in all_currencies:
        items = [t for t in tx if t.currency == cur]
        b = breakdown(items)
        by_status: Dict[str, Decimal] = {}
        for t in items:
            sg = status_group(t.status)
            by_status[sg] = by_status.get(sg, ZERO) + t.net
        relevant = [p for p in groups if p.currency == cur]
        bank_states: Dict[str, Decimal] = {}
        for p in relevant:
            bank_states[p.bank_status] = bank_states.get(p.bank_status, ZERO) + p.amount
        currencies[cur] = {
            **b,
            "transaction_status": by_status,
            "payout_bank_status": bank_states,
            "matched_bank_amount": total(
                e.amount for e in bank_entries if e.currency == cur and bank_results.get(e.id, {}).get("status") == "matched"
            ),
        }

    payout_rows = []
    for p in groups:
        if p.day and p.day > opts.as_of:
            continue_date = None
        else:
            continue_date = add_business_days(p.day, opts.bank_days, opts.holidays) if p.day else None
        payout_rows.append({
            "id": p.id, "date": p.day, "currency": p.currency, "status": p.status,
            "amount": p.amount, "summary_total": p.summary_total,
            "transactions": len(p.transactions), "reference": p.reference,
            "bank_status": p.bank_status, "bank_ids": p.bank_ids, "bank_date": p.bank_day,
            "match_method": p.match_method, "bank_deadline": continue_date,
            "entity": p.entity,
        })

    rank = {"error": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda i: rank[i.severity])
    counts = {s: sum(1 for i in issues if i.severity == s) for s in rank}
    report = {
        "as_of": opts.as_of,
        "counts": {"transactions": len(tx), "payouts": len(groups),
                   "orders": len(order_list), "bank_entries": len(bank_entries), **counts},
        "currencies": currencies,
        "monthly": [{"month": m, "currency": c, **breakdown(items)} for (m, c), items in sorted(monthly.items())],
        "payouts": payout_rows,
        "orders": order_results,
        "bank": list(bank_results.values()),
        "issues": [asdict(i) for i in issues],
        "journal": make_journal(groups),
    }
    if linked or opts.link_retries or retries:
        report["retries"] = retry_rows
    return report
