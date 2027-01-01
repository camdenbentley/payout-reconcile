# payout-reconcile

Follow every Shopify Payments payout from customer orders to the bank deposit. **payout-reconcile** is an offline command-line tool that compares Shopify order exports, Shopify Payments transactions, payout summaries, and bank statements, then lists the differences that need attention.

It uses only the Python standard library and supports Python 3.9 and later. No Shopify API keys or uploads are required.

## Why this exists

A bank deposit rarely equals a day's sales. Shopify deducts processing fees, refunds, chargebacks, bills, and reserves, and a payout can take several business days to reach the bank. In [a Shopify merchant's reconciliation thread on Reddit](https://www.reddit.com/r/shopify/comments/1ptattu/shopify_credit_card_reconciliation_off_by_135k_in/), the merchant described a $135,000 gap between sales and the credit-card clearing balance even though the bank deposits matched the Shopify payout reports.

payout-reconcile checks each link separately:

- **Orders to payments:** groups multi-line Shopify orders, detects missing charges, possible duplicate charges, and refund discrepancies, and handles partial captures, mixed payment methods, and other gateways such as PayPal.
- **Transactions to payouts:** verifies that each transaction's amount minus its fee equals its net amount, groups transactions by payout, and compares each payout with Shopify's payout summary.
- **Payouts to the bank:** matches bank references and exact amounts, recognizes several payouts combined into one deposit, and flags ambiguous matches. Each bank entry is used only once.
- **Timing:** distinguishes pending funds, payouts in transit, overdue deposits, and failed payouts, taking weekends and bank holidays into account.
- **Bookkeeping:** keeps currencies separate, breaks activity down by month, and exports balanced double-entry journal lines for review.

## Install

```bash
git clone https://github.com/camdenbentley/payout-reconcile.git
cd payout-reconcile
python3 -m pip install .
```

You can also run it without installing by setting `PYTHONPATH=src` and using `python3 -m payout_reconcile`.

## Get your exports

1. In Shopify, open **Finance > Payouts**. Export all transactions for the period, including pending transactions.
2. Optionally export the list of payouts from the same page.
3. Optionally export your orders from **Orders > Export orders**.
4. Optionally download a bank statement as CSV.

Shopify documents the Payments files in [Viewing and exporting Shopify Payments payout details](https://help.shopify.com/en/manual/payments/shopify-payments/payouts/view-details). Include orders from earlier periods if the current payouts contain refunds for those orders, and extend the bank statement a few days beyond the last payout.

Any input can be a CSV file or a ZIP archive containing CSV files, as Shopify uses for large exports.

## Usage

Run the included example from the repository root:

```bash
payout-reconcile examples/transactions.csv --payouts examples/payouts.csv --orders examples/orders.csv --bank examples/bank.csv --as-of 2027-01-01 --bank-pattern shopify
```

Output:

```text
Shopify payout reconciliation

As of 2027-01-01: 13 transactions, 7 payouts, 12 orders, 6 bank entries. 3 errors, 1 warnings, 1 informational notes.

Currency totals
Currency  Charges  Refunds  Fees    Reserves  Net     Matched bank
--------  -------  -------  ------  --------  ------  ------------
USD       821.00   -20.00   -27.12  -15.00    758.88  633.56

Payouts
Payout  Date        Currency  Amount  Status  Bank        Bank entry  Method
------  ----------  --------  ------  ------  ----------  ----------  ---------
900001  2026-12-16  USD       193.60  paid    matched     bank-1      reference
900002  2026-12-17  USD       57.96   paid    matched     bank-2      exact
900003  2026-12-18  USD       87.09   paid    matched     bank-3      combined
900004  2026-12-18  USD       38.54   paid    matched     bank-3      combined
900005  2026-12-21  USD       110.35  paid    matched     bank-4      exact
900006  2026-12-22  USD       146.02  paid    matched     bank-6      reference
900007  2026-12-31  USD       53.10   paid    in_transit

Issues
Severity  Code                       Reference  Currency  Amount  Message
--------  -------------------------  ---------  --------  ------  -----------------------------------------------------------------------------------
error     payout_total_mismatch      900005     USD       3.00    Transaction net 110.35 differs from payout summary 113.35 (examples/payouts.csv:6).
error     possible_duplicate_charge  #1007      USD       76.00   Charged 151.00 across 2 charge(s); order total is 75.00.
error     missing_order_payment      #1011      USD       -65.00  No Shopify Payments transaction was found for this order.
warning   aged_pending_transaction   1009       USD       28.83   Transaction from 2026-12-18 has had no payout for 14 days.

Use --all-issues to show informational notes.
```

The command exits with status 1 because the fictional data contains errors. Payouts 900003 and 900004 arrived together as one bank deposit. The year-end payout 900007 is still within the allowed arrival window.

To run a fully reconciled example:

```bash
payout-reconcile examples/clean/transactions.csv --payouts examples/clean/payouts.csv --orders examples/clean/orders.csv --bank examples/clean/bank.csv --as-of 2027-01-01
```

Only the transaction export is required. For a quick check:

```bash
payout-reconcile examples/transactions.csv --as-of 2027-01-01 --fail-on none
```

Write an HTML report and CSV exports:

```bash
payout-reconcile examples/clean/transactions.csv --payouts examples/clean/payouts.csv --orders examples/clean/orders.csv --bank examples/clean/bank.csv --as-of 2027-01-01 --format html -o report.html --export-dir reconciliation
```

The export directory contains:

| File | Contents |
| --- | --- |
| `payouts.csv` | Each payout and its bank match |
| `issues.csv` | All errors, warnings, and informational notes |
| `orders.csv` | Order-by-order comparison of charges and refunds |
| `bank.csv` | Status of each bank entry |
| `monthly.csv` | Charges, refunds, fees, reserves, and other activity by transaction month and currency |
| `journal.csv` | Balanced journal lines for sent payouts, with the bank matching status |
| `retries.csv` | Failed payouts and their retries; only when retry linking is used |

Reports can also be written as `text`, `json`, or `markdown` with `--format`.

### Merge exports

Pass several transaction files together. The other input options can be repeated:

```bash
payout-reconcile examples/clean/transactions.csv examples/clean/transactions.csv --payouts examples/clean/payouts.csv --as-of 2027-01-01
```

Identical transactions that occur in different files are treated as overlapping exports. Identical rows within a single file are retained, because they can be separate transactions. The merged result keeps the largest number of identical copies found in any one file. Use `--keep-duplicates` if separate files really contain different transactions with identical fields. Bank entries are never automatically deduplicated. If a transaction changed status between two exports, such as from pending to paid, it will not be recognized as the same transaction; use the newer export or remove the older row.

## Bank statement formats

The tool recognizes common column names:

- Date: `Date`, `Posting Date`, `Posted Date`, `Transaction Date`, `Booking Date`, `Value Date`
- Amount: `Amount` or `Transaction Amount`, with deposits positive and withdrawals negative
- Separate credit and debit columns: `Credit`/`Debit`, `Deposit`/`Withdrawal`, or `Money In`/`Money Out`
- Description: `Description`, `Name`, `Memo`, `Details`, `Payee`, `Transaction Description`
- Optional: `Currency` and `Reference`

Comma, semicolon, and tab delimiters are supported, as is a short statement preamble before the header. Use `--bank-pattern shopify` to ignore unrelated bank activity. Without a pattern, all bank entries are considered, and unmatched entries are reported as informational notes.

For custom columns, map each field with `--bank-map FIELD=COLUMN`:

```bash
payout-reconcile examples/clean/transactions.csv --bank examples/custom-bank.csv --bank-map date=When --bank-map description=What --bank-map amount=Value --as-of 2027-01-01 --tolerance 0.50
```

Default dates are ISO 8601 dates or timestamps, and US-style `MM/DD/YYYY`. The calendar date is taken as written, without converting time zones. For other formats, `--date-format` applies to every input file, so use a consistent format across files.

## How matching works

1. **Reference:** a bank description or reference contains the payout's bank reference or payout ID, and the amount, currency, and date fit.
2. **Exact:** currency and amount are identical and the bank date falls within the window. The matcher maximizes the number of one-to-one matches.
3. **Combined:** two or more unmatched payouts, up to three by default, add up exactly to one bank entry. If several combinations fit, nothing is matched automatically.
4. **Tolerance:** if `--tolerance` is greater than zero, remaining small differences can be matched and are flagged as warnings.

The default window starts on the payout date and ends five business days later. A deposit that carries another payout's reference is not assigned to a different payout. Negative payouts can match negative bank withdrawals.

Order numbers match with or without a leading `#`. If an order and its payment use different currencies, the tool uses the presentment amount when its currency matches the order currency. No exchange rates are estimated.

## Failed and retried payouts

When a failed payout is retried, Shopify adds its amount to, or deducts it from, a later payout. Create a CSV file from the details shown for those payouts:

```csv
Failed Payout ID,Retry Payout ID
900001,900002
```

```bash
payout-reconcile examples/transactions.csv --payouts examples/payouts.csv --bank examples/bank.csv --retries retries.csv --as-of 2027-01-01
```

The retry file can also include `Currency` and `Business Entity ID` to distinguish payouts that share an ID. Several failed payouts can be included in one later payout, and a retry that fails again can point to another payout. Negative payouts keep their sign.

Instead of a separate file, add optional columns to the payout summary with a `Payout ID` column: put the later payout's ID in `Retried In Payout ID` on the failed payout, or put the failed payout IDs, separated by semicolons, in `Retry Of` on the later payout.

Use `--link-retries` to infer links. The tool looks for a later payout in the same currency and business entity whose summary differs from its transactions by exactly the failed amount, or a payout with no transactions of its own whose total equals that amount. Only a unique match is linked; ambiguous cases are warnings. Automatic matching links at most one inferred failed payout directly to each later payout.

The carried amount is included when checking the later payout's total and matching it to the bank. The later payout's journal entry includes the original transactions, so sales and fees are recorded once. A failed payout becomes an informational note when its final retry is matched to the bank, or when that retry was sent and no bank statement is supplied. Retries that have not reached the bank remain warnings; if the final retry failed, it remains an error. Retries dated after `--as-of` do not resolve the earlier failure.

These links describe amounts carried forward. The later payout's transaction export should contain only its new transactions, not copies of the failed payout's transactions. Reports and the export directory include a retry history (`retries.csv`) when retry linking is used.

## QuickBooks and Xero exports

Map the generic journal accounts to your own chart of accounts to create files for QuickBooks Online journal entry imports or Xero manual journal imports:

```bash
payout-reconcile examples/clean/transactions.csv --payouts examples/clean/payouts.csv --bank examples/clean/bank.csv --as-of 2027-01-01 --export-dir reconciliation --accounting both --account-map examples/account-map.json
```

`--accounting` accepts `quickbooks`, `xero`, or `both` and writes `quickbooks-journal.csv` and/or `xero-journal.csv` alongside the standard exports. The example mapping uses fictional account names and codes; replace them with your own. QuickBooks uses account names, while Xero uses account codes stored as strings to preserve leading zeros.

The JSON mapping supports:

- `accounts`: required unless `currency_accounts` covers every exported line. Keys are the account names in `journal.csv`. Each value can contain `quickbooks`, `xero`, and an optional `xero_tax_rate`.
- `currency_accounts`: per-currency overrides, for example `"EUR": {"Bank": {"quickbooks": "EUR Checking", "xero": "091"}}`. Specified fields replace the corresponding fields in `accounts`.
- `currencies`: optional list limiting which currencies are included in the accounting files.
- `quickbooks_date_format` and `xero_date_format`: `%Y-%m-%d`, `%m/%d/%Y`, `%d/%m/%Y`, or `%Y/%m/%d`. Defaults are `%m/%d/%Y` for QuickBooks and `%d/%m/%Y` for Xero. Match the format expected by your accounting organization.
- `xero_tax_rate`: default tax rate name exactly as it appears in Xero. Every Xero line needs a default or account-specific tax rate. The export does not calculate additional tax.
- `xero_currency`: the currency expected by your Xero organization. Xero manual journal imports have no currency column, so exporting several currencies to Xero is rejected.
- `xero_tracking`: up to two objects with `name` and `option`, applied to every Xero line.
- `matched_only`: set to `true` to export only payouts matched to a bank entry.

Lines mapped to the same account and tax rate within one journal are combined. Missing mappings and unbalanced journals stop the export before any output is written. Accounting exports also stop when the reconciliation contains errors; review those errors first, or pass `--accounting-allow-errors` to export anyway. Review the resulting files and test a small import before importing a full period.

## Options

| Option | Default | Description |
| --- | --- | --- |
| `--payouts FILE` | none | Payout summary export; repeatable |
| `--retries FILE` | none | CSV linking failed payouts to later retry payouts; repeatable |
| `--link-retries` | off | Automatically link unique failed-payout retries using payout summaries |
| `--orders FILE` | none | Shopify orders export; repeatable |
| `--bank FILE` | none | Bank statement; repeatable |
| `--as-of DATE` | today | Date used to decide whether payments and deposits are overdue, YYYY-MM-DD |
| `--default-currency CODE` | none | Currency for Shopify rows without one |
| `--bank-currency CODE` | inferred | Currency for bank rows without one; inferred when all payouts share a currency |
| `--bank-days N` | 5 | Business days allowed for a payout to reach the bank |
| `--early-days N` | 0 | Calendar days before the payout date on which a bank match is allowed |
| `--order-days N` | 3 | Business-day grace period before a missing order payment is an error |
| `--pending-days N` | 10 | Calendar days before an unassigned transaction is flagged |
| `--holiday DATE` | none | Bank holiday, YYYY-MM-DD; repeatable |
| `--tolerance AMOUNT` | 0 | Allowed difference between a payout and a bank entry |
| `--order-tolerance AMOUNT` | 0 | Allowed difference between an order and its payments or refunds |
| `--bank-pattern REGEX` | none | Case-insensitive filter on bank description and reference |
| `--bank-map FIELD=COLUMN` | none | Custom bank column; fields are date, amount, credit, debit, description, reference, currency |
| `--order-prefix TEXT` | none | Prefix removed from order names before matching |
| `--order-suffix TEXT` | none | Suffix removed from order names before matching |
| `--date-format FORMAT` | automatic | `strptime` format applied to all input dates |
| `--encoding ENCODING` | utf-8-sig | Input encoding, for example cp1252 |
| `--keep-duplicates` | off | Retain identical transactions or payout summaries across files; repeated orders then cause an error |
| `--no-combine` | off | Disable matching of combined payouts |
| `--max-combine N` | 3 | Maximum number of payouts in one combined deposit, from 2 to 5 |
| `--format FORMAT` | text | text, json, markdown, or html |
| `--all-issues` | off | Show informational notes; JSON always includes them |
| `-o, --output FILE` | stdout | Write the report to a file |
| `--export-dir DIR` | none | Write the six CSV files, plus `retries.csv` when retry linking is used |
| `--accounting FORMAT` | none | Also export `quickbooks`, `xero`, or `both` journal files; requires `--account-map` and `--export-dir` |
| `--account-map FILE` | none | JSON chart-of-accounts mapping for accounting exports |
| `--accounting-allow-errors` | off | Allow accounting exports when reconciliation errors exist |
| `--force` | off | Overwrite existing output files; input files are never overwritten |
| `--fail-on LEVEL` | error | Exit with 1 on errors, on warnings and errors (`warning`), or never (`none`) |
| `--version` | | Show the installed version |

Exit codes: **0** no issues at the selected level, **1** reconciliation issues found, **2** invalid input or an error writing output.

## Python API

```python
from datetime import date
from payout_reconcile import Options, reconcile_files

report = reconcile_files(
    ["examples/clean/transactions.csv"],
    payouts=["examples/clean/payouts.csv"],
    orders=["examples/clean/orders.csv"],
    bank=["examples/clean/bank.csv"],
    options=Options(as_of=date(2027, 1, 1)),
)
print(report["currencies"]["USD"]["net"])  # 193.60
print(report["counts"]["error"])           # 0
```

## Limitations and data handling

- This tool supports reconciliation; it does not replace an accountant's review. Journal entries are generic proposals and must be reviewed and mapped to your own chart of accounts, optionally using the QuickBooks and Xero exports. Payouts without transaction-level detail do not produce journal entries.
- Amounts use the signed values exported by Shopify: refunds and deductions are negative. Processing fees in the `Fee` column are normally positive and are shown as negative amounts in summary breakdowns.
- Failed payouts remain errors unless retry links are supplied or `--link-retries` is used.
- The as-of date controls timing checks and excludes later bank entries. It does not remove later Shopify transactions; those transactions are flagged instead.
- Everything runs locally. Reports and CSV exports may still contain order numbers and bank descriptions, so store them as carefully as the original files. Exported CSV text that could be interpreted as a spreadsheet formula is prefixed with an apostrophe.

## Contributing

Run the tests with:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The sample data is fictional and can be regenerated with `python3 examples/generate.py`. Please open an issue with a small anonymized example when reporting a problem, and add tests for changes. Keep the project compatible with Python 3.9 and free of runtime dependencies.

## License

[MIT](LICENSE) © 2027 Camden Bentley
