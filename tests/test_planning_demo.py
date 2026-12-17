"""End-to-end demonstration of the three planner workflows."""

import os

import httpx
import pytest

from tests.fixtures_data import check_fixture_paths
from tests.planning_http import PlanningHttp
from tests.workflow_planning import forecast_and_compare
from tests.workflows_data import append_delivery, prepare_baseline


@pytest.mark.integration
def test_planning_demo() -> None:
    """Run A, B and C in order, using the accepted inputs from A."""
    check_fixture_paths()
    with httpx.Client(
        base_url=os.getenv("PLANNING_API_URL", "http://127.0.0.1:8000"),
        headers={"X-Client-Id": os.getenv("PLANNING_CLIENT_ID", "demo")},
        timeout=float(os.getenv("PLANNING_HTTP_TIMEOUT_SECONDS", "120")),
        trust_env=False,
    ) as client:
        api = PlanningHttp(client)
        baseline = prepare_baseline(api)
        forecast_and_compare(api, baseline)
        append_delivery(api, baseline)
