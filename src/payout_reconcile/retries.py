"""Link failed payouts to the later payouts that carried their funds."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core import InputError, Issue, Options, ZERO, currency, fmt, identifier, read_tables
from .inputs import Summary, status_group


def summary_retry_links(s: Summary) -> List[Tuple[str, str, str, str, str]]:
    """Read optional retry columns from a payout summary: (failed, retry, currency, entity, where)."""
    raw = dict(s.raw)
    links = []
    forward = identifier(raw.get("retriedinpayoutid", ""))
    backward = raw.get("retryof", "").strip()
    if (forward or backward) and not s.payout_id:
        raise InputError(f"{s.where}: retry columns require a Payout ID")
    if forward:
        links.append((s.payout_id, forward, s.currency, s.entity, s.where))
    if backward:
        for part in backward.split(";"):
            value = identifier(part)
            if not value:
                raise InputError(f"{s.where}: Retry Of contains an empty payout ID")
            links.append((value, s.payout_id, s.currency, s.entity, s.where))
    return links


def load_retry_links(paths: Sequence[str], opts: Options) -> List[Tuple[str, str, str, str, str]]:
    if not paths:
        return []
    tables = read_tables(paths, ["Failed Payout ID", "Retry Payout ID", "Currency"], opts.encoding,
                         [["Failed Payout ID"], ["Retry Payout ID"]])
    links = []
    for t in tables:
        failed, retry = t.require("Failed Payout ID"), t.require("Retry Payout ID")
        cur, entity = t.find("Currency"), t.find("Business Entity ID")
        for r in t.rows:
            a, b = identifier(r.get(failed)), identifier(r.get(retry))
            if not a or not b:
                raise InputError(f"{r.where}: Failed Payout ID and Retry Payout ID are required")
            c = currency(r.get(cur), r.where) if r.get(cur) else ""
            links.append((a, b, c, identifier(r.get(entity)), r.where))
    return links


def link_retries(payouts: List[Any], links: List[Tuple[str, str, str, str, str]],
                 opts: Options, issues: List[Issue]) -> Dict[int, Tuple[int, str]]:
    """Return mapping of payout index to (retry index, method), before bank matching."""
    def resolve(pid: str, cur: str, entity: str, where: str) -> int:
        candidates = [
            i for i, p in enumerate(payouts)
            if p.shopify_id == pid and (not cur or p.currency == cur) and (not entity or p.entity == entity)
        ]
        if not candidates:
            raise InputError(f"{where}: retry link refers to payout {pid!r}, which was not found"
                             + (f" in {cur}" if cur else ""))
        if len(candidates) > 1:
            raise InputError(f"{where}: retry link payout {pid!r} is ambiguous; specify Currency and Business Entity ID")
        return candidates[0]

    result: Dict[int, Tuple[int, str]] = {}
    for failed, retry, cur, entity, where in links:
        fi, ri = resolve(failed, cur, entity, where), resolve(retry, cur, entity, where)
        f, r = payouts[fi], payouts[ri]
        if fi == ri:
            raise InputError(f"{where}: payout {f.id} cannot retry itself")
        if f.currency != r.currency or f.entity != r.entity:
            raise InputError(f"{where}: payouts {f.id} and {r.id} have different currencies or business entities")
        if status_group(f.status) != "failed":
            raise InputError(f"{where}: payout {f.id} is {f.status}; only failed or canceled payouts can be retried")
        if f.day is None or r.day is None:
            raise InputError(f"{where}: payouts {f.id} and {r.id} need dates to link a retry")
        if r.day < f.day:
            raise InputError(f"{where}: retry payout {r.id} ({r.day}) is earlier than failed payout {f.id} ({f.day})")
        if fi in result and result[fi][0] != ri:
            raise InputError(f"{where}: failed payout {f.id} is linked to more than one retry")
        result[fi] = (ri, "explicit")

    def check_cycles() -> None:
        done: Set[int] = set()
        for start in result:
            path: Set[int] = set()
            cur = start
            while cur in result and cur not in done:
                if cur in path:
                    raise InputError(f"retry links contain a cycle involving payout {payouts[cur].id}")
                path.add(cur)
                cur = result[cur][0]
            done.update(path)

    check_cycles()

    if opts.link_retries:
        incoming: Dict[int, List[int]] = {}
        for fi, (ri, _) in result.items():
            incoming.setdefault(ri, []).append(fi)

        def amount_of(i: int):
            value = ZERO
            stack = [i]
            while stack:
                k = stack.pop()
                value += payouts[k].amount
                stack.extend(incoming.get(k, []))
            return value

        def unexplained(i: int):
            p = payouts[i]
            if p.summary_total is None:
                return None
            own = p.amount if p.has_breakdown else ZERO
            return p.summary_total - own - (amount_of(i) - p.amount)

        order = sorted(range(len(payouts)), key=lambda i: (payouts[i].day.toordinal() if payouts[i].day else 0, i))
        failed_ids = [i for i in order if i not in result and status_group(payouts[i].status) == "failed"
                      and payouts[i].day is not None]

        def candidates(fi: int) -> List[int]:
            f = payouts[fi]
            amount = amount_of(fi)
            if amount == 0:
                return []
            found = []
            for ri in order:
                r = payouts[ri]
                if ri == fi or r.day is None or r.day < f.day or r.currency != f.currency or r.entity != f.entity:
                    continue
                # Do not add inferred links to a payout whose retries were declared explicitly.
                if ri in incoming:
                    continue
                if unexplained(ri) == amount:
                    found.append(ri)
            return found

        # The initial snapshot makes ambiguity detection independent of input order.
        proposals = {fi: candidates(fi) for fi in failed_ids}
        rivals: Dict[int, List[int]] = {}
        for fi, found in proposals.items():
            for ri in found:
                rivals.setdefault(ri, []).append(fi)

        warned: Set[int] = set()

        def warn(fi: int, found: List[int]) -> None:
            if fi in warned:
                return
            warned.add(fi)
            f = payouts[fi]
            issues.append(Issue("warning", "ambiguous_payout_retry", f.id,
                                "Possible retry payouts: " + ", ".join(payouts[i].id for i in found[:5]) +
                                ". No automatic retry link was made; add an explicit link with --retries.",
                                f.currency, amount_of(fi)))

        def attempt(fi: int, ri: int) -> bool:
            r = payouts[ri]
            if unexplained(ri) != amount_of(fi):
                return False
            result[fi] = (ri, "automatic")
            try:
                check_cycles()
            except InputError:
                del result[fi]
                return False
            incoming.setdefault(ri, []).append(fi)
            return True

        for fi in failed_ids:
            found = proposals[fi]
            if len(found) == 1 and len(rivals[found[0]]) == 1:
                if attempt(fi, found[0]):
                    continue
            if found:
                warn(fi, found)

        # An intermediate failed payout can itself contain earlier failed payouts.
        for fi in failed_ids:
            if fi in result or fi in warned or fi not in incoming:
                continue
            found = candidates(fi)
            if len(found) == 1:
                ri = found[0]
                other = [j for j in failed_ids if j != fi and j not in result and ri in candidates(j)]
                if not other and attempt(fi, ri):
                    continue
            if found:
                warn(fi, found)
    return result
