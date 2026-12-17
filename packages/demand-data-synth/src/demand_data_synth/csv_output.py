"""Write stable CSV and reconcile the exported planning inputs."""

import csv
import json
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .scenario import DAY
from .tables import FIELDS, Cell, Row

type ControlKey = tuple[str, str, str]


@dataclass
class CsvSink:
    """Send each row directly to its table's buffered CSV writer."""

    writers: dict[str, Callable[[Row], object]]

    def add(self, table: str, *values: Cell) -> None:
        """Write one row in schema order."""
        self.writers[table](values)


@contextmanager
def csv_sink(directory: Path) -> Iterator[CsvSink]:
    """Open one buffered writer per table in a new staging directory."""
    directory.mkdir()
    with ExitStack() as files:
        writers = {}
        for table, fields in FIELDS.items():
            path = directory / f"{table}.csv"
            output = files.enter_context(path.open("w", encoding="utf-8", newline=""))
            writer = csv.writer(output, lineterminator="\n")
            writer.writerow(fields.split())
            writers[table] = writer.writerow
        yield CsvSink(writers)


def read_csv(directory: Path, table: str) -> Iterator[dict[str, str]]:
    """Read source strings, preserving exact IDs and geographic codes."""
    with (directory / f"{table}.csv").open(encoding="utf-8", newline="") as source:
        yield from csv.DictReader(source)


def compare(table: str, key: ControlKey, actual: int, expected: int, count: int) -> None:
    """Apply zero tolerance and identify a mismatch by its contributing key."""
    delta = actual - expected
    if delta:
        raise ValueError(
            f"{table} {key}: actual={actual}, expected={expected}, delta={delta:+d}, matching_rows={count}"
        )


def reconcile(directory: Path) -> int:
    """Recalculate monthly controls and require complete daily evidence for zero totals."""
    conversions = {
        (row["product_id"], row["unit"]): int(row["base_units_per_unit"])
        for row in read_csv(directory, "map_unit_conversion")
    }
    settings = {row["setting"]: row["value"] for row in read_csv(directory, "run_settings")}
    start = date.fromisoformat(json.loads(settings["START_DATE"]))
    end = date.fromisoformat(json.loads(settings["END_DATE"]))
    holdout = json.loads(settings["HOLDOUT_START"])
    incoming = json.loads(settings["INCOMING_START_DATE"])
    dates: set[str] = set()
    for row in read_csv(directory, "dim_calendar"):
        label = row["date"]
        expected_label = "training" if label < holdout else "holdout"
        if label >= incoming:
            expected_label = "incoming"
        if label in dates or row["partition"] != expected_label:
            raise ValueError(f"dim_calendar: duplicate date or incorrect partition on {label}")
        dates.add(label)
    expected_dates = {str(start + DAY * offset) for offset in range((end - start).days + 1)}
    if dates != expected_dates:
        raise ValueError("dim_calendar: unresolved date coverage")
    facilities = {row["facility_id"]: row["facility_type"] for row in read_csv(directory, "dim_facility")}
    distributors = {key for key, kind in facilities.items() if kind == "distributor"}
    stocking = distributors | {key for key, kind in facilities.items() if kind == "warehouse"}
    products = {row["product_id"] for row in read_csv(directory, "dim_product")}

    count = 0
    for kind in ("out", "in"):
        daily: Counter[ControlKey] = Counter()
        monthly: Counter[ControlKey] = Counter()
        matched: Counter[ControlKey] = Counter()
        for row in read_csv(directory, f"fact_sales_{kind}"):
            product = row["product_id"]
            day = row["date"]
            key = (day, row["distributor_id"], product)
            quantity = int(row["quantity"]) * conversions[product, row["unit"]]
            daily[key] += quantity
            monthly[(day[:7] + "-01", *key[1:])] += quantity
        covered: set[ControlKey] = set()
        for row in read_csv(directory, "fact_distributor_balance"):
            key = (row["date"], row["distributor_id"], row["product_id"])
            if key in covered or key[0] not in dates:
                raise ValueError(f"fact_distributor_balance {key}: unresolved daily coverage")
            covered.add(key)
            compare("fact_distributor_balance", key, daily.pop(key, 0), int(row[f"sales_{kind}"]), 1)
            monthly_key = (key[0][:7] + "-01", *key[1:])
            matched[monthly_key] += 1
        months = Counter(day[:7] + "-01" for day in dates)
        expected = {
            (month, distributor, product): days for month, days in months.items()
            for distributor in distributors for product in products
        }
        if daily or matched != expected:
            raise ValueError(f"fact_sales_{kind}: unresolved distributor balance coverage")
        count += check_controls(directory, f"control_sales_{kind}", monthly, matched, "distributor_id")

    closes: Counter[ControlKey] = Counter()
    matched = Counter()
    expected_stock: set[ControlKey] = set()
    for day in dates:
        if (date.fromisoformat(day) + DAY).month != int(day[5:7]):
            expected_stock.update((day[:7] + "-01", site, product) for site in stocking for product in products)
    for row in read_csv(directory, "fact_stock_snapshot"):
        day = date.fromisoformat(row["date"])
        if (day + DAY).month != day.month:
            key = (day.replace(day=1).isoformat(), row["facility_id"], row["product_id"])
            closes[key] = int(row["closing_quantity"]) * conversions[row["product_id"], row["unit"]]
            matched[key] += 1
    if matched.keys() != expected_stock or any(value != 1 for value in matched.values()):
        raise ValueError("fact_stock_snapshot: unresolved month-end coverage")
    return count + check_controls(directory, "control_stock", closes, matched, "facility_id")


