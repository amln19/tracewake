# Tracewake contract set

Start here when extending the hosted API, worker protocol, bundle format, or
lifecycle. These files define the boundary between the local Python semantics
and a hosted control plane. Python remains authoritative for bundles, event
interpretation, analysis profiles, and semantic results. The hosted control
plane owns tenant authorization and lifecycle transitions.

Version 1 contains:

* [Bundle format](bundle-v1.md) — deterministic transport bytes and validation limits.
* [Alignment](align-v1.md) — the hosted comparison profile.
* [Timeline](timeline-v1.md) — the hosted single-run report.
* [Public API](public-api-v1.md) — tenant-facing HTTP resources and errors.
* [Worker protocol](worker-protocol-v1.md) — attempt-scoped messages and authentication.
* [Lifecycle](lifecycle-v1.md) — state transitions and [machine-readable rules](lifecycle-v1.json).
* [Persistence](persistence-v1.md) — relational state and [PostgreSQL migrations](postgres/).
* [Threat model](threat-model-v1.md) — tenant, bundle, and worker boundaries.
* [Compatibility](compatibility-v1.md) — version evolution and shared fixtures.
* [JSON Schemas](schemas/v1/) — generated from the Python models.

From the repository root, regenerate schemas with the first command or check
the committed schemas and fixtures with the last two.

```bash
uv run --locked python -m tracewake.contracts --output contracts/schemas/v1
uv run --locked python -m tracewake.contracts --output contracts/schemas/v1 --check
uv run --locked python -m contracttest.generate_fixtures --output contracttest/fixtures/v1 --check
```

Python checks the semantics of the [shared fixtures](../contracttest/fixtures/v1/).
Go checks the transport shape, declared versions,
limits, and lifecycle protocol that the control plane owns.
