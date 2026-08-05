"""Remote commands verify what a hosted deployment hands back."""

from __future__ import annotations

import hashlib
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.request import Request

import pytest
from typer.testing import CliRunner

import tracewake
from tracewake.bundle import build_bundle
from tracewake.remote import app

RESULT = b'{"protocol_version":1,"status":"succeeded"}\n'


def _serve(payload: bytes) -> tuple[HTTPServer, str]:
    """A control plane that hands out a download URL for `payload`."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.endswith("/download"):
                body = json.dumps(
                    {
                        "artifact_id": "a",
                        "download_url": f"http://127.0.0.1:{self.server.server_port}/objects/result",
                        "digest": hashlib.sha256(RESULT).hexdigest(),
                        "size": len(RESULT),
                        "media_type": "application/json",
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                body = payload
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.mark.parametrize("version_header", ["Tracewake-Object-Version", "x-amz-version-id", None])
def test_upload_commits_only_a_versioned_object(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, version_header: str | None,
) -> None:
    with tracewake.record("run", store=tmp_path) as rec:
        rec.outcome(status="ok")
    requests: list[Request] = []

    def send(request: Request, timeout: float) -> io.BytesIO:
        requests.append(request)
        if request.full_url.endswith("/uploads"):
            return io.BytesIO(json.dumps({
                "upload_id": "upload-1",
                "run_id": "remote-run",
                "upload_url": "https://objects.invalid/bundle",
                "upload_headers": {"Content-Type": "application/x-tar"},
            }).encode())
        response = io.BytesIO()
        if request.get_method() == "PUT":
            response.headers = {version_header: "v1"} if version_header else {}
        return response

    monkeypatch.setattr("urllib.request.urlopen", send)
    result = runner.invoke(app, [
        "upload", "run", "--store", str(tmp_path), "--url", "https://api.invalid", "--token", "test-token",
    ])
    declaration, upload = requests[:2]
    assert declaration.full_url == "https://api.invalid/v1/runs/uploads"
    assert declaration.get_header("Authorization") == "Bearer test-token"
    assert upload.get_method() == "PUT"
    assert upload.full_url == "https://objects.invalid/bundle"
    assert upload.get_header("Authorization") is None
    assert upload.get_header("Content-type") == "application/x-tar"
    assert upload.data is not None
    digest = hashlib.sha256(upload.data).hexdigest()
    assert json.loads(declaration.data) == {
        "bundle_format_version": 1, "bundle_digest": digest, "bundle_size": len(upload.data),
    }
    if version_header is None:
        assert result.exit_code != 0
        assert "immutable object version" in result.output
        assert len(requests) == 2
        return
    assert result.exit_code == 0, result.output
    assert "uploaded run remote-run" in result.output
    assert len(requests) == 3
    complete = requests[2]
    assert complete.full_url == "https://api.invalid/v1/runs/uploads/upload-1/complete"
    assert complete.get_header("Authorization") == "Bearer test-token"
    assert json.loads(complete.data) == {"object_version": "v1", "digest": digest, "size": len(upload.data)}


def test_prebuilt_upload_checks_blobs_before_requesting_a_grant(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "test-credential-123"
    store = tmp_path / "store"
    with tracewake.record("run", store=store, redact=False) as rec:
        rec.fs.write_bytes(tmp_path / "data", b"\xff" + secret.encode())
    db = tracewake.Store(store)
    cassette = tracewake.export_cassette(db, "run", tmp_path / "cassette")
    db.close()
    bundle = build_bundle(cassette, tmp_path / "run.tar")
    monkeypatch.setenv("DEMO_API_KEY", secret)
    monkeypatch.setattr("tracewake.remote._request", lambda *args: pytest.fail("unexpected request"))
    result = runner.invoke(app, ["upload", str(bundle), "--token", "t"])
    assert result.exit_code != 0
    assert "known secret" in str(result.exception)
    assert secret not in str(result.exception)


def test_download_writes_an_artifact_whose_bytes_match(tmp_path: Path, runner: CliRunner) -> None:
    server, url = _serve(RESULT)
    try:
        out = tmp_path / "result.json"
        done = runner.invoke(app, ["download", "artifact-1", "-o", str(out), "--url", url, "--token", "t"])
    finally:
        server.shutdown()
        server.server_close()
    assert done.exit_code == 0, done.output
    assert out.read_bytes() == RESULT


@pytest.mark.parametrize("payload", [RESULT + b"tampered", RESULT[:-1], b"x" * len(RESULT)])
def test_download_refuses_bytes_that_contradict_the_recorded_identity(
    tmp_path: Path, runner: CliRunner, payload: bytes,
) -> None:
    server, url = _serve(payload)
    try:
        out = tmp_path / "result.json"
        out.write_bytes(b"previous result")
        done = runner.invoke(app, ["download", "artifact-1", "-o", str(out), "--url", url, "--token", "t"])
    finally:
        server.shutdown()
        server.server_close()
    assert done.exit_code != 0
    assert out.read_bytes() == b"previous result"
    assert list(tmp_path.iterdir()) == [out]


def test_delete_sends_one_deletion_request(runner: CliRunner) -> None:
    seen: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self) -> None:
            seen.append((self.command, self.path))
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = runner.invoke(
            app,
            ["delete", "018f7f28-df62-7bc4-9f45-6e6c32a19484", "--url", f"http://127.0.0.1:{server.server_port}", "--token", "t"],
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.exit_code == 0, result.output
    assert seen == [("DELETE", "/v1/runs/018f7f28-df62-7bc4-9f45-6e6c32a19484")]
    assert "deleted run" in result.output
