import contextlib
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from payout_reconcile import InputError, Options, reconcile_files
from payout_reconcile.cli import main
from payout_reconcile.core import add_business_days, money, parse_date
from payout_reconcile.reconcile import maximum_matching
from payout_reconcile.render import render

ROOT = Path(__file__).resolve().parents[1]
D = Decimal


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.counter = 0

    def file(self, content, name=None, encoding="utf-8"):
        self.counter += 1
        path = self.dir / (name or f"file-{self.counter}.csv")
        if isinstance(content, list):
            stream = io.StringIO(newline="")
            fields = list(content[0]) if content else []
            for row in content[1:]:
                for k in row:
                    if k not in fields:
                        fields.append(k)
            writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(content)
            content = stream.getvalue()
        path.write_text(content, encoding=encoding)
        return str(path)

    def rtx(self, amount="100.00", fee="3.00", **kw):
        row = {
            "Transaction Date": "2026-12-14 10:00:00 -0600",
            "Type": "charge", "Order": "1001", "Payout Status": "paid",
            "Payout Date": "2026-12-16", "Payout ID": "900001",
            "Amount": amount, "Fee": fee,
            "Net": str(D(amount) - D(fee)), "Currency": "USD",
        }
        mapping = {
            "kind": "Type", "order": "Order", "status": "Payout Status",
            "pday": "Payout Date", "pid": "Payout ID", "net": "Net",
            "cur": "Currency", "day": "Transaction Date",
            "present": "Presentment Amount", "pcurr": "Presentment Currency",
        }
        for k, v in kw.items():
            row[mapping[k]] = v
        return row

    def order(self, **kw):
        row = {
            "Name": "#1001", "Financial Status": "paid",
            "Created at": "2026-12-14", "Currency": "USD", "Total": "100.00",
            "Refunded Amount": "0.00", "Payment Method": "shopify_payments",
        }
        aliases = {"name": "Name", "status": "Financial Status", "day": "Created at",
                   "cur": "Currency", "total": "Total", "refund": "Refunded Amount",
                   "payment": "Payment Method"}
        for k, v in kw.items():
            row[aliases[k]] = v
        return row

    def summary(self, **kw):
        row = {"Payout Date": "2026-12-16", "Status": "paid", "Total": "97.00",
               "Currency": "USD", "Bank Reference": "REF-100"}
        aliases = {"day": "Payout Date", "status": "Status", "total": "Total",
                   "cur": "Currency", "ref": "Bank Reference", "pid": "Payout ID"}
        for k, v in kw.items():
            row[aliases[k]] = v
        return row

    def bank(self, amount="97.00", day="2026-12-17", description="SHOPIFY TRANSFER", currency="USD"):
        return {"Date": day, "Description": description, "Amount": amount, "Currency": currency}

    def run_report(self, tx=None, payouts=None, orders=None, bank=None, **kw):
        opts = Options(as_of=kw.pop("as_of", date(2027, 1, 1)), **kw)
        return reconcile_files(
            [self.file(tx if tx is not None else [self.rtx()])],
            [self.file(payouts)] if payouts is not None else [],
            [self.file(orders)] if orders is not None else [],
            [self.file(bank)] if bank is not None else [],
            opts,
        )

    def codes(self, report):
        return [i["code"] for i in report["issues"]]

    def assertCode(self, report, code):
        self.assertIn(code, self.codes(report), report["issues"])

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()


