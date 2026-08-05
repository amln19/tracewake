"""A disposable Tracewake deployment: PostgreSQL, the control plane, the worker.

The measurements this package publishes have to come from processes that can
be killed, restarted, and starved, so the stack is driven directly rather than
through the documented single command.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REQUIRED = (
    "createdb",
    "git",
    "go",
    "initdb",
    "pg_ctl",
    "pg_isready",
    "pg_dump",
    "pg_restore",
    "psql",
    "uv",
)


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _environment() -> dict[str, str]:
    # A local run must never inherit a deployed bucket, queue or credentials.
    return {key: value for key, value in os.environ.items() if not key.startswith(("TRACEWAKE_", "PG"))}


class StackError(RuntimeError):
    pass


def _wait(condition: Any, seconds: float, description: str, interval: float = 0.2) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(interval)
    raise StackError(f"timed out waiting for {description}")


@dataclass
class Stack:
    root: Path
    repository: Path
    postgres_port: int = 55440
    public_port: int = field(default_factory=_free_port)
    worker_port: int = field(default_factory=_free_port)
    metric_interval: str = "2s"

    postgres_socket: Path = field(init=False)
    control_plane: subprocess.Popen[bytes] | None = field(default=None, init=False)
    worker: subprocess.Popen[bytes] | None = field(default=None, init=False)
    credentials: dict[str, str] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        missing = [command for command in REQUIRED if shutil.which(command) is None]
        if missing:
            raise StackError(f"missing required commands: {', '.join(missing)}")
        self.root.mkdir(parents=True, exist_ok=True)
        # Keep the socket private and within PostgreSQL's Unix socket path limit.
        self.postgres_socket = Path(tempfile.mkdtemp(prefix="tw-pg-", dir="/tmp"))
        self.telemetry_dir = self.root / "telemetry"
        self.telemetry_dir.mkdir(exist_ok=True)

    @property
    def data_dir(self) -> Path:
        return self.root / "postgres"

    @property
    def database_url(self) -> str:
        return f"postgres://tracewake@localhost/tracewake?host={self.postgres_socket}&port={self.postgres_port}&sslmode=disable"

    @property
    def public_url(self) -> str:
        return f"http://127.0.0.1:{self.public_port}"

    @property
    def worker_url(self) -> str:
        return f"http://127.0.0.1:{self.worker_port}"

    def postgres_environment(self) -> dict[str, str]:
        # In particular, PGHOSTADDR can override a socket supplied with -h.
        return {
            **_environment(), "PGHOST": str(self.postgres_socket),
            "PGPORT": str(self.postgres_port), "PGUSER": "tracewake",
        }

    def start_postgres(self) -> None:
        if not (self.data_dir / "PG_VERSION").exists():
            subprocess.run(
                ["initdb", "-D", str(self.data_dir), "-A", "trust", "-U", "tracewake", "--no-locale"],
                env=_environment(),
                check=True,
                capture_output=True,
            )
        subprocess.run(
            [
                "pg_ctl", "-D", str(self.data_dir), "-l", str(self.root / "postgres.log"), "-w",
                "-o", f"-p {self.postgres_port} -k {self.postgres_socket} -c listen_addresses=", "start",
            ],
            check=True,
            capture_output=True,
            env=_environment(),
        )
        _wait(self.postgres_ready, 30, "PostgreSQL")
        if not self.psql("SELECT 1 FROM pg_database WHERE datname='tracewake'", database="postgres").strip():
            subprocess.run(
                ["createdb", "tracewake"], env=self.postgres_environment(), check=True, capture_output=True,
            )

    def postgres_ready(self) -> bool:
        return subprocess.run(
            ["pg_isready", "-d", "postgres"], env=self.postgres_environment(), capture_output=True,
        ).returncode == 0

    def stop_postgres(self, mode: str = "fast") -> None:
        if (self.data_dir / "postmaster.pid").exists():
            subprocess.run(
                ["pg_ctl", "-D", str(self.data_dir), "-m", mode, "-w", "stop"],
                env=_environment(), capture_output=True, check=True,
            )

    def psql(self, statement: str, database: str = "tracewake", allow_failure: bool = False) -> str:
        result = subprocess.run(
            ["psql", "-d", database, "-XtAc", statement],
            env=self.postgres_environment(),
            capture_output=True,
            text=True,
            check=not allow_failure,
        )
        return result.stdout

    def build(self) -> Path:
        binary = self.root / "tracewaked"
        subprocess.run(
            ["go", "build", "-o", str(binary), "./cmd/tracewaked"],
            cwd=self.repository / "controlplane",
            check=True,
            capture_output=True,
        )
        return binary

    def _environment(self) -> dict[str, str]:
        environment = _environment()
        environment.update(
            {
                "TRACEWAKE_DATABASE_URL": self.database_url,
                "TRACEWAKE_ARTIFACT_ROOT": str(self.root / "artifacts"),
                "TRACEWAKE_LISTEN_ADDR": f"127.0.0.1:{self.public_port}",
                "TRACEWAKE_WORKER_LISTEN_ADDR": f"127.0.0.1:{self.worker_port}",
                "TRACEWAKE_BOOTSTRAP_FILE": str(self.root / "credentials.json"),
                "TRACEWAKE_TOKEN_PEPPER": self._secret("tenant"),
                "TRACEWAKE_WORKER_PEPPER": self._secret("worker"),
                "TRACEWAKE_ENVIRONMENT": "evidence",
                "TRACEWAKE_SERVICE_VERSION": "evidence",
                "TRACEWAKE_TELEMETRY_INTERVAL": self.metric_interval,
                "TRACEWAKE_RESULT_SCHEMA": str(
                    self.repository / "contracts" / "schemas" / "v1" / "result-envelope.schema.json"
                ),
            }
        )
        return environment

    def _secret(self, name: str) -> str:
        path = self.root / f"{name}.pepper"
        if not path.exists():
            path.write_text(secrets.token_hex(32), encoding="utf-8")
            path.chmod(0o600)
        return path.read_text(encoding="utf-8")

    def start_control_plane(self) -> None:
        binary = self.root / "tracewaked"
        if not binary.exists():
            self.build()
        with (self.telemetry_dir / "control-plane.jsonl").open("ab") as stream, (self.root / "control-plane.err").open("ab") as errors:
            self.control_plane = subprocess.Popen(
                [str(binary)], env=self._environment(), stdout=stream, stderr=errors, start_new_session=True
            )
        _wait(self.healthy, 60, "the control plane")
        self.credentials = json.loads((self.root / "credentials.json").read_text(encoding="utf-8"))

    def healthy(self) -> bool:
        return ready(self.control_plane, self.public_port, self.worker_port)

    def stop_control_plane(self, kill: bool = False) -> None:
        process = self.control_plane
        self.control_plane = None
        _terminate(process, kill)

    def start_worker(self, build: str = "evidence") -> None:
        # A caller that starts a second worker without stopping the first
        # would otherwise overwrite `self.worker` and leak the original
        # `uv run` process -- silently, since it keeps running with nothing
        # left pointing at it, and `stack.stop()` at the end of a run can then
        # only reap whichever worker `self.worker` currently names.
        self.stop_worker()
        environment = self._worker_environment(build)
        with (self.telemetry_dir / "worker.jsonl").open("ab") as stream, (self.root / "worker.err").open("ab") as errors:
            self.worker = subprocess.Popen(
                ["uv", "run", "--locked", "--project", str(self.repository), "tracewake-worker"],
                env=environment, stdout=stream, stderr=errors, start_new_session=True,
            )

    def _worker_environment(self, build: str) -> dict[str, str]:
        environment = _environment()
        environment.update(
            {
                "TRACEWAKE_WORKER_URL": self.worker_url,
                "TRACEWAKE_WORKER_CREDENTIALS_FILE": str(self.root / "credentials.json"),
                "TRACEWAKE_WORKER_BUILD": build,
                "TRACEWAKE_ENVIRONMENT": "evidence",
                "TRACEWAKE_SERVICE_VERSION": "evidence",
                "TRACEWAKE_RESULT_SCHEMA": str(
                    self.repository / "contracts" / "schemas" / "v1" / "result-envelope.schema.json"
                ),
                "PYTHONUNBUFFERED": "1",
            }
        )
        return environment

    def stop_worker(self, kill: bool = True) -> None:
        process = self.worker
        self.worker = None
        _terminate(process, kill)

    def stop(self) -> None:
        try:
            self.stop_worker()
        finally:
            try:
                self.stop_control_plane()
            finally:
                self.stop_postgres()
                self.postgres_socket.rmdir()

    def dump(self, destination: Path) -> Path:
        subprocess.run(
            ["pg_dump", "-d", "tracewake", "-Fc", "-f", str(destination)],
            env=self.postgres_environment(), check=True, capture_output=True,
        )
        return destination

    def restore(self, source: Path) -> None:
        environment = self.postgres_environment()
        subprocess.run(
            ["psql", "-X", "-d", "postgres", "-c", "DROP DATABASE tracewake WITH (FORCE)"],
            env=environment, check=True, capture_output=True,
        )
        subprocess.run(["createdb", "tracewake"], env=environment, check=True, capture_output=True)
        subprocess.run(
            ["pg_restore", "-d", "tracewake", "--exit-on-error", str(source)],
            env=environment, check=True, capture_output=True,
        )


def ready(process: subprocess.Popen[bytes] | None, *ports: int) -> bool:
    if process is None or process.poll() is not None:
        raise StackError("control plane exited during startup")
    try:
        for port in ports:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=2) as response:
                if response.status != 204:
                    return False
        return True
    except OSError:
        return False


def _terminate(process: subprocess.Popen[bytes] | None, kill: bool) -> None:
    if process is None:
        return
    number = signal.SIGKILL if kill else signal.SIGTERM
    try:
        os.killpg(process.pid, number)
    except (ProcessLookupError, PermissionError):
        if process.poll() is None:
            process.send_signal(number)
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        process.wait(timeout=5)
    return


def wait_for(condition: Any, seconds: float, description: str, interval: float = 0.2) -> Any:
    return _wait(condition, seconds, description, interval)
