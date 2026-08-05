# Tracewake

[![CI](https://github.com/amln19/tracewake/actions/workflows/ci.yml/badge.svg)](https://github.com/amln19/tracewake/actions/workflows/ci.yml)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Record a Python agent run, inspect what happened, and replay it offline.

Agent runs are expensive to repeat and hard to debug after the fact. Tracewake writes the model requests, tool calls, file edits, and selected runtime inputs to a cassette. You can step through that recording, compare two runs, or re-execute the program against the log with the network disabled.

## How it works

1. `tracewake record -- python agent.py` starts the program with Tracewake adapters loaded.
2. Supported model, tool, file, and runtime events are stored under `.tracewake/`.
3. `tracewake show` and `tracewake diff` inspect one run or compare two.
4. `tracewake replay` re-runs the recorded command, serves the cassette, and blocks network access.

```mermaid
flowchart LR
  Agent["Python agent"] --> CLI["tracewake CLI"]
  CLI --> Store["Local cassette"]
  Store --> Inspect["show / diff / HTML"]
  Store --> Replay["Offline replay"]
  Store --> Remote["tracewake remote"]
  Remote --> Control["Go control plane"]
  Control --> Postgres["PostgreSQL"]
  Control --> Worker["Python worker"]
```

Local record, replay, and inspect need only the Python package. The hosted path is optional: a Go service queues analysis jobs, and a Python worker validates cassettes and renders reports.

## Quick start

Clone the repository and run the demo. It needs Python 3.13+, [uv](https://docs.astral.sh/uv/), and no model server or API key.

```sh
git clone https://github.com/amln19/tracewake.git
cd tracewake
uv sync --locked
uv run python examples/demo.py
```

The [demo](examples/demo.py) records two tool-calling runs, replays one from the log, and diffs them. A matching replay prints:

```text
3 matched, 0 missed
```

`tracewake show` lists the recorded steps. Sample output from the demo agent:

```text
$ tracewake show good
3 model calls · 120 input tokens · 36 output tokens
0  fake-1 · tool_use · 20 in / 12 out · 0.0 ms · requested get_weather
1  get_weather · ok · 0.0 ms · 13 B
2  fake-1 · tool_use · 40 in / 12 out · 0.0 ms · requested write_note
3  write_note · ok · 0.0 ms · 28 B
4  fake-1 · end_turn · 60 in / 12 out · 0.0 ms
5  outcome · ok
```

`tracewake show good --step 0` opens one event. `tracewake show good -o report.html` writes a standalone report.

## Installation

Install the CLI from GitHub:

```sh
pip install "tracewake @ git+https://github.com/amln19/tracewake.git"
```

Or with uv:

```sh
uv tool install git+https://github.com/amln19/tracewake.git
```

Then record and replay a local agent:

```sh
tracewake record --name example -- python agent.py
tracewake show example
tracewake replay example
```

A successful replay means the recording was reproduced. If the program or its inputs change, replay stops at the first mismatch and prints a `show --step` command for that point.

## Connect an agent

`OpenAIChat` talks to any OpenAI-compatible Chat Completions server. The default base URL is a local Ollama instance.

```python
import tracewake

with tracewake.record("example") as session:
    chat = tracewake.OpenAIChat(session, "qwen2.5:1.5b")
    prompt = tracewake.Message(role="user", content="Suggest a short name for a weather app.")
    with chat.stream([prompt]) as turn:
        for chunk in turn:
            print(chunk.text_delta, end="", flush=True)
    print()
```

Set `base_url` for LM Studio, llama.cpp, or a hosted `/v1` endpoint. Pass tools with `tools=` and dispatch them through `session.tools(...)`. File edits go through `session.fs`, so replay can check the recorded bytes.

Tracewake records through its adapters. Direct file access, subprocesses, and native code can still have side effects. Replay trusted scripts only.

The [coding agent example](examples/coding_agent.py) records a bad edit, replays the failure offline, and checks a fix against [Ollama](https://ollama.com/).

## Tests

The repository suite is offline:

```sh
PYTHONHASHSEED=0 uv run pytest
```

`tracewake_cassette` replays by default, so a recorded run can stand in as a regression test. Record missing cassettes with `PYTHONHASHSEED=0 pytest --tracewake-record=once`. Library code can do the same with `tracewake.replay("example", strict=True)`.

## CLI

| Command | Purpose |
| --- | --- |
| `tracewake record -- python agent.py` | Run a program and write a cassette |
| `tracewake replay example` | Re-run the recorded command offline |
| `tracewake ls` | List runs in `.tracewake/` |
| `tracewake show example --step 0` | Inspect one step |
| `tracewake show example -o report.html` | Write a standalone HTML report |
| `tracewake diff before after` | Compare two runs |
| `tracewake export example --check` | Preview a cassette and run export checks |
| `tracewake export example -o cassette` | Write a portable recording |
| `tracewake verify cassette` | Check a cassette and its blobs |
| `tracewake import cassette` | Load a cassette into the local store |

Export scans for known credentials. Review prompts, source code, and tool output before sharing a cassette.

## Hosted reports

`tracewake remote` sends cassettes to a control plane. PostgreSQL stores job state. On AWS, SQS delivers work and S3 stores versioned artifacts. Only the current worker attempt can commit a result.

- [Local services](scripts/local-control-plane)
- [AWS deployment](deploy/aws/README.md)
- [API contracts](contracts/README.md)
- [Worker recovery tests](evidence/README.md)

## Development

```sh
uv sync --locked
uv run ruff check .
uv run mypy
PYTHONHASHSEED=0 uv run pytest
```

CI builds the package, checks contract fixtures, tests the Go control plane against PostgreSQL, and validates the Terraform configuration. See [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

## License

[MIT](LICENSE)
