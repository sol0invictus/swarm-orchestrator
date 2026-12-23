"""The `data` task: messy CSV files, each with its own quirks, to clean and summarise into a stated format.

A file's quirks are described only in the `raw/<region>.md` next to it and are drawn independently per
region, so one guessed rule set gets many regions wrong."""

import csv
import io
import json
import random
from datetime import date, timedelta

from .tasks import Task, names

FIRST = [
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
KIND = ["depot", "yard", "hub", "port", "camp", "post", "cross", "fork", "bend", "rise", "mill", "field"]
PRODUCTS = ["bolt", "washer", "gasket", "valve", "bracket", "spring"]
DATES = [("%d/%m/%Y", "DD/MM/YYYY"), ("%Y-%m-%d", "YYYY-MM-DD"), ("%b %d, %Y", "Mon DD, YYYY"),
         ("%m-%d-%y", "MM-DD-YY"), ("%d.%m.%Y", "DD.MM.YYYY"), ("%Y%m%d", "YYYYMMDD")]  # fmt: skip
COLUMNS = ["date", "product", "units", "revenue", "status"]
MEANING = ["the date of the sale", "the product", "the units sold", "the revenue", "the status of the row"]
HEADERS = [("Date", "Product", "Units", "Revenue", "Status"), ("DAY", "ITEM", "QTY", "AMOUNT", "STATE"),
           ("sold_on", "sku", "count", "total", "flag"), ("When", "What", "How many", "Takings", "Note")]  # fmt: skip

FORMAT = """Cleaned files go in clean/, one per raw file with the same name, with the header
`date,product,units,revenue`: ISO dates (YYYY-MM-DD), the product lowercase without padding, units as an
integer count of single items, revenue in dollars as a number with two decimals and no symbols. No blank
lines, no duplicate rows, no cancelled sales.

summary.json: one entry per region (the raw file name without .csv) with its total revenue.
products.csv: the header `product,units`, then the total units per product over all regions, by product name.
"""


def _write(rows: list[list]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def _quirks(rng: random.Random) -> dict:
    cents = rng.random() < 0.4
    return {
        "date": rng.choice(DATES), "head": rng.choice(HEADERS), "dozens": rng.random() < 0.4, "cents": cents,
        "symbol": not cents and rng.random() < 0.5, "thousands": not cents and rng.random() < 0.5,
        "void": rng.random() < 0.5, "dups": rng.choice([0, 0, 2, 3, 4]),
    }  # fmt: skip


def _notes(region: str, q: dict, columns: list[str]) -> str:
    head = dict(zip(COLUMNS, q["head"], strict=True))
    lines = [
        f"Dates are written {q['date'][1]}.",
        "Columns: " + "; ".join(f"`{head[c]}` is {MEANING[COLUMNS.index(c)]}" for c in columns) + ".",
    ]
    lines.append(
        f"`{head['units']}` counts dozens (12 single items each)."
        if q["dozens"]
        else f"`{head['units']}` counts single items."
    )
    money = (
        "whole cents (an integer)"
        if q["cents"]
        else "dollars"
        + (" with a leading $" if q["symbol"] else "")
        + (" and commas as thousands separators" if q["thousands"] else "")
    )
    lines.append(f"`{head['revenue']}` is in {money}.")
    if q["void"]:
        lines.append(f"`{head['status']}` is OK or VOID; a VOID row is a cancelled sale.")
    if q["dups"]:
        lines.append("Some rows appear twice, exactly.")
    return f"# raw/{region}.csv\n\n" + "".join(f"- {line}\n" for line in lines)


def _region(rng: random.Random, region: str) -> tuple[str, str, list[list], float, dict]:
    """The raw file, its notes, the clean rows, the total revenue and the units per product."""
    q = _quirks(rng)
    day0 = date(2024, 1, 1) + timedelta(days=rng.randint(0, 200))
    keys = sorted(rng.sample([(d, p) for d in range(60) for p in PRODUCTS], rng.randint(40, 56)))
    rows, truth = [], []
    for d, product in keys:
        k = rng.randint(1, 8) if q["dozens"] else rng.randint(1, 60)
        units = 12 * k if q["dozens"] else k
        revenue = round(units * (rng.randint(2, 40) + rng.choice([0, 0.5, 0.25])), 2)
        when = day0 + timedelta(days=d)
        void = q["void"] and rng.random() < 0.15
        if not void:
            truth.append([when.isoformat(), product, str(units), f"{revenue:.2f}"])
        money = (
            str(round(revenue * 100))
            if q["cents"]
            else ("$" if q["symbol"] else "") + format(revenue, ",.2f" if q["thousands"] else ".2f")
        )
        rows.append({"date": when.strftime(q["date"][0]), "product": rng.choice([product.upper(), f"  {product} ", product.capitalize()]),
                     "units": k, "revenue": money, "status": "VOID" if void else "OK"})  # fmt: skip
    for _ in range(q["dups"]):
        rows.insert(rng.randint(1, len(rows)), dict(rng.choice(rows)))
    columns = rng.sample(COLUMNS if q["void"] else COLUMNS[:4], 5 if q["void"] else 4)
    head = dict(zip(COLUMNS, q["head"], strict=True))
    raw = _write([[head[c] for c in columns], *[[r[c] for c in columns] for r in rows]])
    units = {p: sum(int(t[2]) for t in truth if t[1] == p) for p in PRODUCTS}
    return raw, _notes(region, q, columns), truth, round(sum(float(t[3]) for t in truth), 2), units


def generate(seed: int, size: int = 1) -> Task:
    rng = random.Random(seed)
    regions = names(rng, FIRST, KIND, 12 * size - 2, "-")
    files, clean, summary, reference, parts = {}, {}, {}, {}, []
    totals = dict.fromkeys(PRODUCTS, 0)
    for region in regions:
        raw, notes, truth, revenue, units = _region(rng, region)
        files[f"raw/{region}.csv"], files[f"raw/{region}.md"] = raw, notes
        clean[f"{region}.csv"] = [["date", "product", "units", "revenue"], *truth]
        reference[f"clean/{region}.csv"] = _write(clean[f"{region}.csv"])
        summary[region] = revenue
        totals = {p: totals[p] + units[p] for p in PRODUCTS}
        parts.append({
            "title": f"Write clean/{region}.csv",
            "body": f"Write clean/{region}.csv from raw/{region}.csv as FORMAT.md says. The file's own quirks are in raw/{region}.md.",
            "deps": [],
        })  # fmt: skip
    products = [["product", "units"], *[[p, str(n)] for p, n in sorted(totals.items())]]
    reference["summary.json"] = json.dumps(summary)
    reference["products.csv"] = _write(products)
    deps = list(range(1, len(regions) + 1))
    parts.append(
        {
            "title": "Write summary.json",
            "body": "Total revenue per region, from the cleaned files.",
            "deps": deps,
        }
    )
    parts.append(
        {
            "title": "Write products.csv",
            "body": "Total units per product, from the cleaned files.",
            "deps": deps,
        }
    )
    return Task(
        name="data",
        goal="Clean the raw CSV files in raw/ and summarise them, in the format FORMAT.md states. Each task is one output.",
        files={"FORMAT.md": FORMAT, **files},
        parts=parts,
        expected={"clean": clean, "summary": summary, "products": products},
        reference=reference,
    )
