"""Generate or reconcile the baseline history and incoming delivery CSVs."""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import DEFAULT_SEED, INCOMING_START_DATE
from .csv_output import csv_sink, reconcile_pair
from .simulation import generate
from .tables import PartitionedSink


def generate_pair(seed: int, directory: Path) -> tuple[int, int]:
    """Publish both verified datasets together to a new or empty directory."""
    if directory.exists() and any(directory.iterdir()):
        raise ValueError(f"Choose a new or empty output directory: {directory}")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent) as staging:
        pair = Path(staging) / "pair"
        pair.mkdir()
        with csv_sink(pair / "baseline_history") as baseline, csv_sink(pair / "incoming_delivery") as incoming:
            generate(seed, PartitionedSink(baseline, incoming, INCOMING_START_DATE))
        counts = reconcile_pair(pair)
        pair.replace(directory)
    return counts


def main() -> None:
    """Run the command-line generation or reconciliation workflow."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--reconcile-only", action="store_true")
    args = parser.parse_args()
    if args.reconcile_only:
        baseline_count, incoming_count = reconcile_pair(args.output_dir)
    else:
        baseline_count, incoming_count = generate_pair(args.seed, args.output_dir)
    print(
        f"Reconciled {baseline_count} baseline and {incoming_count} incoming monthly controls "
        "with zero difference. Continuity checks passed."
    )


if __name__ == "__main__":
    main()
