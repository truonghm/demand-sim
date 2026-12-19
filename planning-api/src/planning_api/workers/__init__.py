"""Importable RQ job entry points."""

from ..jobs import run_claimed


def run_job(identity: str, attempt: int) -> None:
    """Run a delivery for a durable planning job and attempt."""
    run_claimed(identity, attempt)
