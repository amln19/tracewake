# Shared contract fixtures

Python and Go use the same [version 1 fixtures](fixtures/v1/) to check how they handle messages and recording bundles defined by the [hosted contracts](../contracts/README.md).

The [manifest](fixtures/v1/manifest.json) lists each fixture's path, validator, SHA-256 digest, and expected outcome. For rejected inputs, it also specifies the expected error code.

- [Python tests](../tests/test_contract_fixtures.py) validate JSON with the Tracewake models and check archives with the bundle validator.
- [Go tests](go/contracts_test.go) check message fields, protocol versions, and bundle limits.

Both suites verify the digest and compare the validation result with the manifest.
The Go control plane also tests every result envelope against the production
validator, including the generated JSON Schema and canonical bytes.

## Regenerate and check fixtures

Run these commands from the repository root. After changing the [generator](generate_fixtures.py), regenerate the fixtures with the command below. It updates changed files and refuses unexpected files or symlinks. Add a new fixture name for each new case.

```sh
uv run --locked python -m contracttest.generate_fixtures --output contracttest/fixtures/v1
```

To check the committed files without rewriting them and run both suites, use `uv` and [Go](go/go.mod).

```sh
uv run --locked python -m contracttest.generate_fixtures --output contracttest/fixtures/v1 --check
PYTHONHASHSEED=0 uv run --locked pytest tests/test_contract_fixtures.py
go -C contracttest/go test ./...
go -C controlplane test ./internal/workerapi -run TestResultEnvelopeValidationUsesTheVersionedContract
```