class ParsingTests(Base):
    def test_money_formats(self):
        cases = {
            "1234.50": "1234.50", "$1,234.50": "1234.50", "-$2.10": "-2.10",
            "$-2.10": "-2.10", "($4.00)": "-4.00", "−3.00": "-3.00",
            "USD 5.00": "5.00", "0": "0", "1.234": "1.234", "+8": "8",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(money(raw), D(expected))

    def test_invalid_money(self):
        for raw in ["", "NaN", "Infinity", "1e3", "12,34", "1.2345", "--2", "(-2)", "99999999999999", "abc"]:
            with self.subTest(raw=raw), self.assertRaises(InputError):
                money(raw)

    def test_dates(self):
        for raw in ["2026-12-14", "2026-12-14 10:00:00 -0600", "2026-12-14T10:00:00Z",
                    "2026-12-14T10:00:00.123+01:00", "12/14/2026"]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_date(raw), date(2026, 12, 14))
        self.assertEqual(parse_date("14/12/2026", date_format="%d/%m/%Y"), date(2026, 12, 14))

    def test_invalid_dates(self):
        for raw in ["", "2026-02-30", "2026-12-14 25:00:00", "2026-12-14junk", "yesterday"]:
            with self.subTest(raw=raw), self.assertRaises(InputError):
                parse_date(raw)

    def test_business_days(self):
        self.assertEqual(add_business_days(date(2026, 12, 24), 2, [date(2026, 12, 25)]), date(2026, 12, 29))
        self.assertEqual(add_business_days(date(2026, 12, 24), 0), date(2026, 12, 24))

    def test_bom_preamble_semicolon_and_tabs(self):
        content = "Account statement\nDate;Description;Amount\n2026-12-17;SHOPIFY;97.00\n"
        report = self.run_report(bank=content)
        self.assertEqual(report["payouts"][0]["bank_status"], "matched")
        path = self.file("Date\tDescription\tAmount\n2026-12-17\tSHOPIFY\t97.00\n", encoding="utf-8-sig")
        report = reconcile_files([self.file([self.rtx()])], bank=[path], options=Options(as_of=date(2027, 1, 1)))
        self.assertEqual(report["payouts"][0]["bank_status"], "matched")

    def test_zip_input(self):
        archive = self.dir / "export.zip"
        content = Path(self.file([self.rtx()])).read_text()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("transactions.csv", content)
            z.writestr("__MACOSX/._transactions.csv", "ignored")
        report = reconcile_files([str(archive)], options=Options(as_of=date(2027, 1, 1)))
        self.assertEqual(report["counts"]["transactions"], 1)

    def test_bad_zip(self):
        path = self.dir / "bad.zip"
        path.write_bytes(b"not a zip")
        with self.assertRaises(InputError):
            reconcile_files([str(path)])

    def test_empty_zip(self):
        path = self.dir / "empty.zip"
        with zipfile.ZipFile(path, "w"):
            pass
        with self.assertRaises(InputError):
            reconcile_files([str(path)])

    def test_malformed_files(self):
        for content in [
            "", "a,b\n1,2\n",
            "Transaction Date,Type,Amount,Payout Status,Amount\n",
            "Transaction Date,Type,Amount,Payout Status\n2026-12-01,charge,1,paid,extra\n",
            'Transaction Date,Type,Amount,Payout Status\n2026-12-01,"charge,1,paid\n',
        ]:
            with self.subTest(content=content), self.assertRaises(InputError):
                reconcile_files([self.file(content)])

    def test_missing_file(self):
        with self.assertRaises(InputError):
            reconcile_files([str(self.dir / "missing.csv")])

    def test_encoding(self):
        path = self.file([self.bank(description="CAFÉ SHOPIFY")], encoding="cp1252")
        tx = self.file([self.rtx()])
        with self.assertRaises(InputError):
            reconcile_files([tx], bank=[path])
        r = reconcile_files([tx], bank=[path], options=Options(as_of=date(2027, 1, 1), encoding="cp1252"))
        self.assertEqual(r["bank"][0]["description"], "CAFÉ SHOPIFY")

    def test_required_currency(self):
        tx = self.rtx(cur="")
        with self.assertRaises(InputError):
            self.run_report([tx])
        r = self.run_report([tx], default_currency="EUR")
        self.assertIn("EUR", r["currencies"])
        with self.assertRaises(InputError):
            self.run_report([self.rtx(cur="dollars")])

    def test_scientific_identifier_rejected(self):
        with self.assertRaisesRegex(InputError, "scientific notation"):
            self.run_report([self.rtx(pid="1.23E+15")])

    def test_optional_fee_and_net(self):
        text = "Transaction Date,Type,Payout Status,Payout Date,Payout ID,Amount,Currency\n2026-12-14,charge,paid,2026-12-16,900001,10.00,USD\n"
        r = reconcile_files([self.file(text)], options=Options(as_of=date(2027, 1, 1)))
        self.assertEqual(r["payouts"][0]["amount"], D("10"))

    def test_incomplete_presentment(self):
        with self.assertRaises(InputError):
            self.run_report([self.rtx(present="10", pcurr="")])


