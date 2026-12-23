"""The `data` task: messy CSV files to clean and summarise into a stated output format."""

import csv
import io
import json
import random
from datetime import date, timedelta

from .tasks import Task

REGIONS = [
    "north",
    "south",
    "east",
    "west",
    "coast",
    "inland",
    "delta",
    "ridge",
    "valley",
    "harbor",
    "plains",
    "lakes",
]
PRODUCTS = ["bolt", "washer", "gasket", "valve", "bracket", "spring"]
DATES = [("%d/%m/%Y", "DD/MM/YYYY"), ("%Y-%m-%d", "YYYY-MM-DD"), ("%b %d, %Y", "Mon DD, YYYY")]
HEADERS = [("Date", "Product", "Units", "Revenue"), ("DAY", "ITEM", "QTY", "AMOUNT")]

FORMAT = """Cleaned files go in clean/, one per raw file with the same name, with the header
`date,product,units,revenue`: ISO dates (YYYY-MM-DD), the product lowercase without padding, units as an
integer, revenue as a number with two decimals and no symbols. No blank lines, no duplicate rows.
The raw headers are either Date,Product,Units,Revenue or DAY,ITEM,QTY,AMOUNT, in that order.

summary.json: one entry per region (the raw file name without .csv) with its total revenue.
products.csv: the header `product,units`, then the total units per product over all regions, by product name.
"""


def _write(rows: list[list]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def generate(seed: int) -> Task:
    rng = random.Random(seed)
    regions = rng.sample(REGIONS, 10)
    files, clean, summary, units = {}, {}, {}, dict.fromkeys(PRODUCTS, 0)
    parts, reference = [], {}
    for region in regions:
        fmt, fmt_name = rng.choice(DATES)
        head = rng.choice(HEADERS)
        day0 = date(2024, 1, 1) + timedelta(days=rng.randint(0, 200))
        keys = rng.sample([(d, p) for d in range(20) for p in PRODUCTS], rng.randint(8, 14))
        truth = []
        for d, product in sorted(keys):
            n, price = rng.randint(1, 60), rng.randint(2, 40) + rng.choice([0, 0.5, 0.25])
            truth.append(((day0 + timedelta(days=d)).isoformat(), product, n, round(n * price, 2)))
        raw = [list(head)]
        for iso, product, n, revenue in truth:
            when = date.fromisoformat(iso).strftime(fmt)
            money = f"${revenue:,.2f}" if rng.random() < 0.5 else f"{revenue:g}"
            raw.append([when, rng.choice([product.upper(), f"  {product} ", product.capitalize()]),
                        f"{n} units" if rng.random() < 0.3 else n, money])  # fmt: skip
        for _ in range(rng.randint(1, 3)):
            raw.insert(rng.randint(2, len(raw)), list(rng.choice(raw[1:])))
        text = _write(raw).replace("\n", "\n\n", 1) if rng.random() < 0.5 else _write(raw)
        files[f"raw/{region}.csv"] = text
        rows = [
            ["date", "product", "units", "revenue"],
            *[[i, p, str(n), f"{r:.2f}"] for i, p, n, r in truth],
        ]
        clean[f"{region}.csv"] = rows
        reference[f"clean/{region}.csv"] = _write(rows)
        summary[region] = round(sum(t[3] for t in truth), 2)
        for _, product, n, _ in truth:
            units[product] += n
        parts.append({
            "title": f"Clean raw/{region}.csv",
            "body": f"Write clean/{region}.csv from raw/{region}.csv as FORMAT.md says. Its dates are {fmt_name}.",
            "deps": [],
        })  # fmt: skip
    products = [["product", "units"], *[[p, str(n)] for p, n in sorted(units.items())]]
    reference["summary.json"] = json.dumps(summary)
    reference["products.csv"] = _write(products)
    parts.append(
        {
            "title": "Write summary.json",
            "body": "Total revenue per region, from the cleaned files.",
            "deps": list(range(1, 11)),
        }
    )
    parts.append({"title": "Write products.csv", "body": "Total units per product, from the cleaned files.", "deps": list(range(1, 11))})  # fmt: skip
    return Task(
        name="data",
        goal="Clean the raw CSV files in raw/ and summarise them, in the format FORMAT.md states. Each task is one output.",
        files={"FORMAT.md": FORMAT, **files},
        parts=parts,
        expected={"clean": clean, "summary": summary, "products": products},
        reference=reference,
    )
