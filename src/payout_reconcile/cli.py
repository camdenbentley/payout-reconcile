"""Command-line interface."""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import __version__
from .accounting import accounting_files, load_account_map
from .core import InputError, Options, ZERO, money, parse_date
from .inputs import BANK_ALIASES
from .reconcile import reconcile_files
from .render import export_files, render


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="payout-reconcile",
        description="Reconcile Shopify Payments transactions with orders, payout summaries and bank deposits. Works offline.",
    )
    p.add_argument("transactions", nargs="+", metavar="TRANSACTIONS", help="Shopify Payments transaction CSV or ZIP; repeat to merge exports")
    p.add_argument("--payouts", action="append", default=[], metavar="FILE", help="Shopify payout summary CSV or ZIP (repeatable)")
    p.add_argument("--orders", action="append", default=[], metavar="FILE", help="Shopify orders CSV or ZIP (repeatable)")
    p.add_argument("--bank", action="append", default=[], metavar="FILE", help="Bank statement CSV or ZIP (repeatable)")
    p.add_argument("--retries", action="append", default=[], metavar="FILE",
                   help="CSV linking failed payouts to retry payouts; columns Failed Payout ID, Retry Payout ID (repeatable)")
    p.add_argument("--link-retries", action="store_true",
                   help="Automatically link failed payouts when payout summaries uniquely explain the carried amount")
    p.add_argument("--as-of", metavar="DATE", help="Reconciliation date, YYYY-MM-DD (default: today)")
    p.add_argument("--default-currency", metavar="CODE", help="ISO currency to use when a Shopify file has no currency")
    p.add_argument("--bank-currency", metavar="CODE", help="Currency for bank rows without a currency")
    p.add_argument("--bank-days", type=int, default=5, metavar="N", help="Business days allowed for bank arrival (default: 5)")
    p.add_argument("--early-days", type=int, default=0, metavar="N", help="Calendar days before payout date to allow a bank match (default: 0)")
    p.add_argument("--order-days", type=int, default=3, metavar="N", help="Business-day grace period for missing order payments (default: 3)")
    p.add_argument("--pending-days", type=int, default=10, metavar="N", help="Warn when an unassigned transaction is older than N calendar days (default: 10)")
    p.add_argument("--holiday", action="append", default=[], metavar="DATE", help="Bank holiday, YYYY-MM-DD (repeatable)")
    p.add_argument("--tolerance", default="0", metavar="AMOUNT", help="Allowed bank amount difference, applied after exact matching (default: 0)")
    p.add_argument("--order-tolerance", default="0", metavar="AMOUNT", help="Allowed difference between orders and payments (default: 0)")
    p.add_argument("--bank-pattern", metavar="REGEX", help="Only consider bank entries whose description or reference matches this case-insensitive regex")
    p.add_argument("--bank-map", action="append", default=[], metavar="FIELD=COLUMN",
                   help="Map a bank field to a custom column; fields: " + ", ".join(BANK_ALIASES) + " (repeatable)")
    p.add_argument("--order-prefix", default="", metavar="TEXT", help="Remove this prefix from order names before matching")
    p.add_argument("--order-suffix", default="", metavar="TEXT", help="Remove this suffix from order names before matching")
    p.add_argument("--date-format", metavar="FORMAT", help="strptime format for all input dates, for example %%d/%%m/%%Y")
    p.add_argument("--encoding", default="utf-8-sig", help="Input text encoding (default: utf-8-sig)")
    p.add_argument("--keep-duplicates", action="store_true", help="Disable automatic removal of overlap between transaction or payout exports")
    p.add_argument("--no-combine", action="store_true", help="Do not match several payouts to one combined bank deposit")
    p.add_argument("--max-combine", type=int, default=3, metavar="N", help="Maximum payouts in a combined deposit, 2 to 5 (default: 3)")
    p.add_argument("--format", choices=["text", "json", "markdown", "html"], default="text", help="Report format (default: text)")
    p.add_argument("--all-issues", action="store_true", help="Include informational notes in text, Markdown and HTML reports")
    p.add_argument("-o", "--output", metavar="FILE", help="Write the report to a file instead of stdout")
    p.add_argument("--export-dir", metavar="DIR", help="Write payouts, issues, orders, bank, monthly and journal CSV files")
    p.add_argument("--accounting", choices=["quickbooks", "xero", "both"],
                   help="Also write QuickBooks Online and/or Xero journal imports to --export-dir")
    p.add_argument("--account-map", metavar="FILE", help="JSON chart-of-accounts mapping for --accounting")
    p.add_argument("--accounting-allow-errors", action="store_true",
                   help="Allow accounting exports even when the reconciliation contains errors")
    p.add_argument("--force", action="store_true", help="Overwrite existing output files (never input files)")
    p.add_argument("--fail-on", choices=["error", "warning", "none"], default="error",
                   help="Exit with status 1 for errors (default), errors and warnings, or never")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _same(a: Path, b: Path) -> bool:
    if a.resolve() == b.resolve():
        return True
    try:
        return a.exists() and b.exists() and os.path.samefile(str(a), str(b))
    except OSError:
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.accounting and (not args.account_map or not args.export_dir):
            raise InputError("--accounting requires --account-map and --export-dir")
        if not args.accounting and (args.account_map or args.accounting_allow_errors):
            raise InputError("--account-map and --accounting-allow-errors require --accounting")
        account_config = load_account_map(args.account_map) if args.accounting else None
        bank_map: Dict[str, str] = {}
        for item in args.bank_map:
            if "=" not in item:
                raise InputError("--bank-map must be FIELD=COLUMN")
            key, value = item.split("=", 1)
            if key not in BANK_ALIASES or not value.strip():
                raise InputError(f"invalid --bank-map {item!r}")
            if key in bank_map:
                raise InputError(f"duplicate --bank-map field {key!r}")
            bank_map[key] = value.strip()
        opts = Options(
            as_of=parse_date(args.as_of, "--as-of") if args.as_of else Options().as_of,
            default_currency=args.default_currency.upper() if args.default_currency else None,
            bank_currency=args.bank_currency.upper() if args.bank_currency else None,
            bank_days=args.bank_days, early_days=args.early_days, order_days=args.order_days,
            pending_days=args.pending_days,
            tolerance=money(args.tolerance, "--tolerance"),
            order_tolerance=money(args.order_tolerance, "--order-tolerance"),
            holidays=tuple(parse_date(h, "--holiday") for h in args.holiday),
            bank_pattern=args.bank_pattern,
            order_prefix=args.order_prefix, order_suffix=args.order_suffix,
            date_format=args.date_format, encoding=args.encoding,
            keep_duplicates=args.keep_duplicates, combine=not args.no_combine,
            max_combine=args.max_combine, bank_map=bank_map, link_retries=args.link_retries,
        )
        report = reconcile_files(args.transactions, args.payouts, args.orders, args.bank, opts, retries=args.retries)
        content = render(report, args.format, args.all_issues)
        outputs: Dict[Path, str] = {}
        if args.output:
            outputs[Path(args.output)] = content
        if args.export_dir:
            exported = export_files(report)
            if args.accounting and account_config is not None:
                exported.update(accounting_files(report, account_config, args.accounting, args.accounting_allow_errors))
            for name, data in exported.items():
                target = Path(args.export_dir) / name
                if any(_same(target, existing) for existing in outputs):
                    raise InputError(f"report and CSV export would write to the same path: {target}")
                outputs[target] = data
        inputs = [Path(p) for p in args.transactions + args.payouts + args.orders + args.bank + args.retries + ([args.account_map] if args.account_map else [])]
        for target in outputs:
            if any(_same(target, source) for source in inputs):
                raise InputError(f"refusing to overwrite input file: {target}")
            if target.is_dir():
                raise InputError(f"output path is a directory: {target}")
            if (target.exists() or target.is_symlink()) and not args.force:
                raise InputError(f"output already exists: {target}; use --force to overwrite")
        for target, data in outputs.items():
            _write_atomic(target, data)
        if not args.output:
            sys.stdout.write(content)
        c = report["counts"]
        if args.fail_on == "error" and c["error"]:
            return 1
        if args.fail_on == "warning" and (c["error"] or c["warning"]):
            return 1
        return 0
    except (InputError, OSError, UnicodeError) as exc:
        print(f"payout-reconcile: error: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