class TransactionTests(Base):
    def test_exact_decimal_breakdown(self):
        tx = [
            self.rtx("0.10", "0.01"),
            self.rtx("0.20", "0.02", order="1002"),
            self.rtx("-0.05", "0", kind="refund"),
            self.rtx("-0.03", "0", kind="reserved_funds", order=""),
        ]
        r = self.run_report(tx)
        b = r["currencies"]["USD"]
        self.assertEqual(b["charges"], D(".30"))
        self.assertEqual(b["fees"], D("-.03"))
        self.assertEqual(b["net"], D(".19"))
        self.assertEqual(b["reserves"], D("-.03"))

    def test_imbalance(self):
        r = self.run_report([self.rtx(net="96.00")])
        self.assertCode(r, "transaction_imbalance")
        self.assertEqual(r["payouts"][0]["amount"], D("96"))
        self.assertEqual(sum(j["debit"] for j in r["journal"]), sum(j["credit"] for j in r["journal"]))

    def test_unknown_type_and_status(self):
        r = self.run_report([self.rtx(kind="mystery"), self.rtx(order="1002", pid="900002", status="weird")])
        self.assertCode(r, "unknown_transaction_type")
        self.assertCode(r, "unknown_status")

    def test_unexpected_sign(self):
        self.assertCode(self.run_report([self.rtx("10", "0", kind="refund")]), "unexpected_sign")

    def test_inconsistent_payout(self):
        r = self.run_report([self.rtx(), self.rtx(order="1002", pday="2026-12-17", status="failed")])
        self.assertCode(r, "inconsistent_payout_date")
        self.assertCode(r, "inconsistent_payout_status")

    def test_mixed_currencies(self):
        r = self.run_report([self.rtx(), self.rtx(order="1002", cur="EUR")])
        self.assertCode(r, "mixed_payout_currency")
        self.assertEqual(set(r["currencies"]), {"USD", "EUR"})
        self.assertEqual(r["currencies"]["EUR"]["net"], D("97"))
        self.assertEqual(len({p["id"] for p in r["payouts"]}), 2)

    def test_pending_and_aged(self):
        tx = [
            self.rtx(status="pending", pid="", pday="", kind="charge"),
            self.rtx(status="pending", pid="", pday="2027-01-04", day="2026-12-31", order="1002"),
        ]
        r = self.run_report(tx, bank=[self.bank()])
        self.assertEqual(r["payouts"], [])
        self.assertEqual(r["currencies"]["USD"]["transaction_status"]["pending"], D("194"))
        aged = [i for i in r["issues"] if i["code"] == "aged_pending_transaction"]
        self.assertEqual(len(aged), 1)
        self.assertEqual(r["journal"], [])

    def test_overlap_preserves_multiplicity(self):
        a = self.file([self.rtx(), self.rtx()])
        b = self.file([self.rtx(), self.rtx(), self.rtx()])
        r = reconcile_files([a, b])
        self.assertEqual(r["counts"]["transactions"], 3)
        self.assertCode(r, "overlap_removed")
        self.assertCode(r, "identical_transaction")
        kept = reconcile_files([a, b], options=Options(keep_duplicates=True))
        self.assertEqual(kept["counts"]["transactions"], 5)

    def test_overlap_with_different_columns(self):
        a = self.file([self.rtx()])
        extra = self.rtx()
        extra["Checkout"] = "123"
        b = self.file([extra])
        r = reconcile_files([a, b])
        self.assertEqual(r["counts"]["transactions"], 1)

    def test_distinct_extra_fields_prevent_dedup(self):
        a, b = self.rtx(), self.rtx()
        a["Checkout"], b["Checkout"] = "123", "456"
        r = reconcile_files([self.file([a]), self.file([b])])
        self.assertEqual(r["counts"]["transactions"], 2)

    def test_monthly_and_future(self):
        r = self.run_report([self.rtx(day="2026-11-30"), self.rtx(day="2027-01-02", order="1002")])
        self.assertEqual([m["month"] for m in r["monthly"]], ["2026-11", "2027-01"])
        self.assertCode(r, "transaction_after_as_of")

    def test_grouped_without_payout_id(self):
        r = self.run_report([self.rtx(pid=""), self.rtx(order="1002", pid="")])
        self.assertEqual(len(r["payouts"]), 1)
        self.assertEqual(r["payouts"][0]["amount"], D("194"))


