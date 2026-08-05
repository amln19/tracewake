import sys
from pathlib import Path

import pytest

from evidence import __main__ as harness
from evidence.stack import Stack


def test_worker_launcher_uses_the_repository_result_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACEWAKE_JOB_QUEUE_URL", "hosted-queue")
    monkeypatch.setenv("TRACEWAKE_WORKER_TOKEN", "hosted-token")
    stack = object.__new__(Stack)
    stack.root = tmp_path
    stack.repository = Path.cwd()
    stack.worker_port = 8091

    environment = stack._worker_environment("test")

    assert "TRACEWAKE_JOB_QUEUE_URL" not in environment
    assert "TRACEWAKE_WORKER_TOKEN" not in environment
    assert environment["TRACEWAKE_RESULT_SCHEMA"] == str(
        Path.cwd() / "contracts" / "schemas" / "v1" / "result-envelope.schema.json"
    )


def test_control_plane_launcher_uses_the_repository_result_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRACEWAKE_ARTIFACT_BUCKET", "hosted-bucket")
    monkeypatch.setenv("TRACEWAKE_JOB_QUEUE_URL", "hosted-queue")
    stack = object.__new__(Stack)
    stack.root = tmp_path
    stack.repository = Path.cwd()
    stack.postgres_port = 55440
    stack.postgres_socket = tmp_path / "postgres"
    stack.public_port = 8090
    stack.worker_port = 8091
    stack.metric_interval = "2s"

    environment = stack._environment()

    assert "TRACEWAKE_ARTIFACT_BUCKET" not in environment
    assert "TRACEWAKE_JOB_QUEUE_URL" not in environment
    assert environment["TRACEWAKE_RESULT_SCHEMA"] == str(
        Path.cwd() / "contracts" / "schemas" / "v1" / "result-envelope.schema.json"
    )


def test_failed_harness_preserves_the_work_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = tmp_path / "existing.txt"
    existing.write_text("keep", encoding="utf-8")

    def fail(*args: object) -> int:
        raise RuntimeError("interrupted")

    monkeypatch.setattr(sys, "argv", ["evidence", "--work", str(tmp_path)])
    monkeypatch.setattr(harness, "run", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        harness.main()
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == "keep"
