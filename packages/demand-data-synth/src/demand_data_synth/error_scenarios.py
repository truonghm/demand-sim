"""Create isolated synthetic CSV fixtures for planning errors E01 through E11."""

import csv
import hashlib
import json
from argparse import ArgumentParser
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from .__main__ import generate_pair
from .config import DEFAULT_SEED
from .csv_output import read_csv
from .tables import FIELDS

BASELINE = "baseline_history"
INCOMING = "incoming_delivery"
SALE_KEY = ("sale_id", "line_id")
ALLOCATION_WINDOW = ("customer_id", "product_id", "effective_from", "effective_to")

type CsvRow = dict[str, str]


class ScenarioError(ValueError):
    """A scenario has no suitable target in the clean data."""


class E01(ScenarioError):
    """Required column absent."""


class E02(ScenarioError):
    """Value has the wrong type."""


class E03(ScenarioError):
    """Required cell blank."""


class E04(ScenarioError):
    """Date uses the wrong format."""


class E05(ScenarioError):
    """Month is out of range."""


class E06(ScenarioError):
    """A transaction key repeats."""


class E07(ScenarioError):
    """Referenced product is absent."""


class E08(ScenarioError):
    """Customer has the wrong facility role."""


class E09(ScenarioError):
    """Supply route links a facility to itself."""


class E10(ScenarioError):
    """Active allocation shares total less than 100 percent."""


class E11(ScenarioError):
    """Incoming sale predates the latest loaded month for its series."""


@dataclass(frozen=True)
class Edit:
    """Replace cells in one CSV record. The header is record 1."""

    record: int
    values: CsvRow
    related_records: tuple[int, ...] = ()


@dataclass(frozen=True)
class DropColumn:
    """Remove one column from the header and all data records."""

    column: str


@dataclass(frozen=True)
class Scenario:
    """Locate a CSV and select its deterministic edit from the clean inputs."""

    partition: str
    table: str
    select: Callable[[Path], Edit | DropColumn | None]


def _records(directory: Path, table: str) -> Iterator[tuple[int, CsvRow]]:
    """Yield CSV record numbers and source values in their original order."""
    yield from enumerate(read_csv(directory, table), start=2)


def _key(row: CsvRow, fields: tuple[str, ...]) -> tuple[str, ...]:
    """Read a compound key in field order."""
    return tuple(row[field] for field in fields)


def _replace_first(table: str, column: str, replacement: Callable[[str], str]) -> Callable[[Path], Edit | None]:
    """Select the first nonempty cell that changes under the replacement."""

    def select(pair: Path) -> Edit | None:
        """Find the first eligible baseline record."""
        for number, row in _records(pair / BASELINE, table):
            original = row[column]
            if original and (value := replacement(original)) != original:
                return Edit(number, {column: value})
        return None

    return select


def _duplicate_sale(pair: Path) -> Edit | None:
    """Copy another transaction key and retain the target row and quantities."""
    rows = _records(pair / BASELINE, "fact_sales_out")
    first = next(rows, None)
    if first is None:
        return None
    source_number, source = first
    for number, row in rows:
        if _key(row, SALE_KEY) != _key(source, SALE_KEY):
            return Edit(number, {field: source[field] for field in SALE_KEY}, (source_number,))
    return None


def _unknown_product(pair: Path) -> Edit | None:
    """Choose a product ID absent from the entire baseline catalog."""
    baseline = pair / BASELINE
    products = {row["product_id"] for row in read_csv(baseline, "dim_product")}
    missing = "SKU-UNKNOWN"
    suffix = 0
    while missing in products:
        suffix += 1
        missing = f"SKU-UNKNOWN-{suffix}"
    for number, row in _records(baseline, "fact_sales_out"):
        if row["product_id"] in products:
            return Edit(number, {"product_id": missing})
    return None


def _wrong_customer_role(pair: Path) -> Edit | None:
    """Use the selling distributor as the customer on one sale."""
    baseline = pair / BASELINE
    roles = {row["facility_id"]: row["facility_type"] for row in read_csv(baseline, "dim_facility")}
    for number, row in _records(baseline, "fact_sales_out"):
        distributor = row["distributor_id"]
        if roles.get(distributor) == "distributor" and roles.get(row["customer_id"]) == "customer":
            return Edit(number, {"customer_id": distributor})
    return None


