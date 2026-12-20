"""Isolated Compose services and the worker's test-only control directory."""

import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx

from tests.agent_http import Json
from tests.fixtures_data import SEED

ROOT = Path(__file__).resolve().parents[1]
CLEAN_BASELINE = SEED / "clean" / "baseline_history"


class AgentStack:
    """Operate on a disposable project and preserve its volumes during worker restarts."""

    def __init__(self, controls: Path) -> None:
        self.controls = controls
        self.project = f"sprint1-e2e-{uuid4().hex[:12]}"
        self.env = {
            **os.environ,
            "PLANNING_PORT": "0",
            "AGENT_API_PORT": "0",
            "PHOENIX_PORT": "0",
            "JAEGER_PORT": "0",
            "AGENT_TEST_HOST_CONTROL_DIR": str(controls),
        }
        self.timeout = float(os.getenv("AGENT_TEST_TIMEOUT_SECONDS", "60"))

    def command(self, *args: str, timeout: float = 120) -> str:
        """Run a bounded command and include its output on failure."""
        result = subprocess.run(
            args, cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=timeout, check=False,
        )
        assert result.returncode == 0, (
            f"{' '.join(args)} exited {result.returncode}\n{result.stdout[-4000:]}\n{result.stderr[-4000:]}"
        )
        return result.stdout

    def compose(self, *args: str, timeout: float = 120) -> str:
        """Address only this suite's randomly named Compose project."""
        return self.command(
            "docker", "compose", "-p", self.project, "-f", "planning-api/compose.yaml",
            "-f", "tests/agent-compose.yaml", *args, timeout=timeout,
        )

    def url(self, service: str, port: int) -> str:
        """Read the dynamic loopback binding allocated by Docker."""
        address = self.compose("port", service, str(port)).strip()
        assert address.startswith("127.0.0.1:"), f"Expected loopback-only binding for {service}: {address}"
        return f"http://{address}"

    def seed(self) -> dict[str, str]:
        """Publish the clean fixture and return the accepted version IDs from setup."""
        self.env["PLANNING_API_URL"] = self.url("planning-api", 8000)
        self.env["PLANNING_CLIENT_ID"] = "demo"
        self.env["PLANNING_TECHNICAL_REVIEWER_ID"] = "technical"
        result = self.command(
            "uv", "run", "--locked", "--package", "planning-api", "planning-demo",
            "seed", str(CLEAN_BASELINE), timeout=600,
        )
        return json.loads(result)["versions"]

    def restart_worker(self, *, crash: bool = False) -> None:
        """Restart only the agent worker with unchanged code and state."""
        if crash:
            worker, = self.compose("ps", "--all", "--quiet", "agent-worker").split()
            self.compose("kill", "-s", "SIGKILL", "agent-worker")
            self.command("docker", "container", "start", worker)
        else:
            self.compose("restart", "agent-worker")

    def release(self, token: str, gate: str) -> None:
        """Release a worker gate without consuming its release on replay."""
        (self.controls / f"{token}.{gate}").touch(exist_ok=False)

    def executions(self, token: str, tool: str) -> list[Json]:
        """Read one independent ledger entry per actual test tool invocation."""
        path = self.controls / f"{token}.{tool}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    @contextmanager
    def http(self, service: str, port: int) -> Iterator[httpx.Client]:
        """Connect directly to the isolated service with a bounded HTTP timeout."""
        with httpx.Client(
            base_url=self.url(service, port),
            headers={"X-Client-Id": "demo"},
            timeout=self.timeout,
            trust_env=False,
        ) as client:
            yield client

    @contextmanager
    def running(self) -> Iterator[None]:
        """Start fresh services and remove only this suite's project on exit."""
        services = set(self.command(
            "docker", "compose", "-p", self.project, "-f", "planning-api/compose.yaml", "config", "--services",
        ).split())
        expected = {"planning-api", "planning-worker", "agent-api", "agent-worker", "planning-mcp", "phoenix", "jaeger"}
        assert not (expected - services), f"Sprint 1 Compose services missing: {sorted(expected - services)}"
        try:
            self.compose("up", "--detach", "--build", "--wait", "--wait-timeout", "180", timeout=900)
            yield
        except BaseException as error:
            try:
                logs = self.compose("logs", "--no-color", "--tail", "20", "agent-api", "agent-worker", "planning-mcp")
                error.add_note(logs)
            except (AssertionError, subprocess.SubprocessError) as logs_error:
                error.add_note(f"Could not collect Compose logs: {logs_error}")
            try:
                self.compose("down", "--volumes", "--remove-orphans", "--rmi", "local")
            except (AssertionError, subprocess.SubprocessError) as cleanup_error:
                error.add_note(f"Could not remove project {self.project}: {cleanup_error}")
            raise
        else:
            self.compose("down", "--volumes", "--remove-orphans", "--rmi", "local")