class SummaryTests(Base):
    def test_matching_summary(self):
        r = self.run_report(payouts=[self.summary()], bank=[self.bank(description="TRANSFER REF-100")])
        self.assertEqual(r["counts"]["error"], 0)
        self.assertEqual(r["payouts"][0]["match_method"], "reference")

    def test_summary_mismatch(self):
        r = self.run_report(payouts=[self.summary(total="98.00", status="failed")])
        self.assertCode(r, "payout_total_mismatch")
        self.assertCode(r, "payout_status_mismatch")

    def test_summary_by_id(self):
        r = self.run_report(payouts=[self.summary(pid="900001", day="2026-12-17")])
        self.assertCode(r, "payout_date_mismatch")

    def test_unmatched_summaries(self):
        r = self.run_report(payouts=[self.summary(day="2026-12-18")])
        self.assertCode(r, "missing_payout_summary")
        self.assertCode(r, "missing_payout_transactions")
        self.assertEqual(len(r["payouts"]), 2)

    def test_same_day_payouts(self):
        tx = [self.rtx(), self.rtx("50", "1", pid="900002", order="1002")]
        r = self.run_report(tx, payouts=[self.summary(total="49.00", ref="REF-200"), self.summary()])
        self.assertEqual(r["counts"]["error"], 0)
        self.assertEqual([p["reference"] for p in r["payouts"]], ["REF-100", "REF-200"])

    def test_date_group_split_into_summaries(self):
        tx = [self.rtx(pid=""), self.rtx("50", "1", pid="", order="1002")]
        r = self.run_report(tx, payouts=[self.summary(total="49.00", ref="REF-200"), self.summary()],
                            bank=[self.bank(), self.bank("49.00")])
        self.assertEqual(r["counts"]["error"], 0)
        self.assertEqual([p["bank_status"] for p in r["payouts"]], ["matched", "matched"])
        self.assertEqual(r["journal"], [])

    def test_summary_overlap(self):
        tx = self.file([self.rtx()])
        p = self.file([self.summary()])
        r = reconcile_files([tx], payouts=[p, p])
        self.assertEqual(len(r["payouts"]), 1)
        self.assertCode(r, "overlap_removed")

    def test_business_entities_separate(self):
        a, b = self.rtx(), self.rtx(order="1002", pid="900002")
        a["Business Entity ID"], b["Business Entity ID"] = "A", "B"
        p, q = self.summary(), self.summary(ref="REF-200")
        p["Business Entity ID"], q["Business Entity ID"] = "B", "A"
        r = self.run_report([a, b], payouts=[p, q])
        self.assertEqual({x["entity"]: x["reference"] for x in r["payouts"]}, {"A": "REF-200", "B": "REF-100"})


