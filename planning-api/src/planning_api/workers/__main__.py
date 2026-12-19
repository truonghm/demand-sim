"""Launch the forecast and simulation RQ worker."""

from rq import Queue, SpawnWorker

from ..jobs import redis_connection
from ..storage import migrate


def main() -> None:
    """Subscribe to both calculation queues after applying migrations."""
    migrate()
    redis = redis_connection()
    queues = [Queue(name, connection=redis) for name in ("forecast", "simulation")]
    SpawnWorker(queues, connection=redis).work()


if __name__ == "__main__":
    main()
