"""Render reconciliation reports and spreadsheet-safe CSV files."""
from __future__ import annotations

import csv
import html
import io
import json
from datetime import date
from decimal import Decimal
from typing import Any, List, Sequence

from .core import fmt
from .reconcile import BREAKDOWN


def encode(value: Any) -> Any:
    if isinstance(value, Decimal):
        return fmt(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    return value


def display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(display(v) for v in value)
    if isinstance(value, Decimal):
        return fmt(value)
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _text_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    data = [[display(v).replace("\n", " ") for v in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in data:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    def line(row: Sequence[str]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
    return "\n".join([line(headers), line(["-" * w for w in widths])] + [line(r) for r in data])


def sections(report: dict, all_issues: bool = False) -> List[tuple]:
    cur_rows = []
    for cur, b in report["currencies"].items():
        cur_rows.append([cur, b["charges"], b["refunds"], b["fees"], b["reserves"], b["net"], b["matched_bank_amount"]])
    payouts = [[p["id"], p["date"], p["currency"], p["amount"], p["status"], p["bank_status"],
                p["bank_ids"], p["match_method"]] for p in report["payouts"]]
    issues = [[i["severity"], i["code"], i["reference"], i["currency"], i["amount"], i["message"]]
              for i in report["issues"] if all_issues or i["severity"] != "info"]
    result = [
        ("Currency totals", ["Currency", "Charges", "Refunds", "Fees", "Reserves", "Net", "Matched bank"], cur_rows),
        ("Payouts", ["Payout", "Date", "Currency", "Amount", "Status", "Bank", "Bank entry", "Method"], payouts),
        ("Issues", ["Severity", "Code", "Reference", "Currency", "Amount", "Message"], issues),
    ]
    if report.get("retries"):
        rows = [[r["failed_payout"], r["retry_payout"], r["final_payout"], r["currency"], r["amount"],
                 r["method"], r["status"], r["bank_ids"]] for r in report["retries"]]
        result.insert(2, ("Retried payouts", ["Failed payout", "Retry payout", "Final payout", "Currency",
                                               "Amount", "Link", "Status", "Bank entry"], rows))
    return result


def _summary(report: dict) -> str:
    c = report["counts"]
    return (f"As of {report['as_of'].isoformat()}: {c['transactions']} transactions, {c['payouts']} payouts, "
            f"{c['orders']} orders, {c['bank_entries']} bank entries. "
            f"{c['error']} errors, {c['warning']} warnings, {c['info']} informational notes.")


def _full_sections(report: dict, all_issues: bool) -> List[tuple]:
    result = sections(report, all_issues)
    result.insert(1, ("Monthly activity by transaction date", ["Month", "Currency"] + [k.replace("_", " ").title() for k in BREAKDOWN] + ["Net"],
                      [[m["month"], m["currency"]] + [m[k] for k in BREAKDOWN] + [m["net"]] for m in report["monthly"]]))
    if report["orders"]:
        position = next(i for i, section in enumerate(result) if section[0] == "Payouts") + 1
        result.insert(position, ("Orders", ["Order", "Date", "Currency", "Total", "Charged", "Refunded in order", "Refunded in payments", "Status"],
                          [[o["order"], o["date"], o["currency"], o["total"], o["charged"], o["order_refunded"],
                            o["payment_refunded"], o["status"]] for o in report["orders"]]))
    return result


def render(report: dict, format: str = "text", all_issues: bool = False) -> str:
    if format == "json":
        return json.dumps(encode(report), indent=2, ensure_ascii=False) + "\n"
    if format == "text":
        parts = ["Shopify payout reconciliation", _summary(report)]
        for title, headers, rows in sections(report, all_issues):
            parts.append(title + "\n" + (_text_table(headers, rows) if rows else "None."))
        if not all_issues and report["counts"]["info"]:
            parts.append("Use --all-issues to show informational notes.")
        return "\n\n".join(parts) + "\n"
    if format == "markdown":
        def esc(v: Any) -> str:
            return html.escape(display(v), quote=False).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
        parts = ["# Shopify payout reconciliation", _summary(report)]
        for title, headers, rows in _full_sections(report, all_issues):
            parts.append("## " + title)
            if rows:
                lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
                lines += ["| " + " | ".join(esc(v) for v in row) + " |" for row in rows]
                parts.append("\n".join(lines))
            else:
                parts.append("None.")
        return "\n\n".join(parts) + "\n"
    if format == "html":
        parts = ["""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shopify payout reconciliation</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;margin:2rem auto;padding:0 1rem;max-width:1200px;color:#17202a}
table{border-collapse:collapse;width:100%;font-size:.9rem}th,td{padding:.5rem;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}
th{background:#f1f3f5}.scroll{overflow-x:auto}tr.error{background:#fff0ef}tr.warning{background:#fff8e5}
@media print{body{margin:0;max-width:none}table{font-size:10px}}
</style>
</head>
<body>
<h1>Shopify payout reconciliation</h1>"""]
        parts.append("<p>" + html.escape(_summary(report)) + "</p>")
        for title, headers, rows in _full_sections(report, all_issues):
            parts.append("<h2>" + html.escape(title) + "</h2>")
            if not rows:
                parts.append("<p>None.</p>")
                continue
            parts.append('<div class="scroll"><table><thead><tr>' + "".join("<th>" + html.escape(h) + "</th>" for h in headers) + "</tr></thead><tbody>")
            for row in rows:
                cls = ""
                if title == "Issues" and row[0] in ("error", "warning"):
                    cls = f' class="{row[0]}"'
                parts.append(f"<tr{cls}>" + "".join("<td>" + html.escape(display(v)) + "</td>" for v in row) + "</tr>")
            parts.append("</tbody></table></div>")
        parts.append("</body></html>")
        return "\n".join(parts) + "\n"
    raise ValueError(f"unknown output format {format!r}")


def safe_cell(value: Any) -> str:
    if isinstance(value, Decimal):
        return fmt(value)
    text = display(value)
    if isinstance(value, str):
        stripped = text.lstrip()
        if stripped.startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
            return "'" + text
    return text


def csv_text(rows: List[dict], columns: Sequence[str]) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([safe_cell(row.get(c)) for c in columns])
    return stream.getvalue()


def export_files(report: dict) -> dict:
    activity = BREAKDOWN + ["rounding_difference", "net"]
    files = {
        "payouts.csv": csv_text(report["payouts"], ["id", "date", "currency", "status", "amount", "summary_total",
                                                   "transactions", "reference", "bank_status", "bank_ids", "bank_date",
                                                   "match_method", "bank_deadline", "entity"]),
        "issues.csv": csv_text(report["issues"], ["severity", "code", "reference", "currency", "amount", "message"]),
        "orders.csv": csv_text(report["orders"], ["order", "date", "currency", "payment_method", "total", "charged",
                                                "difference", "order_refunded", "payment_refunded", "status", "comparison"]),
        "bank.csv": csv_text(report["bank"], ["id", "date", "currency", "amount", "description", "status", "payouts", "source"]),
        "monthly.csv": csv_text(report["monthly"], ["month", "currency"] + activity),
        "journal.csv": csv_text(report["journal"], ["journal_id", "date", "currency", "account", "debit", "credit", "bank_status"]),
    }
    if "retries" in report:
        files["retries.csv"] = csv_text(report["retries"], ["failed_payout", "retry_payout", "final_payout",
                                                           "failed_date", "retry_date", "currency", "amount",
                                                           "method", "status", "bank_ids"])
    return files