class OrderTests(Base):
    def test_multiline_order_counted_once(self):
        continuation = {k: "" for k in self.order()}
        continuation["Name"] = "#1001"
        r = self.run_report(orders=[self.order(), continuation])
        self.assertEqual(len(r["orders"]), 1)
        self.assertEqual(r["orders"][0]["status"], "matched")
        self.assertEqual(r["counts"]["error"], 0)

    def test_conflicting_order(self):
        with self.assertRaisesRegex(InputError, "conflicting"):
            self.run_report(orders=[self.order(), self.order(total="99")])

    def test_repeated_order_values_in_one_file(self):
        r = self.run_report(orders=[self.order(), self.order(total="100")])
        self.assertEqual(len(r["orders"]), 1)
        self.assertEqual(r["orders"][0]["status"], "matched")

    def test_order_overlap(self):
        tx = self.file([self.rtx()])
        a, b = self.file([self.order()]), self.file([self.order()])
        r = reconcile_files([tx], orders=[a, b])
        self.assertEqual(len(r["orders"]), 1)
        with self.assertRaises(InputError):
            reconcile_files([tx], orders=[a, self.file([self.order(total="99")])])

    def test_missing_payment_and_grace(self):
        r = self.run_report(orders=[self.order(), self.order(name="#1002")])
        self.assertCode(r, "missing_order_payment")
        r = self.run_report(orders=[self.order(), self.order(name="#1002", day="2026-12-31")])
        self.assertCode(r, "order_payment_pending")
        self.assertEqual(r["counts"]["error"], 0)

    def test_other_gateway_and_unpaid(self):
        r = self.run_report(orders=[
            self.order(), self.order(name="#1002", payment="paypal"),
            self.order(name="#1003", status="voided"),
        ])
        self.assertEqual([o["status"] for o in r["orders"]], ["matched", "other_gateway", "not_applicable"])

    def test_partial_captures_and_duplicates(self):
        r = self.run_report([self.rtx("40", "1"), self.rtx("60", "1")], orders=[self.order()])
        self.assertCode(r, "multiple_charges")
        self.assertEqual(r["counts"]["error"], 0)
        r = self.run_report([self.rtx("100", "1"), self.rtx("100", "2")], orders=[self.order()])
        self.assertCode(r, "possible_duplicate_charge")

    def test_refunds_and_failed_refunds(self):
        tx = [
            self.rtx(), self.rtx("-20", "0", kind="refund"),
            self.rtx("-10", "0", kind="refund"),
            self.rtx("10", "0", kind="refund_failure"),
        ]
        r = self.run_report(tx, orders=[self.order(status="partially_refunded", refund="20")])
        self.assertEqual(r["counts"]["error"], 0, r["issues"])
        self.assertEqual(r["orders"][0]["payment_refunded"], D("20"))
        self.assertCode(self.run_report(tx, orders=[self.order()]), "order_refund_mismatch")

    def test_mixed_payment(self):
        o = self.order(total="120", payment="shopify_payments + gift_card")
        r = self.run_report(orders=[o])
        self.assertEqual(r["orders"][0]["status"], "mixed")
        r = self.run_report(orders=[self.order(total="80", payment="shopify_payments + gift_card")])
        self.assertCode(r, "order_charge_mismatch")

    def test_currency_presentment(self):
        tx = [
            self.rtx("90", "2", cur="EUR", present="100", pcurr="USD"),
            self.rtx("-18", "0", kind="refund", cur="EUR", present="20", pcurr="USD"),
        ]
        r = self.run_report(tx, orders=[self.order(refund="20")])
        self.assertEqual(r["orders"][0]["status"], "matched", r["issues"])
        self.assertEqual(r["orders"][0]["comparison"], "presentment")
        self.assertCode(self.run_report([self.rtx(cur="EUR")], orders=[self.order()]), "order_currency_mismatch")

    def test_unknown_order_and_bill(self):
        r = self.run_report([
            self.rtx(), self.rtx("-10", "0", order="999", kind="refund"),
            self.rtx("-5", "0", order="BILL-1", kind="bill payment"),
        ], orders=[self.order()])
        missing = [i["reference"] for i in r["issues"] if i["code"] == "transaction_order_not_found"]
        self.assertEqual(missing, ["999"])

    def test_affixes(self):
        r = self.run_report(orders=[self.order(name="SC-1001-X")], order_prefix="SC-", order_suffix="-X")
        self.assertEqual(r["orders"][0]["status"], "matched")

    def test_order_tolerance(self):
        self.assertCode(self.run_report(orders=[self.order(total="100.01")]), "order_charge_mismatch")
        r = self.run_report(orders=[self.order(total="100.01")], order_tolerance=D(".01"))
        self.assertEqual(r["counts"]["error"], 0)

    def test_unpaid_and_partial(self):
        self.assertCode(self.run_report(orders=[self.order(status="voided")]), "payment_for_unpaid_order")
        r = self.run_report(orders=[self.order(status="partially_paid", total="150")])
        self.assertEqual(r["orders"][0]["status"], "partial")


