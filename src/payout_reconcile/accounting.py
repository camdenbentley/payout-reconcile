"""Map journal proposals to a merchant's QuickBooks or Xero chart of accounts."""
from __future__ import annotations

import csv
import io
import json
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

from .core import InputError, ZERO, currency, fmt
from .reconcile import ACCOUNTS
from .render import safe_cell

KNOWN_ACCOUNTS = ["Bank"] + list(dict.fromkeys(ACCOUNTS.values()))
DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d")
QUICKBOOKS = ["Journal No.", "Journal Date", "Account Name", "Description", "Debits", "Credits", "Currency"]
XERO = ["*Narration", "*Date", "Description", "*AccountCode", "*TaxRate", "*Amount",
        "TrackingName1", "TrackingOption1", "TrackingName2", "TrackingOption2"]


def _object(value: Any, where: str, allowed: List[str]) -> dict:
    if not isinstance(value, dict):
        raise InputError(f"{where}: expected a JSON object")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise InputError(f"{where}: unknown field(s): {', '.join(unknown)}")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{where}: expected a non-empty string")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise InputError(f"{where}: control characters are not allowed")
    return value.strip()


def _currency(value: Any, where: str) -> str:
    return currency(_text(value, where), where)


def _accounts(value: Any, where: str) -> dict:
    data = _object(value, where, KNOWN_ACCOUNTS)
    result = {}
    for name, entry in data.items():
        loc = f"{where}.{name}"
        item = _object(entry, loc, ["quickbooks", "xero", "xero_tax_rate"])
        if not item:
            raise InputError(f"{loc}: mapping is empty")
        result[name] = {k: _text(v, f"{loc}.{k}") for k, v in item.items()}
    return result


def load_account_map(path: str) -> dict:
    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                raise InputError(f"{path}: duplicate JSON key {k!r}")
            result[k] = v
        return result

    try:
        data = Path(path).read_bytes()
        if len(data) > 1024 * 1024:
            raise InputError(f"{path}: account mapping exceeds 1 MiB")
        raw = json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InputError(f"{path}: cannot read account mapping: {exc}") from exc

    cfg = dict(_object(raw, path, [
        "accounts", "currency_accounts", "currencies", "quickbooks_date_format",
        "xero_date_format", "xero_currency", "xero_tax_rate", "matched_only", "xero_tracking",
    ]))
    if "accounts" not in cfg and "currency_accounts" not in cfg:
        raise InputError(f"{path}: provide accounts or currency_accounts")
    cfg["accounts"] = _accounts(cfg.get("accounts", {}), f"{path}.accounts")
    overrides = cfg.get("currency_accounts", {})
    if not isinstance(overrides, dict):
        raise InputError(f"{path}.currency_accounts: expected a JSON object")
    cfg["currency_accounts"] = {}
    for cur, entries in overrides.items():
        code = _currency(cur, f"{path}.currency_accounts")
        if code in cfg["currency_accounts"]:
            raise InputError(f"{path}: duplicate currency override {code}")
        cfg["currency_accounts"][code] = _accounts(entries, f"{path}.currency_accounts.{cur}")
    for key, default in (("quickbooks_date_format", "%m/%d/%Y"), ("xero_date_format", "%d/%m/%Y")):
        cfg.setdefault(key, default)
        if cfg[key] not in DATE_FORMATS:
            raise InputError(f"{path}.{key}: use one of " + ", ".join(DATE_FORMATS))
    if "currencies" in cfg:
        if not isinstance(cfg["currencies"], list) or not cfg["currencies"]:
            raise InputError(f"{path}.currencies: expected a non-empty list of currency codes")
        cfg["currencies"] = list(dict.fromkeys(_currency(c, f"{path}.currencies") for c in cfg["currencies"]))
    if "xero_currency" in cfg:
        cfg["xero_currency"] = _currency(cfg["xero_currency"], f"{path}.xero_currency")
    if "xero_tax_rate" in cfg:
        cfg["xero_tax_rate"] = _text(cfg["xero_tax_rate"], f"{path}.xero_tax_rate")
    cfg.setdefault("matched_only", False)
    if not isinstance(cfg["matched_only"], bool):
        raise InputError(f"{path}.matched_only: expected true or false")
    tracking = cfg.get("xero_tracking", [])
    if not isinstance(tracking, list) or len(tracking) > 2:
        raise InputError(f"{path}.xero_tracking: expected a list of at most two tracking categories")
    cfg["xero_tracking"] = []
    for i, t in enumerate(tracking):
        loc = f"{path}.xero_tracking[{i}]"
        t = _object(t, loc, ["name", "option"])
        cfg["xero_tracking"].append({
            "name": _text(t.get("name"), loc + ".name"),
            "option": _text(t.get("option"), loc + ".option"),
        })
    if len(cfg["xero_tracking"]) == 2 and cfg["xero_tracking"][0]["name"].casefold() == cfg["xero_tracking"][1]["name"].casefold():
        raise InputError(f"{path}.xero_tracking: tracking categories must be different")
    return cfg