def _self_link(pair: Path) -> Edit | None:
    """Change a route origin without introducing a duplicate key or tied priority."""
    baseline = pair / BASELINE
    fields = ("origin_id", "destination_id", "product_id")
    keys = {_key(row, fields) for row in read_csv(baseline, "map_supply_route")}
    origins = {
        row["facility_id"] for row in read_csv(baseline, "dim_facility") if row["facility_type"] != "customer"
    }
    for number, row in _records(baseline, "map_supply_route"):
        destination = row["destination_id"]
        if destination in origins and (destination, destination, row["product_id"]) not in keys:
            return Edit(number, {"origin_id": destination})
    return None


def _allocation_shortfall(pair: Path) -> Edit | None:
    """Change 65 to 60 in a 65/35 split with matching effective dates."""
    baseline = pair / BASELINE
    counts: Counter[tuple[str, ...]] = Counter()
    partners: dict[tuple[str, ...], tuple[int, str]] = {}
    for number, row in _records(baseline, "map_distributor_allocation"):
        window = _key(row, ALLOCATION_WINDOW)
        counts[window] += 1
        if row["share_pct"] == "35":
            partners[window] = (number, row["distributor_id"])
    for number, row in _records(baseline, "map_distributor_allocation"):
        window = _key(row, ALLOCATION_WINDOW)
        if row["share_pct"] == "65" and counts[window] == 2 and window in partners:
            partner, distributor = partners[window]
            if distributor != row["distributor_id"]:
                return Edit(number, {"share_pct": "60"}, (partner,))
    return None


def _series(directory: Path) -> Callable[[CsvRow], tuple[str, str, str]]:
    """Build a key function that uses the product's normalized base unit."""
    base_units = {row["product_id"]: row["base_unit"] for row in read_csv(directory, "dim_product")}
    conversions = {(row["product_id"], row["unit"]) for row in read_csv(directory, "map_unit_conversion")}

    def key(row: CsvRow) -> tuple[str, str, str]:
        """Use the same series for convertible pack units of a product."""
        product = row["product_id"]
        if (product, row["unit"]) not in conversions:
            raise ValueError(f"{directory.name}/fact_sales_out.csv: missing conversion for {product}, {row['unit']}")
        return row["customer_id"], product, base_units[product]

    return key


def _early_delivery(pair: Path) -> Edit | None:
    """Choose a covered baseline day before the latest month of the incoming series."""
    baseline, incoming = pair / BASELINE, pair / INCOMING
    baseline_series, incoming_series = _series(baseline), _series(incoming)
    coverage = {
        (row["customer_id"], row["product_id"]): (row["effective_from"], row["effective_to"])
        for row in read_csv(baseline, "coverage")
    }
    latest: dict[tuple[str, str, str], str] = {}
    earliest: dict[tuple[str, str, str, str], str] = {}
    for row in read_csv(baseline, "fact_sales_out"):
        series = baseline_series(row)
        day = row["date"]
        latest[series] = max(latest.get(series, ""), day[:7])
        window = coverage.get((series[0], series[1]))
        if window and window[0] <= day and (not window[1] or day <= window[1]):
            key = (*series, row["distributor_id"])
            earliest[key] = min(earliest.get(key, day), day)
    for number, row in _records(incoming, "fact_sales_out"):
        series = incoming_series(row)
        earlier = earliest.get((*series, row["distributor_id"]))
        if earlier and earlier[:7] < latest[series] <= row["date"][:7]:
            return Edit(number, {"date": earlier})
    return None


SCENARIOS = {
    E01: Scenario(BASELINE, "dim_product", lambda _: DropColumn("product_name")),
    E02: Scenario(BASELINE, "dim_product", _replace_first("dim_product", "shelf_life_days", lambda _: "abc")),
    E03: Scenario(BASELINE, "dim_facility", _replace_first("dim_facility", "facility_name", lambda _: "")),
    E04: Scenario(
        BASELINE, "dim_calendar", _replace_first("dim_calendar", "week_start", lambda day: day.replace("-", "/")),
    ),
    E05: Scenario(BASELINE, "dim_calendar", _replace_first("dim_calendar", "month", lambda _: "13")),
    E06: Scenario(BASELINE, "fact_sales_out", _duplicate_sale),
    E07: Scenario(BASELINE, "fact_sales_out", _unknown_product),
    E08: Scenario(BASELINE, "fact_sales_out", _wrong_customer_role),
    E09: Scenario(BASELINE, "map_supply_route", _self_link),
    E10: Scenario(BASELINE, "map_distributor_allocation", _allocation_shortfall),
    E11: Scenario(INCOMING, "fact_sales_out", _early_delivery),
}


