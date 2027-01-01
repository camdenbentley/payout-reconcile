import contextlib
import copy
import csv
import io
import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from payout_reconcile import InputError, Options, reconcile_files
from payout_reconcile.accounting import accounting_files, load_account_map
from payout_reconcile.cli import main

ROOT = Path(__file__).resolve().parents[1]


class AccountingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.raw = json.loads((ROOT / "examples/account-map.json").read_text())
        clean = ROOT / "examples/clean"
        self.args = [str(clean / "transactions.csv"), "--payouts", str(clean / "payouts.csv"),
                     "--bank", str(clean / "bank.csv"), "--as-of", "2027-01-01"]
        self.report = reconcile_files([str(clean / "transactions.csv")], [str(clean / "payouts.csv")],
                                      bank=[str(clean / "bank.csv")], options=Options(as_of=date(2027, 1, 1)))

    def save(self, raw=None):
        p = self.dir / "map.json"
        p.write_text(json.dumps(self.raw if raw is None else raw), encoding="utf-8")
        return str(p)

    def export(self, target="both", **kw):
        return accounting_files(self.report, load_account_map(self.save()), target, **kw)

    def rows(self, content):
        return list(csv.DictReader(io.StringIO(content)))

    def cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(args)
        return code, out.getvalue(), err.getvalue()

    def add_eur(self):
        for row in list(self.report["journal"]):
            other = dict(row)
            other["currency"] = "EUR"
            other["journal_id"] = "shopify-eur"
            self.report["journal"].append(other)

    def test_quickbooks_balanced_export(self):
        rows = self.rows(self.export("quickbooks")["quickbooks-journal.csv"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["Journal No."], "shopify-900001")
        self.assertEqual(rows[0]["Journal Date"], "12/16/2026")
        self.assertEqual(rows[0]["Account Name"], "Business Checking")
        self.assertEqual(rows[0]["Currency"], "USD")
        self.assertEqual(sum(D(r["Debits"] or 0) for r in rows), D("200"))
        self.assertEqual(sum(D(r["Credits"] or 0) for r in rows), D("200"))

    def test_xero_preserves_codes_and_groups_journal(self):
        rows = self.rows(self.export("xero")["xero-journal.csv"])
        self.assertEqual(rows[0]["*AccountCode"], "090")
        self.assertEqual(rows[0]["*Date"], "16/12/2026")
        self.assertIn("shopify-900001", rows[0]["*Narration"])
        self.assertTrue(all(not r["*Narration"] and not r["*Date"] for r in rows[1:]))
        self.assertEqual(sum(D(r["*Amount"]) for r in rows), 0)
        self.assertTrue(all(r["*TaxRate"] == "Tax Exempt" for r in rows))

    def test_merge_same_destination_accounts(self):
        self.report["journal"].extend([
            {"journal_id": "shopify-900001", "date": date(2026, 12, 16), "currency": "USD",
             "account": "Shopify Bills", "debit": D("4"), "credit": D(0), "bank_status": "matched"},
            {"journal_id": "shopify-900001", "date": date(2026, 12, 16), "currency": "USD",
             "account": "Bank", "debit": D(0), "credit": D("4"), "bank_status": "matched"},
        ])
        rows = self.rows(self.export("xero")["xero-journal.csv"])
        fees = [r for r in rows if r["*AccountCode"] == "404"]
        banks = [r for r in rows if r["*AccountCode"] == "090"]
        self.assertEqual(len(fees), 1)
        self.assertEqual(D(fees[0]["*Amount"]), D("10.40"))
        self.assertEqual(len(banks), 1)
        self.assertEqual(D(banks[0]["*Amount"]), D("189.60"))

    def test_currency_overrides_and_filters(self):
        self.add_eur()
        rows = self.rows(self.export("quickbooks")["quickbooks-journal.csv"])
        self.assertEqual([r["Account Name"] for r in rows if r["Currency"] == "EUR"][0], "EUR Checking")
        with self.assertRaisesRegex(InputError, "other than USD"):
            self.export("xero")
        del self.raw["xero_currency"]
        with self.assertRaisesRegex(InputError, "one currency"):
            self.export("xero")
        self.raw["currencies"] = ["eur"]
        rows = self.rows(self.export("xero")["xero-journal.csv"])
        self.assertEqual(rows[0]["*AccountCode"], "091")
        self.assertEqual(len(rows), 3)

    def test_tax_tracking_and_date_options(self):
        self.raw["accounts"]["Payment Processing Fees"]["xero_tax_rate"] = "20% VAT on Expenses"
        self.raw["xero_date_format"] = "%Y-%m-%d"
        self.raw["quickbooks_date_format"] = "%Y/%m/%d"
        self.raw["xero_tracking"] = [{"name": "Channel", "option": "Shopify"}, {"name": "Region", "option": "US"}]
        files = self.export()
        x = self.rows(files["xero-journal.csv"])
        self.assertEqual(x[0]["*Date"], "2026-12-16")
        self.assertEqual(x[0]["TrackingOption2"], "US")
        self.assertEqual(next(r for r in x if r["*AccountCode"] == "404")["*TaxRate"], "20% VAT on Expenses")
        self.assertEqual(self.rows(files["quickbooks-journal.csv"])[0]["Journal Date"], "2026/12/16")

    def test_missing_mapping_and_tax(self):
        del self.raw["accounts"]["Bank"]["quickbooks"]
        with self.assertRaisesRegex(InputError, "QuickBooks account mapping is missing: Bank"):
            self.export()
        del self.raw["xero_tax_rate"]
        with self.assertRaisesRegex(InputError, "tax rate is missing"):
            self.export("xero")

    def test_errors_require_override(self):
        self.report["counts"]["error"] = 1
        with self.assertRaisesRegex(InputError, "accounting-allow-errors"):
            self.export()
        self.assertEqual(len(self.export(allow_errors=True)), 2)

    def test_matched_only_and_empty_export(self):
        for row in self.report["journal"]:
            row["bank_status"] = "in_transit"
        self.raw["matched_only"] = True
        files = self.export()
        self.assertEqual(self.rows(files["quickbooks-journal.csv"]), [])
        self.assertIn("*Narration", files["xero-journal.csv"])

    def test_unbalanced_journal_rejected(self):
        self.report["journal"][0]["debit"] += D("1")
        with self.assertRaisesRegex(InputError, "not balanced"):
            self.export()

    def test_formula_escaping(self):
        self.raw["accounts"]["Bank"]["quickbooks"] = '=HYPERLINK("bad")'
        rows = self.rows(self.export("quickbooks")["quickbooks-journal.csv"])
        self.assertEqual(rows[0]["Account Name"], chr(39) + self.raw["accounts"]["Bank"]["quickbooks"])

    def test_invalid_configurations(self):
        changes = [
            {"unknown": 1},
            {"accounts": {"Typo": {"xero": "1"}}},
            {"accounts": {"Bank": {"xero": 90}}},
            {"accounts": {"Bank": {"xero": "09" + chr(10) + "0"}}},
            {"accounts": []},
            {"currency_accounts": []},
            {"currencies": []},
            {"currencies": ["invalid"]},
            {"quickbooks_date_format": "%Q"},
            {"matched_only": "yes"},
            {"xero_tracking": [{"name": "Channel"}]},
            {"xero_tracking": [{"name": "A", "option": "1"}, {"name": "a", "option": "2"}]},
        ]
        for change in changes:
            raw = copy.deepcopy(self.raw)
            raw.update(change)
            with self.subTest(change=change), self.assertRaises(InputError):
                load_account_map(self.save(raw))
        p = Path(self.save())
        for content in ("{", '{"accounts": {}, "accounts": {}}', "[]", "{}"):
            p.write_text(content)
            with self.subTest(content=content), self.assertRaises(InputError):
                load_account_map(str(p))

    def test_cli_writes_files_and_protects_mapping(self):
        mapping = self.save()
        out = self.dir / "out"
        args = self.args + ["--accounting", "both", "--account-map", mapping, "--export-dir", str(out)]
        code, _, err = self.cli(args)
        self.assertEqual(code, 0, err)
        self.assertTrue((out / "quickbooks-journal.csv").exists())
        self.assertTrue((out / "xero-journal.csv").exists())
        code, _, err = self.cli(args)
        self.assertEqual(code, 2)
        code, _, err = self.cli(args + ["--force", "-o", mapping])
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite input", err)
        self.assertEqual(json.loads(Path(mapping).read_text()), self.raw)

    def test_cli_option_errors_and_no_partial_writes(self):
        mapping = self.save()
        for extra in (["--accounting", "xero"], ["--account-map", mapping],
                      ["--accounting-allow-errors"], ["--accounting", "both", "--account-map", mapping]):
            with self.subTest(extra=extra):
                self.assertEqual(self.cli(self.args + extra)[0], 2)
        del self.raw["accounts"]["Bank"]
        out = self.dir / "nothing"
        code, _, err = self.cli(self.args + ["--accounting", "both", "--account-map", self.save(),
                                           "--export-dir", str(out)])
        self.assertEqual(code, 2)
        self.assertFalse(out.exists())