class BankTests(Base):
    def test_exact_match(self):
        r = self.run_report(bank=[self.bank()])
        self.assertEqual(r["payouts"][0]["match_method"], "exact")
        self.assertEqual(r["currencies"]["USD"]["matched_bank_amount"], D("97"))

    def test_transit_and_missing(self):
        tx = self.file([self.rtx()])
        # Header-only bank export is valid and means no deposits were recorded.
        bank = self.file("Date,Description,Amount\n")
        r = reconcile_files([tx], bank=[bank], options=Options(as_of=date(2026, 12, 23)))
        self.assertEqual(r["payouts"][0]["bank_status"], "in_transit")
        r = reconcile_files([tx], bank=[bank], options=Options(as_of=date(2026, 12, 24)))
        self.assertEqual(r["payouts"][0]["bank_status"], "missing")
        self.assertCode(r, "missing_bank_deposit")

    def test_holiday_extends_window(self):
        r = self.run_report(bank=[self.bank(day="2026-12-24")])
        self.assertEqual(r["payouts"][0]["bank_status"], "missing")
        r = self.run_report(bank=[self.bank(day="2026-12-24")], holidays=(date(2026, 12, 21),))
        self.assertEqual(r["payouts"][0]["bank_status"], "matched")

    def test_early_bank_entry(self):
        bank = [self.bank(day="2026-12-15")]
        self.assertEqual(self.run_report(bank=bank)["payouts"][0]["bank_status"], "missing")
        self.assertEqual(self.run_report(bank=bank, early_days=1)["payouts"][0]["bank_status"], "matched")

    def test_currency_must_match(self):
        r = self.run_report(bank=[self.bank(currency="EUR")])
        self.assertEqual(r["payouts"][0]["bank_status"], "missing")

    def test_reference_priority(self):
        bank = [self.bank(description="SHOPIFY"), self.bank(description="SHOPIFY 900001")]
        r = self.run_report(bank=bank)
        self.assertEqual(r["payouts"][0]["bank_ids"], ["bank-2"])

    def test_conflicting_reference_not_used(self):
        tx = [self.rtx(), self.rtx("50", "1", pid="900002", order="1002")]
        r = self.run_report(tx, bank=[self.bank(description="SHOPIFY 900002")])
        self.assertEqual(r["payouts"][0]["bank_status"], "missing")

    def test_reference_boundaries(self):
        r = self.run_report(bank=[self.bank(description="SHOPIFY 9000019")])
        self.assertEqual(r["payouts"][0]["match_method"], "exact")

    def test_ambiguity(self):
        tx = [self.rtx(), self.rtx(pid="900002", order="1002")]
        r = self.run_report(tx, bank=[self.bank(), self.bank()])
        self.assertCode(r, "ambiguous_bank_match")
        self.assertEqual(len({p["bank_ids"][0] for p in r["payouts"]}), 2)

    def test_maximum_matching(self):
        self.assertEqual(maximum_matching({0: [0, 1], 1: [0]}), {0: 1, 1: 0})
        self.assertEqual(maximum_matching({}), {})
        self.assertEqual(maximum_matching({0: [0], 1: [0], 2: []}), {0: 0})

    def test_global_matching_with_different_windows(self):
        tx = [
            self.rtx(pday="2026-12-16"),
            self.rtx(pday="2026-12-21", pid="900002", order="1002"),
        ]
        r = self.run_report(tx, bank=[self.bank(day="2026-12-21"), self.bank(day="2026-12-17")], bank_days=3)
        self.assertEqual([p["bank_status"] for p in r["payouts"]], ["matched", "matched"])

    def test_combined_deposit(self):
        tx = [self.rtx(), self.rtx("50", "1", pid="900002", order="1002")]
        r = self.run_report(tx, bank=[self.bank("146.00")])
        self.assertEqual([p["match_method"] for p in r["payouts"]], ["combined", "combined"])
        self.assertEqual(r["currencies"]["USD"]["matched_bank_amount"], D("146"))
        r = self.run_report(tx, bank=[self.bank("146.00")], combine=False)
        self.assertEqual([p["bank_status"] for p in r["payouts"]], ["missing", "missing"])

    def test_ambiguous_combination_left_unmatched(self):
        tx = [
            self.rtx("10", "0", pid="900001"),
            self.rtx("20", "0", pid="900002", order="1002"),
            self.rtx("12", "0", pid="900003", order="1003"),
            self.rtx("18", "0", pid="900004", order="1004"),
        ]
        r = self.run_report(tx, bank=[self.bank("30")], max_combine=2)
        self.assertCode(r, "ambiguous_combined_deposit")
        self.assertTrue(all(p["bank_status"] == "missing" for p in r["payouts"]))

    def test_tolerance(self):
        bank = [self.bank("96.75")]
        self.assertEqual(self.run_report(bank=bank)["payouts"][0]["bank_status"], "missing")
        r = self.run_report(bank=bank, tolerance=D(".25"))
        self.assertEqual(r["payouts"][0]["match_method"], "tolerance")
        self.assertCode(r, "bank_amount_difference")

    def test_credit_debit_and_negative_payout(self):
        tx = [self.rtx(), self.rtx("-20", "0", kind="refund", pid="900002")]
        bank = "Date,Description,Credit,Debit\n2026-12-17,SHOPIFY,97.00,\n2026-12-17,SHOPIFY,,20.00\n"
        r = self.run_report(tx, bank=bank)
        self.assertEqual([p["bank_status"] for p in r["payouts"]], ["matched", "matched"])

    def test_invalid_credit_debit(self):
        with self.assertRaises(InputError):
            self.run_report(bank="Date,Credit,Debit\n2026-12-17,10,2\n")

    def test_filter_and_future(self):
        r = self.run_report(
            bank=[self.bank(description="OTHER"), self.bank(day="2027-01-02"), self.bank("5", description="SHOPIFY other")],
            bank_pattern="shopify",
        )
        self.assertEqual([b["status"] for b in r["bank"]], ["ignored", "after_as_of", "unmatched"])
        self.assertCode(r, "unmatched_bank_entry")

    def test_failed_scheduled_zero(self):
        tx = [
            self.rtx(status="failed"),
            self.rtx(status="scheduled", pid="900002", order="1002"),
            self.rtx("0", "0", pid="900003", order="1003"),
        ]
        r = self.run_report(tx, bank=[self.bank()])
        self.assertEqual([p["bank_status"] for p in r["payouts"]], ["failed", "scheduled", "zero"])
        self.assertCode(self.run_report(tx), "failed_payout")

    def test_custom_mapping(self):
        bank = "When,What,Value\n2026-12-17,SHOPIFY,97\n"
        r = self.run_report(bank=bank, bank_map={"date": "When", "description": "What", "amount": "Value"})
        self.assertEqual(r["payouts"][0]["bank_status"], "matched")
        with self.assertRaises(InputError):
            self.run_report(bank=bank, bank_map={"date": "When", "amount": "Value", "reference": "Missing"})

    def test_bank_requires_currency_for_multiple_currencies(self):
        tx = [self.rtx(), self.rtx(cur="EUR", pid="900002", order="1002")]
        bank = "Date,Description,Amount\n2026-12-17,SHOPIFY,97\n"
        with self.assertRaisesRegex(InputError, "bank currency"):
            self.run_report(tx, bank=bank)
        r = self.run_report(tx, bank=bank, bank_currency="EUR")
        self.assertEqual({p["currency"]: p["bank_status"] for p in r["payouts"]}, {"EUR": "matched", "USD": "missing"})