def _rewrite(source: Path, destination: Path, edit: Edit | DropColumn) -> dict[str, object]:
    """Stream a CSV edit and return its ground truth."""
    with source.open(encoding="utf-8", newline="") as input_file, destination.open(
        "w", encoding="utf-8", newline="",
    ) as output_file:
        reader = csv.DictReader(input_file)
        header = reader.fieldnames or []
        if isinstance(edit, DropColumn):
            if edit.column not in header:
                raise ValueError(f"{source}: missing column {edit.column}")
            updated_header = [field for field in header if field != edit.column]
            writer = csv.DictWriter(output_file, updated_header, lineterminator="\n")
            writer.writeheader()
            last = 1
            for last, row in enumerate(reader, start=2):
                del row[edit.column]
                writer.writerow(row)
            return {
                "row_refs": {"first_record": 1, "last_record": last},
                "before": header,
                "after": updated_header,
                "removed_column": edit.column,
                "column_index": header.index(edit.column),
            }

        writer = csv.DictWriter(output_file, header, lineterminator="\n")
        writer.writeheader()
        before = None
        for number, row in enumerate(reader, start=2):
            if number == edit.record:
                before = {field: row[field] for field in edit.values}
                row.update(edit.values)
            writer.writerow(row)
        if before is None:
            raise ValueError(f"{source}: missing CSV record {edit.record}")
        return {
            "row_refs": {"changed_record": edit.record, "related_records": edit.related_records},
            "before": before,
            "after": edit.values,
        }


def _require_pair(pair: Path) -> None:
    """Reject existing scenarios and require all generator CSV files."""
    if (pair / "ground_truth.json").exists():
        raise ValueError(f"Found ground_truth.json in {pair}. Choose the clean pair as input instead of a scenario.")
    missing = [
        f"{partition}/{table}.csv"
        for partition in (BASELINE, INCOMING)
        for table in FIELDS
        if not (pair / partition / f"{table}.csv").is_file()
    ]
    if missing:
        raise ValueError(f"Incomplete clean pair at {pair}. Missing: {', '.join(missing)}")


def create_scenario(
    error: type[ScenarioError], clean_dir: Path, output_dir: Path, seed: int = DEFAULT_SEED,
) -> None:
    """Publish one isolated scenario and its ground truth from synthetic inputs.

    Args:
        error: Exception class that identifies the scenario.
        clean_dir: Existing clean pair or path where the generator will create it.
        output_dir: New directory for the scenario pair and ground truth.
        seed: Seed to use only when the clean pair is absent.
    """
    clean_dir, output_dir = clean_dir.resolve(), output_dir.resolve()
    if clean_dir.is_relative_to(output_dir) or output_dir.is_relative_to(clean_dir):
        raise ValueError("Choose separate directories for the clean pair and the scenario")
    if output_dir.exists():
        raise ValueError(f"Choose a new scenario directory: {output_dir}")
    if not clean_dir.exists():
        generate_pair(seed, clean_dir)
    _require_pair(clean_dir)

    scenario = SCENARIOS[error]
    target = Path(scenario.partition) / f"{scenario.table}.csv"
    try:
        edit = scenario.select(clean_dir)
    except KeyError as exc:
        raise ValueError(f"{error.__name__}: missing field {exc} in the clean CSV inputs") from exc
    if edit is None:
        raise error(f"{error.__name__}: no suitable row in {target}")

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir.parent) as staging:
        output = Path(staging) / "scenario"
        for partition in (BASELINE, INCOMING):
            (output / partition).mkdir(parents=True)
        details = _rewrite(clean_dir / target, output / target, edit)
        for partition in (BASELINE, INCOMING):
            for source in sorted((clean_dir / partition).glob("*.csv")):
                relative = Path(partition) / source.name
                if relative != target:
                    copyfile(source, output / relative)
        with (clean_dir / target).open("rb") as source_file:
            clean_sha256 = hashlib.file_digest(source_file, "sha256").hexdigest()
        ground_truth = {
            "code": error.__name__,
            "file": target.as_posix(),
            **details,
            "reversal": {"replace_with_clean_csv": target.as_posix(), "sha256": clean_sha256},
        }
        (output / "ground_truth.json").write_text(json.dumps(ground_truth, indent=2) + "\n", encoding="utf-8")
        output.rename(output_dir)


def main() -> None:
    """Run the synthetic error scenario CLI."""
    parser = ArgumentParser(description=__doc__)
    codes = {error.__name__: error for error in SCENARIOS}
    parser.add_argument("code", choices=codes)
    parser.add_argument("--clean-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Seed for an absent clean pair")
    args = parser.parse_args()
    try:
        create_scenario(codes[args.code], args.clean_dir, args.output_dir, args.seed)
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Created {args.code} in {args.output_dir}")


if __name__ == "__main__":
    main()
