"""Regenerate the fictional December 2026 sample exports."""
import csv
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def write(name, headers, rows):
    with (ROOT / name).open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(headers)
        w.writerows(rows)


# day, type, order, status, payout day, payout id, amount, fee
DATA = [
    ("2026-12-14", "charge", "1001", "paid", "2026-12-16", "900001", "120.00", "3.78"),
    ("2026-12-14", "charge", "1002", "paid", "2026-12-16", "900001", "80.00", "2.62"),
    ("2026-12-15", "charge", "1003", "paid", "2026-12-17", "900002", "60.00", "2.04"),
    ("2026-12-15", "charge", "1004", "paid", "2026-12-18", "900003", "90.00", "2.91"),
    ("2026-12-16", "charge", "1005", "paid", "2026-12-18", "900004", "40.00", "1.46"),
    ("2026-12-17", "refund", "1001", "paid", "2026-12-21", "900005", "-20.00", "0.00"),
    ("2026-12-17", "charge", "1006", "paid", "2026-12-21", "900005", "150.00", "4.65"),
    ("2026-12-17", "reserved_funds", "", "paid", "2026-12-21", "900005", "-15.00", "0.00"),
    ("2026-12-18", "charge", "1007", "paid", "2026-12-22", "900006", "75.00", "2.48"),
    ("2026-12-18", "charge", "1007", "paid", "2026-12-22", "900006", "76.00", "2.50"),
    ("2026-12-30", "charge", "1008", "paid", "2026-12-31", "900007", "55.00", "1.90"),
    ("2026-12-18", "charge", "1009", "pending", "", "", "30.00", "1.17"),
    ("2026-12-31", "charge", "1010", "pending", "2027-01-04", "", "45.00", "1.61"),
]
TX_HEADERS = ["Transaction Date", "Type", "Order", "Card Brand", "Card Source", "Payout Status",
              "Payout Date", "Payout ID", "Available On", "Amount", "Fee", "Net", "Currency"]
ORDER_HEADERS = ["Name", "Financial Status", "Paid at", "Created at", "Currency", "Total",
                 "Refunded Amount", "Payment Method", "Lineitem quantity", "Lineitem name"]
PAYOUT_HEADERS = ["Payout Date", "Status", "Charges", "Refunds", "Adjustments", "Reserved Funds",
                  "Fees", "Total", "Currency", "Bank Reference"]


def transactions(data):
    rows = []
    for day, kind, order, status, pday, pid, amount, fee in data:
        net = Decimal(amount) - Decimal(fee)
        rows.append([day + " 10:00:00 -0600", kind, order, "visa" if order else "", "",
                     status, pday, pid, pday, amount, fee, f"{net:.2f}", "USD"])
    return rows


def payouts(rows):
    groups = {}
    for r in rows:
        if r[7]:
            groups.setdefault(r[7], []).append(r)
    result = []
    for pid, items in groups.items():
        def s(predicate, index):
            return sum((Decimal(r[index]) for r in items if predicate(r)), Decimal("0"))
        result.append([
            items[0][6], "paid",
            f"{s(lambda r: r[1] == 'charge', 9):.2f}",
            f"{s(lambda r: r[1] == 'refund', 9):.2f}",
            f"{s(lambda r: r[1] not in ('charge', 'refund', 'reserved_funds', 'adjustment'), 9) + s(lambda r: r[1] == 'adjustment', 9):.2f}",
            f"{s(lambda r: r[1] == 'reserved_funds', 9):.2f}",
            f"{-s(lambda r: True, 10):.2f}",
            f"{s(lambda r: True, 11):.2f}", "USD", f"SHOP-{pid}",
        ])
    return result


def main():
    tx = transactions(DATA)
    ps = payouts(tx)
    # The summary for this payout disagrees with its exported transactions.
    ps[4][7] = "113.35"
    write("transactions.csv", TX_HEADERS, tx)
    write("payouts.csv", PAYOUT_HEADERS, ps)

    orders = []
    for n, amount in [
        (1001, "120.00"), (1002, "80.00"), (1003, "60.00"), (1004, "90.00"),
        (1005, "40.00"), (1006, "150.00"), (1007, "75.00"), (1008, "55.00"),
        (1009, "30.00"), (1010, "45.00"),
    ]:
        day = next(d[0] for d in DATA if d[2] == str(n) and d[1] == "charge") + " 10:00:00 -0600"
        orders.append([f"#{n}", "partially_refunded" if n == 1001 else "paid", day, day, "USD",
                       amount, "20.00" if n == 1001 else "0.00", "shopify_payments", "1", "Canvas Tote"])
        if n == 1001:
            orders.append(["#1001", "", "", "", "", "", "", "", "1", "Gift Card Sleeve"])
    orders += [
        ["#1011", "paid", "2026-12-18 10:00:00 -0600", "2026-12-18 10:00:00 -0600", "USD",
         "65.00", "0.00", "shopify_payments", "1", "Linen Cap"],
        ["#1012", "paid", "2026-12-19 10:00:00 -0600", "2026-12-19 10:00:00 -0600", "USD",
         "35.00", "0.00", "paypal", "1", "Linen Cap"],
    ]
    write("orders.csv", ORDER_HEADERS, orders)
    write("bank.csv", ["Posting Date", "Description", "Amount", "Currency"], [
        ["2026-12-17", "SHOPIFY TRANSFER SHOP-900001", "193.60", "USD"],
        ["2026-12-18", "SHOPIFY TRANSFER", "57.96", "USD"],
        ["2026-12-21", "SHOPIFY TRANSFER COMBINED", "125.63", "USD"],
        ["2026-12-22", "SHOPIFY TRANSFER", "110.35", "USD"],
        ["2026-12-22", "OFFICE SUPPLIES", "-24.00", "USD"],
        ["2026-12-23", "SHOPIFY TRANSFER SHOP-900006", "146.02", "USD"],
    ])

    clean = transactions(DATA[:2])
    folder = ROOT / "clean"
    folder.mkdir(exist_ok=True)
    write("clean/transactions.csv", TX_HEADERS, clean)
    write("clean/payouts.csv", PAYOUT_HEADERS, payouts(clean))
    clean_orders = [list(orders[0]), list(orders[1]), list(orders[2])]
    clean_orders[0][1] = "paid"
    clean_orders[0][6] = "0.00"
    write("clean/orders.csv", ORDER_HEADERS, clean_orders)
    write("clean/bank.csv", ["Date", "Description", "Credit", "Debit"], [
        ["12/17/2026", "SHOPIFY TRANSFER SHOP-900001", "193.60", ""],
        ["12/17/2026", "SHOPIFY TRANSFER", "", "10.00"],
    ])


if __name__ == "__main__":
    main()
