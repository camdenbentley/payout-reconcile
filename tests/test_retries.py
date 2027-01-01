import contextlib
import csv
import io
import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from payout_reconcile import InputError, Options, reconcile_files
from payout_reconcile.cli import main
from payout_reconcile.render import export_files, render


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.n = 0
        self.tx = []
        self.payouts = []
        self.bank = []

    def write(self, rows):
        self.n += 1
        p = self.dir / f"input-{self.n}.csv"
        fields = list(dict.fromkeys(k for row in rows for k in row))
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        return str(p)

    def add(self, pid, day, net, status="paid", transaction=True, total=None, currency="USD", entity="", **summary):
        if transaction:
            self.tx.append({
                "Transaction Date": day, "Type": "refund" if D(net) < 0 else "charge",
                "Order": "order-" + pid + currency, "Payout Status": status,
                "Payout Date": day, "Payout ID": pid, "Amount": net, "Fee": "0",
                "Net": net, "Currency": currency, "Business Entity ID": entity,
            })
        row = {"Payout Date": day, "Status": status, "Total": total if total is not None else net,
               "Currency": currency, "Payout ID": pid, "Business Entity ID": entity}
        row.update(summary)
        self.payouts.append(row)

    def links(self, pairs):
        return self.write([dict(zip(("Failed Payout ID", "Retry Payout ID"), pair)) if isinstance(pair, tuple) else pair
                           for pair in pairs])

    def run_report(self, pairs=None, auto=False, as_of=date(2027, 1, 1), bank=True):
        return reconcile_files(
            [self.write(self.tx)], [self.write(self.payouts)],
            bank=[self.write(self.bank)] if bank and self.bank else None,
            options=Options(as_of=as_of, link_retries=auto),
            retries=[self.links(pairs)] if pairs else (),
        )

    def deposit(self, amount, day="2026-12-21", currency="USD"):
        self.bank.append({"Date": day, "Amount": amount, "Description": "SHOPIFY", "Currency": currency})

    def combined(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "50.00", total="147.00")
        self.deposit("147.00")

    def codes(self, report, severity=None):
        return [(i["code"], i["severity"]) for i in report["issues"]
                if severity is None or i["severity"] == severity]

    def assert_balanced(self, report):
        journals = {}
        for row in report["journal"]:
            key = (row["journal_id"], row["currency"])
            journals[key] = journals.get(key, D(0)) + row["debit"] - row["credit"]
        self.assertTrue(all(v == 0 for v in journals.values()), journals)

    def test_default_preserves_failed_payout(self):
        self.combined()
        r = self.run_report()
        self.assertNotIn("retries", r)
        self.assertIn(("failed_payout", "error"), self.codes(r))
        self.assertIn(("payout_total_mismatch", "error"), self.codes(r))
        self.assertNotIn("retries.csv", export_files(r))

    def test_explicit_combined_retry_matches_bank_and_journals_once(self):
        self.combined()
        r = self.run_report([("900001", "900002")])
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual(r["payouts"][0]["bank_status"], "retried")
        self.assertEqual(r["payouts"][1]["amount"], D("147"))
        self.assertEqual(r["payouts"][1]["bank_status"], "matched")
        self.assertEqual({j["journal_id"] for j in r["journal"]}, {"shopify-900002"})
        self.assertEqual(sum(j["credit"] for j in r["journal"]), D("147"))
        self.assertEqual(r["currencies"]["USD"]["net"], D("147"))
        self.assert_balanced(r)
        self.assertIn(("payout_retried", "info"), self.codes(r))
        for fmt in ("text", "markdown", "html"):
            self.assertIn("Retried payouts", render(r, fmt))
        self.assertIn("900001", export_files(r)["retries.csv"])

    def test_standalone_retry_uses_original_transactions(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "97.00", transaction=False)
        self.deposit("97.00")
        r = self.run_report(auto=True)
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual(r["retries"][0]["method"], "automatic")
        self.assertEqual(len(r["journal"]), 2)
        self.assert_balanced(r)

    def test_multiple_failures_and_negative_payout(self):
        self.add("900001", "2026-12-15", "97.00", "failed")
        self.add("900003", "2026-12-16", "-20.00", "failed")
        self.add("900002", "2026-12-20", "50.00", total="127.00", **{"Retry Of": "900001;900003"})
        self.deposit("127.00")
        r = self.run_report()
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual(len(r["retries"]), 2)
        self.assert_balanced(r)

    def test_chain_of_failed_retries(self):
        self.add("900001", "2026-12-15", "97.00", "failed", **{"Retried In Payout ID": "900002"})
        self.add("900002", "2026-12-17", "97.00", "failed", transaction=False,
                 **{"Retried In Payout ID": "900003"})
        self.add("900003", "2026-12-20", "10.00", total="107.00")
        self.deposit("107.00")
        r = self.run_report()
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual([x["final_payout"] for x in r["retries"]], ["900003", "900003"])
        self.assert_balanced(r)
        self.assertEqual(sum(j["debit"] for j in r["journal"]), D("107"))

    def test_automatic_combined_retry(self):
        self.combined()
        r = self.run_report(auto=True)
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual(r["retries"][0]["retry_payout"], "900002")

    def test_automatic_chain(self):
        self.add("900001", "2026-12-15", "97.00", "failed")
        self.add("900002", "2026-12-17", "10.00", "failed", total="107.00")
        self.add("900003", "2026-12-20", "20.00", total="127.00")
        self.deposit("127.00")
        r = self.run_report(auto=True)
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual(len(r["retries"]), 2)

    def test_ambiguous_automatic_retry_is_not_linked(self):
        self.add("900001", "2026-12-15", "97.00", "failed")
        self.add("900002", "2026-12-19", "10.00", total="107.00")
        self.add("900003", "2026-12-20", "20.00", total="117.00")
        r = self.run_report(auto=True)
        self.assertEqual(r["retries"], [])
        self.assertIn(("ambiguous_payout_retry", "warning"), self.codes(r))
        self.assertIn(("failed_payout", "error"), self.codes(r))

    def test_equal_failed_amounts_are_ambiguous(self):
        self.add("900001", "2026-12-15", "97.00", "failed")
        self.add("900003", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "20.00", total="117.00")
        r = self.run_report(auto=True)
        self.assertEqual(r["retries"], [])
        self.assertEqual(sum(i["code"] == "ambiguous_payout_retry" for i in r["issues"]), 2)

    def test_explicit_link_takes_precedence(self):
        self.combined()
        self.add("900003", "2026-12-22", "20.00", total="117.00")
        r = self.run_report([("900001", "900002"), ("900001", "900002")], auto=True)
        self.assertEqual(len(r["retries"]), 1)
        self.assertEqual(r["retries"][0]["method"], "explicit")

    def test_retry_not_yet_deposited_remains_warning(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-31", "50.00", total="147.00")
        self.deposit("1.00")
        r = self.run_report([("900001", "900002")])
        self.assertEqual(r["retries"][0]["status"], "in_transit")
        self.assertIn(("payout_retried", "warning"), self.codes(r))

    def test_final_failure_and_future_retry_remain_unresolved(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "97.00", "failed", transaction=False)
        r = self.run_report([("900001", "900002")], bank=False)
        self.assertIn(("payout_retried", "error"), self.codes(r))
        self.assertEqual(r["journal"], [])
        self.payouts[1]["Status"] = "paid"
        future = self.run_report([("900001", "900002")], as_of=date(2026, 12, 18), bank=False)
        self.assertEqual(future["retries"][0]["status"], "after_as_of")
        self.assertIn(("payout_retried", "warning"), self.codes(future))

    def test_without_bank_reports_sent_retry(self):
        self.combined()
        r = self.run_report([("900001", "900002")], bank=False)
        self.assertEqual(r["retries"][0]["status"], "sent")
        self.assertNotIn(("failed_payout", "error"), self.codes(r))

    def test_remaining_mismatch_is_reported(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "50.00", total="150.00")
        r = self.run_report([("900001", "900002")])
        mismatch = [i for i in r["issues"] if i["code"] == "payout_total_mismatch"]
        self.assertEqual(len(mismatch), 1)
        self.assertEqual(mismatch[0]["amount"], D("3"))

    def test_missing_original_details_omits_journal(self):
        self.add("900001", "2026-12-16", "97.00", "failed", transaction=False)
        self.add("900002", "2026-12-20", "50.00", total="147.00")
        self.deposit("147.00")
        r = self.run_report([("900001", "900002")])
        self.assertEqual(r["payouts"][1]["bank_status"], "matched")
        self.assertEqual(r["journal"], [])
        self.assertIn(("retry_journal_unavailable", "warning"), self.codes(r))

    def test_invalid_links(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "50.00")
        self.add("900003", "2026-12-20", "50.00", currency="EUR")
        self.add("900004", "2026-12-21", "50.00", entity="other")
        for pairs in [
            [("900001", "missing")], [("900001", "900001")], [("900002", "900003")],
            [("900001", "900003")], [("900001", "900004")],
            [("900001", "900002"), ("900001", "900003")],
            [("", "900002")],
        ]:
            with self.subTest(pairs=pairs), self.assertRaises(InputError):
                self.run_report(pairs)

    def test_backwards_and_cyclic_links(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-15", "50.00", "failed")
        with self.assertRaisesRegex(InputError, "earlier"):
            self.run_report([("900001", "900002")])
        self.add("900003", "2026-12-16", "50.00", "failed")
        with self.assertRaisesRegex(InputError, "cycle"):
            self.run_report([("900001", "900003"), ("900003", "900001")])

    def test_currency_disambiguates_shared_ids(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-20", "97.00", transaction=False)
        self.add("900001", "2026-12-16", "80.00", "failed", currency="EUR")
        self.add("900002", "2026-12-20", "80.00", transaction=False, currency="EUR")
        with self.assertRaisesRegex(InputError, "ambiguous"):
            self.run_report([("900001", "900002")])
        r = self.run_report([{"Failed Payout ID": "900001", "Retry Payout ID": "900002", "Currency": "EUR"}])
        self.assertEqual(len(r["retries"]), 1)
        self.assertEqual(r["retries"][0]["currency"], "EUR")

    def test_automatic_matching_respects_currency_entity_and_date(self):
        self.add("900001", "2026-12-16", "97.00", "failed")
        self.add("900002", "2026-12-15", "10.00", total="107.00")
        self.add("900003", "2026-12-20", "20.00", total="117.00", currency="EUR")
        self.add("900004", "2026-12-20", "30.00", total="127.00", entity="other")
        r = self.run_report(auto=True)
        self.assertEqual(r["retries"], [])

    def test_cli_export_and_input_protection(self):
        self.combined()
        tx, payouts = self.write(self.tx), self.write(self.payouts)
        links = self.links([("900001", "900002")])
        out = self.dir / "exports"
        stdout, stderr = io.StringIO(), io.StringIO()
        args = [tx, "--payouts", payouts, "--retries", links, "--as-of", "2027-01-01", "--format", "json"]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(args + ["--export-dir", str(out)])
            protected = main(args + ["--output", links, "--force"])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(protected, 2)
        self.assertTrue((out / "retries.csv").exists())
        self.assertEqual(json.loads(stdout.getvalue())["retries"][0]["retry_payout"], "900002")
        self.assertIn("refusing to overwrite input", stderr.getvalue())