class OutputTests(Base):
    def test_journal_balanced(self):
        tx = [
            self.rtx(), self.rtx("-20", "0", kind="refund"),
            self.rtx("-10", "0", kind="chargeback"),
            self.rtx("-5", "0", kind="reserved_funds", order=""),
            self.rtx("-200", "0", kind="refund", pid="900002"),
        ]
        r = self.run_report(tx)
        journals = {}
        for j in r["journal"]:
            journals.setdefault(j["journal_id"], D("0"))
            journals[j["journal_id"]] += j["debit"] - j["credit"]
        self.assertEqual(len(journals), 2)
        self.assertTrue(all(v == 0 for v in journals.values()))

    def test_render_formats_escape_input(self):
        r = self.run_report(bank=[self.bank("5", description="<script>alert(1)</script>|x")])
        h = render(r, "html", True)
        self.assertNotIn("<script>", h)
        self.assertIn("&lt;script&gt;", h)
        md = render(r, "markdown", True)
        self.assertNotIn("<script>", md)
        self.assertIn("\\|x", md)
        data = json.loads(render(r, "json"))
        self.assertEqual(data["payouts"][0]["amount"], "97.00")
        self.assertIn("Currency totals", render(r))

    def test_cli_exit_codes(self):
        tx = self.file([self.rtx(net="1")])
        code, out, err = self.cli(tx, "--as-of", "2027-01-01", "--format", "json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["counts"]["error"], 1)
        self.assertEqual(self.cli(tx, "--fail-on", "none")[0], 0)
        clean = self.file([self.rtx(kind="unknown")])
        self.assertEqual(self.cli(clean)[0], 0)
        self.assertEqual(self.cli(clean, "--fail-on", "warning")[0], 1)
        self.assertEqual(self.cli(self.dir / "none.csv")[0], 2)

    def test_exports_and_overwrite_protection(self):
        tx = self.file([self.rtx(order="=HYPERLINK(1)")])
        out = self.dir / "export"
        report = self.dir / "report.html"
        orders = self.file([self.order()])
        args = [tx, "--orders", orders, "--export-dir", out, "--format", "html", "-o", report]
        code, stdout, err = self.cli(*args)
        self.assertEqual(code, 1, err)
        self.assertEqual(stdout, "")
        self.assertEqual({p.name for p in out.iterdir()}, {
            "payouts.csv", "issues.csv", "orders.csv", "bank.csv", "monthly.csv", "journal.csv"})
        with (out / "issues.csv").open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertTrue(any(r["reference"] == "'=HYPERLINK(1)" for r in rows))
        self.assertEqual(self.cli(*args)[0], 2)
        self.assertEqual(self.cli(*args, "--force")[0], 1)
        self.assertEqual(self.cli(tx, "-o", tx, "--force")[0], 2)
        self.assertIn("Transaction Date", Path(tx).read_text())

    def test_hardlink_cannot_overwrite_input(self):
        tx = self.file([self.rtx()])
        link = self.dir / "link.csv"
        os.link(tx, link)
        self.assertEqual(self.cli(tx, "-o", link, "--force")[0], 2)

    def test_invalid_options(self):
        tx = self.file([self.rtx()])
        for args in [
            ["--bank-days", "-1"], ["--bank-pattern", "["], ["--tolerance", "-1"],
            ["--bank-map", "bad"], ["--max-combine", "9"], ["--as-of", "bad"],
            ["--default-currency", "US"],
        ]:
            with self.subTest(args=args):
                self.assertEqual(self.cli(tx, *args)[0], 2)

    def test_examples_module(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        cmd = [sys.executable, "-m", "payout_reconcile", "examples/clean/transactions.csv",
               "--payouts", "examples/clean/payouts.csv", "--orders", "examples/clean/orders.csv",
               "--bank", "examples/clean/bank.csv", "--as-of", "2027-01-01"]
        r = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = reconcile_files(
            [str(ROOT / "examples/transactions.csv")],
            payouts=[str(ROOT / "examples/payouts.csv")],
            orders=[str(ROOT / "examples/orders.csv")],
            bank=[str(ROOT / "examples/bank.csv")],
            options=Options(as_of=date(2027, 1, 1)),
        )
        self.assertEqual(r["counts"]["error"], 3)


if __name__ == "__main__":
    unittest.main()