def _csv(columns: List[str], rows: List[List[Any]]) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator=chr(10))
    writer.writerow(columns)
    for row in rows:
        writer.writerow([fmt(v) if isinstance(v, Decimal) else safe_cell(v) for v in row])
    return stream.getvalue()


def accounting_files(report: dict, config: dict, target: str, allow_errors: bool = False) -> Dict[str, str]:
    """Create QuickBooks Online and/or Xero journal import files."""
    if target not in ("quickbooks", "xero", "both"):
        raise InputError(f"unknown accounting format {target!r}")
    errors = report["counts"]["error"]
    if errors and not allow_errors:
        raise InputError(f"accounting export stopped because the reconciliation has {errors} error(s); "
                         "review the report or use --accounting-allow-errors")
    groups: "OrderedDict[tuple, List[dict]]" = OrderedDict()
    for row in report["journal"]:
        if "currencies" in config and row["currency"] not in config["currencies"]:
            continue
        if config.get("matched_only") and row["bank_status"] != "matched":
            continue
        groups.setdefault((row["journal_id"], row["currency"]), []).append(row)

    for key, rows in groups.items():
        debits = sum((r["debit"] for r in rows), ZERO)
        credits = sum((r["credit"] for r in rows), ZERO)
        if debits != credits or any(r["debit"] < 0 or r["credit"] < 0 for r in rows):
            raise InputError(f"journal {key[0]} ({key[1]}) is not balanced")
        if len({r["date"] for r in rows}) != 1:
            raise InputError(f"journal {key[0]} ({key[1]}) has multiple dates")

    targets = ["quickbooks", "xero"] if target == "both" else [target]
    result = {}
    id_currencies: Dict[str, set] = {}
    for jid, cur in groups:
        id_currencies.setdefault(jid, set()).add(cur)

    for system in targets:
        out: List[List[Any]] = []
        missing = set()
        currencies = sorted({cur for _, cur in groups})
        if system == "xero":
            expected = config.get("xero_currency")
            if expected and any(c != expected for c in currencies):
                raise InputError(f"Xero export contains currencies other than {expected}: {', '.join(currencies)}; "
                                 "select currencies to export or use a separate account mapping")
            if not expected and len(currencies) > 1:
                raise InputError("Xero manual journal imports do not include a currency; "
                                 "set currencies in the account mapping to export one currency at a time")
        for (jid, cur), rows in groups.items():
            combined: "OrderedDict[tuple, Decimal]" = OrderedDict()
            for row in rows:
                original = row["account"]
                mapping = dict(config.get("accounts", {}).get(original, {}))
                mapping.update(config.get("currency_accounts", {}).get(cur, {}).get(original, {}))
                account = mapping.get(system)
                if not account:
                    missing.add(f"{original} ({cur})")
                    continue
                tax = ""
                if system == "xero":
                    tax = mapping.get("xero_tax_rate") or config.get("xero_tax_rate")
                    if not tax:
                        raise InputError(f"Xero tax rate is missing for {original} ({cur}); "
                                         "set xero_tax_rate globally or for this account")
                key = (account, tax, original)
                combined[key] = combined.get(key, ZERO) + row["debit"] - row["credit"]

            # Merge accounts that map to the same destination and tax treatment.
            merged: "OrderedDict[tuple, tuple]" = OrderedDict()
            for (account, tax, original), amount in combined.items():
                key2 = (account, tax)
                previous, names = merged.get(key2, (ZERO, []))
                merged[key2] = (previous + amount, names + [original])
            lines = [(account, tax, amount, names) for (account, tax), (amount, names) in merged.items() if amount]
            if len(lines) == 1:
                raise InputError(f"journal {jid} ({cur}) collapsed into a single accounting line")

            journal_id = jid if len(id_currencies[jid]) == 1 else f"{jid}-{cur}"
            day = rows[0]["date"]
            for index, (account, tax, amount, names) in enumerate(lines):
                description = f"Shopify payout {jid} ({cur}): " + "; ".join(names)
                if system == "quickbooks":
                    out.append([journal_id, day.strftime(config.get("quickbooks_date_format", "%m/%d/%Y")),
                                account, description, amount if amount > 0 else "", -amount if amount < 0 else "", cur])
                else:
                    tracking = config.get("xero_tracking", [])
                    track = []
                    for n in range(2):
                        track.extend([tracking[n]["name"], tracking[n]["option"]] if n < len(tracking) else ["", ""])
                    out.append([
                        f"Shopify payout {journal_id} ({cur})" if index == 0 else "",
                        day.strftime(config.get("xero_date_format", "%d/%m/%Y")) if index == 0 else "",
                        description, account, tax, amount, *track,
                    ])
        if missing:
            label = "QuickBooks" if system == "quickbooks" else "Xero"
            raise InputError(f"{label} account mapping is missing: " + ", ".join(sorted(missing)))
        result[f"{system}-journal.csv"] = _csv(QUICKBOOKS if system == "quickbooks" else XERO, out)
    return result