def check_controls(
    directory: Path, table: str, actual: Counter[ControlKey], matched: Counter[ControlKey], facility_field: str,
) -> int:
    """Compare controls at their declared grain and detect missing or duplicate rows."""
    seen: set[ControlKey] = set()
    for row in read_csv(directory, table):
        key = (row["date"], row[facility_field], row["product_id"])
        if key in seen or not matched[key]:
            raise ValueError(f"{table} {key}: unresolved control coverage")
        if row["unit"] != "unit":
            raise ValueError(f"{table} {key}: control unit must be the base unit")
        compare(table, key, actual[key], int(row["expected_quantity"]), matched[key])
        seen.add(key)
    if seen != matched.keys():
        raise ValueError(f"{table}: unresolved control coverage for {len(matched.keys() - seen)} keys")
    return len(seen)


def _check_settings(baseline: Path, incoming: Path) -> tuple[str, str, str]:
    """Verify shared settings and return the three dates used at the cutoffs."""
    history, delivery = (
        {row["setting"]: row["value"] for row in read_csv(path, "run_settings")}
        for path in (baseline, incoming)
    )
    for name in sorted((history.keys() | delivery.keys()) - {"START_DATE", "END_DATE"}):
        if history.get(name) != delivery.get(name):
            raise ValueError(f"run_settings: mismatched {name}")
    if "seed" not in history:
        raise ValueError("run_settings: missing seed")
    end = json.loads(history["END_DATE"])
    start = json.loads(delivery["START_DATE"])
    final = json.loads(delivery["END_DATE"])
    if date.fromisoformat(end) + DAY != date.fromisoformat(start):
        raise ValueError("run_settings: reporting periods must be consecutive")
    if (end, start, final) != tuple(
        json.loads(history[name]) for name in ("HISTORY_END_DATE", "INCOMING_START_DATE", "INCOMING_END_DATE")
    ):
        raise ValueError("run_settings: inconsistent reporting bounds")
    return end, start, final


def _check_opening(baseline: Path, incoming: Path, end: str, start: str) -> None:
    """Match every closing quantity to exactly one opening quantity in the same unit."""
    closing = {
        (row["facility_id"], row["product_id"], row["unit"]): int(row["closing_quantity"])
        for row in read_csv(baseline, "fact_stock_snapshot") if row["date"] == end
    }
    for row in read_csv(incoming, "opening_stock"):
        key = (row["facility_id"], row["product_id"], row["unit"])
        if row["date"] != start or closing.pop(key, None) != int(row["opening_quantity"]):
            raise ValueError(f"opening_stock: inconsistent or duplicate opening for {key} on {start}")
    if closing:
        raise ValueError(f"opening_stock: missing opening for {next(iter(closing))} on {start}")


def _check_orders(baseline: Path, incoming: Path, end: str, final: str) -> None:
    """Carry undelivered dispatches forward and check the snapshot at each close."""
    pending: dict[tuple[str, str], tuple[str, ...]] = {}
    fields = ("origin_id", "destination_id", "product_id", "quantity", "unit")
    for directory, cutoff in ((baseline, end), (incoming, final)):
        for row in read_csv(directory, "dispatches"):
            key = (row["order_id"], row["line_id"])
            if key in pending or row["date"] > cutoff or row["date"] >= row["due_date"]:
                raise ValueError(f"dispatches: invalid dispatch {key}")
            if directory == incoming and row["date"] <= end:
                raise ValueError(f"dispatches: dispatch {key} predates incoming period")
            pending[key] = tuple(row[field] for field in fields) + (row["due_date"],)
        for row in read_csv(directory, "receipts"):
            key = (row["order_id"], row["line_id"])
            receipt = tuple(row[field] for field in fields) + (row["date"],)
            if row["date"] > cutoff or pending.pop(key, None) != receipt:
                raise ValueError(f"receipts: unmatched receipt {key}")
        for key, order in pending.items():
            if order[-1] <= cutoff:
                raise ValueError(f"receipts: missing receipt {key} due by {cutoff}")
        expected = pending.copy()
        for row in read_csv(directory, "fact_open_order"):
            key = (row["order_id"], row["line_id"])
            order = tuple(row[field] for field in fields) + (row["due_date"],)
            if row["status"] != "in_transit" or expected.pop(key, None) != order:
                raise ValueError(f"fact_open_order: unexpected order {key} at {cutoff}")
        if expected:
            raise ValueError(f"fact_open_order: missing order {next(iter(expected))} at {cutoff}")


def reconcile_pair(directory: Path) -> tuple[int, int]:
    """Check monthly controls and continuity. Raise ValueError on a discrepancy."""
    baseline = directory / "baseline_history"
    incoming = directory / "incoming_delivery"
    end, start, final = _check_settings(baseline, incoming)
    _check_opening(baseline, incoming, end, start)
    _check_orders(baseline, incoming, end, final)
    for table in ("fact_sales_in", "fact_sales_out"):
        keys: set[tuple[str, str]] = set()
        for source in (incoming, baseline):
            for row in read_csv(source, table):
                key = (row["sale_id"], row["line_id"])
                if key in keys:
                    raise ValueError(f"{table}: duplicate transaction {key}")
                keys.add(key)
        keys.clear()
    return reconcile(baseline), reconcile(incoming)
