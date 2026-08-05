from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Any

import typer

from .bundle import build_bundle, read_bundle_for_upload
from .cassette import export_cassette
from .contracts import REQUIRED_PROFILE
from .store import Store

app = typer.Typer(no_args_is_help=True, help="Use a local or hosted Tracewake control plane.")
URL = Annotated[str, typer.Option("--url", envvar="TRACEWAKE_REMOTE_URL")]
Token = Annotated[str, typer.Option("--token", envvar="TRACEWAKE_TOKEN", hide_input=True)]


def _request(method: str, url: str, token: str, path: str, value: Any = None) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    body = None
    if value is not None:
        body = json.dumps(value, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url.rstrip("/") + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            detail = json.loads(raw)["error"]["message"]
        except (KeyError, TypeError, ValueError):
            detail = f"HTTP {exc.code}"
        raise typer.BadParameter(f"remote request failed: {detail}") from exc
    return None if not raw else json.loads(raw)


@app.command()
def upload(
    run: Annotated[str, typer.Argument(help="Local run ID, cassette name, or existing bundle file.")],
    url: URL = "http://127.0.0.1:8080",
    token: Token = "",
    store: Annotated[Path, typer.Option("--store")] = Path(".tracewake"),
) -> None:
    """Upload and queue mandatory validation for a deterministic bundle."""
    if not token:
        raise typer.BadParameter("pass --token or set TRACEWAKE_TOKEN")
    bundle = Path(run)
    if bundle.is_file():
        _upload_bundle(bundle, url, token)
        return
    db = Store(store)
    try:
        with TemporaryDirectory(prefix="tracewake-upload-") as tmp:
            root = Path(tmp)
            cassette = export_cassette(db, run, root / "cassette")
            _upload_bundle(build_bundle(cassette, root / "run.tar"), url, token)
    finally:
        db.close()


def _upload_bundle(bundle: Path, url: str, token: str) -> None:
    validated, raw = read_bundle_for_upload(bundle, token)
    digest = validated.bundle_digest
    grant = _request("POST", url, token, "/v1/runs/uploads", {"bundle_format_version": 1, "bundle_digest": digest, "bundle_size": len(raw)})
    version = _put_object(grant["upload_url"], grant.get("upload_headers") or {}, raw)
    _request(
        "POST",
        url,
        token,
        f"/v1/runs/uploads/{grant['upload_id']}/complete",
        {"object_version": version, "digest": digest, "size": len(raw)},
    )
    typer.echo(f"uploaded run {grant['run_id']} ({validated.logical_run_digest[:12]})")


def _put_object(upload_url: str, headers: dict[str, str], data: bytes) -> str:
    """Upload bundle bytes through the short-lived grant, never through the API.

    The grant names every header its signature covers; sending anything else
    makes the object store reject the transfer.
    """
    request = urllib.request.Request(upload_url, data=data, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            version = response.headers.get("x-amz-version-id") or response.headers.get("Tracewake-Object-Version")
    except urllib.error.HTTPError as exc:
        raise typer.BadParameter(f"bundle upload failed with HTTP {exc.code}") from exc
    if not version:
        raise typer.BadParameter("object store did not report an immutable object version")
    return version


@app.command("runs")
def runs_(url: URL = "http://127.0.0.1:8080", token: Token = "") -> None:
    """List remote runs."""
    result = _request("GET", url, token, "/v1/runs")
    for run in result["runs"]:
        typer.echo(f"{run['run_id']}  {run['state']:<10}  {run['bundle_digest'][:12]}")


@app.command("delete")
def delete_(run_id: str, url: URL = "http://127.0.0.1:8080", token: Token = "") -> None:
    """Request deletion of a remote run and everything derived from it."""
    _request("DELETE", url, token, f"/v1/runs/{run_id}")
    typer.echo(f"deleted run {run_id}")


@app.command()
def analyze(
    operation: Annotated[str, typer.Argument(help="show or diff")],
    run_ids: Annotated[list[str], typer.Argument()],
    idempotency_key: Annotated[str, typer.Option("--idempotency-key")],
    url: URL = "http://127.0.0.1:8080",
    token: Token = "",
) -> None:
    """Queue an analysis of ready remote runs."""
    if operation not in REQUIRED_PROFILE:
        raise typer.BadParameter("choose show or diff")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Idempotency-Key": idempotency_key}
    value = {"operation": operation, "run_ids": run_ids, "profile": REQUIRED_PROFILE.get(operation)}
    request = urllib.request.Request(url.rstrip("/") + "/v1/jobs", data=json.dumps(value).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        raise typer.BadParameter(f"remote request failed with HTTP {exc.code}") from exc
    typer.echo(f"queued job {result['job_id']}")


@app.command()
def job(job_id: str, url: URL = "http://127.0.0.1:8080", token: Token = "") -> None:
    """Inspect authoritative job state."""
    typer.echo(json.dumps(_request("GET", url, token, f"/v1/jobs/{job_id}"), indent=2))


@app.command()
def artifacts(job_id: str, url: URL = "http://127.0.0.1:8080", token: Token = "") -> None:
    """List the artifacts a finished job committed."""
    for artifact in _request("GET", url, token, f"/v1/jobs/{job_id}")["artifacts"]:
        typer.echo(f"{artifact['artifact_id']}  {artifact['kind']:<17}  {artifact['size']:>10}  {artifact['digest'][:12]}")


@app.command()
def download(
    artifact_id: str,
    out: Annotated[Path, typer.Option("--out", "-o", help="Where to write the artifact.")],
    url: URL = "http://127.0.0.1:8080",
    token: Token = "",
) -> None:
    """Download one artifact and prove its bytes match the recorded identity."""
    reference = _request("GET", url, token, f"/v1/artifacts/{artifact_id}/download")
    expected = reference["size"]
    if type(expected) is not int or expected < 0:
        raise typer.BadParameter("invalid artifact size")
    request = urllib.request.Request(reference["download_url"], method="GET")
    hasher = hashlib.sha256()
    size = 0
    temporary = None
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            with NamedTemporaryFile(dir=out.parent, prefix=".tracewake-download-", delete=False) as staged:
                temporary = Path(staged.name)
                while chunk := response.read(min(1024 * 1024, expected - size + 1)):
                    size += len(chunk)
                    if size > expected:
                        raise typer.BadParameter(f"artifact {artifact_id} exceeded its declared size of {expected} bytes")
                    hasher.update(chunk)
                    staged.write(chunk)
        digest = hasher.hexdigest()
        if digest != reference["digest"] or size != expected:
            raise typer.BadParameter(
                f"artifact {artifact_id} is {size} bytes with digest {digest[:12]}; "
                f"the control plane recorded {expected} bytes with digest {reference['digest'][:12]}"
            )
        temporary.replace(out)
    except OSError as exc:
        raise typer.BadParameter(f"artifact download failed ({type(exc).__name__})") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    typer.echo(f"wrote {out} ({size} bytes, {digest[:12]})")


@app.command()
def cancel(job_id: str, url: URL = "http://127.0.0.1:8080", token: Token = "") -> None:
    """Request cancellation of a remote job."""
    result = _request("POST", url, token, f"/v1/jobs/{job_id}/cancel", {})
    typer.echo(f"job {result['job_id']} is {result['state']}")
