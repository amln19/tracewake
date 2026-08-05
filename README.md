# Tracewake

[![CI](https://github.com/amln19/tracewake/actions/workflows/ci.yml/badge.svg)](https://github.com/amln19/tracewake/actions/workflows/ci.yml)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**Record a Python agent failure once. Debug it offline.**

Tracewake is a Python library and CLI for debugging AI agents. It records what the model requested, what each tool returned, and what changed on disk. Replay runs your agent code against the recorded responses so you can reproduce a failure, find the first difference after a code change, and test a fix without calling the model again.

## Features

- **Record agent runs** — Capture prompts, replies, tool calls, and the timing of streamed responses. Use Ollama, LM Studio, llama.cpp, or a hosted OpenAI-compatible endpoint.
- **Inspect a run** — Follow a tool request through its arguments, file edits, output, and errors. Drill into one step or save a standalone HTML report.
- **Replay offline** — Reuse recorded model responses, tool results, and runtime inputs. See which steps matched, which were recomputed, and where replay diverged.
- **Verify fixes** — Check proposed file edits without applying them. Rerun a selected tool, such as a test runner, and compare its new result with the recording.
- **Compare runs** — See changes in prompts, replies, tool calls, results, and file edits.
- **Turn failures into regression tests** — Replay recordings in pytest to catch changes in agent behavior.
- **Share recordings** — Preview exports, scan for known credentials, verify file integrity, and import recordings on another machine. Optional hosted reports support team analysis.

## Try the offline demo

Clone the repository and run the demo. It needs Python 3.13+, [uv](https://docs.astral.sh/uv/), and no model server or API key.

```sh
git clone https://github.com/amln19/tracewake.git
cd tracewake
uv sync --locked
uv run python examples/demo.py
```

The [demo](examples/demo.py) records two runs with a scripted model and replays the first. It prints `3 matched, 0 missed`, then compares the runs. The second run adds a weather lookup that fails, so the agent writes an error log instead of a packing note. Both files are written in temporary directories, and the recordings retain their contents.

```text
          BASELINE                                 COMPARISON
------------------------------------------------------------------------------------------
same      1. get_weather → Lisbon                  1. get_weather → Lisbon
added     —                                        2. get_weather → Lisbon, Portugal
changed   2. write_note → trip-notes.txt           3. write_note → error-log.txt
  - {'path': 'trip-notes.txt', 'text': 'Lisbon: 68F and sunny. Pack light clothes.'}
  + {'path': 'error-log.txt', 'text': 'Could not confirm the weather; skipping the packing note.'}
  file edits changed: error-log.txt, trip-notes.txt
  tool result changed
```

<details>
<summary>Inspect the runs yourself</summary>

The demo cleans up its temporary directory on exit. To keep both runs for inspection, record the [example agent](examples/openai_agent.py) in your local store.

```sh
uv run tracewake record --name good -- python examples/openai_agent.py --scenario good
uv run tracewake record --name bad -- python examples/openai_agent.py --scenario bad
uv run tracewake show good
uv run tracewake show good --step 0
uv run tracewake replay good --evidence
```

Step 0 shows the prompt and the model’s request to call `get_weather`. The replay evidence shows which requests matched and which results came from the recording.

</details>

## Connect your agent

Install Tracewake in the same Python environment as your agent.

```sh
pip install "tracewake @ git+https://github.com/amln19/tracewake.git"
```

For the example below, start [Ollama](https://ollama.com/) and run `ollama pull qwen2.5:1.5b`.

Save this as `agent.py`. For another OpenAI-compatible Chat Completions server, change `base_url` and `model`. If needed, pass `api_key=` to `OpenAIChat` from an environment variable.

```python
import tracewake

base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5:1.5b"

with tracewake.record("example") as session:
    chat = tracewake.OpenAIChat(session, model, base_url=base_url)
    prompt = tracewake.Message(role="user", content="Suggest a short name for a weather app.")
    with chat.stream([prompt]) as turn:
        for chunk in turn:
            print(chunk.text_delta, end="", flush=True)
    print()
```

Record, inspect, and replay the run.

```sh
tracewake record --name example -- python agent.py
tracewake show example
tracewake replay example
```

Tracewake saves the recording (a cassette) in `.tracewake/`. Replay trusted scripts only. Direct file access, subprocesses, and native code can still have side effects.

<details>
<summary>Capture tools and file edits</summary>

The CLI captures supported Python inputs like `time.time()`, `random.random()`, and `uuid.uuid4()` automatically. Route tool calls and file access through the recording session.

- **Tools** — Use a model that supports tool calls. Pass definitions with `tools=` and run each request through `session.tools(dispatch).call(turn.call_id, request)`.
- **Files** — Use `session.fs` for reads and writes. Pass `verify_write=` to check a proposed edit during replay.
- **Tests** — Use the `tracewake_cassette` fixture with `PYTHONHASHSEED=0 pytest` to replay a run as a regression test. Add `--tracewake-record=once` to record missing cassettes.

The [coding agent example](examples/coding_agent.py) shows how to check file edits and rerun a test offline with `verify_result`. Run `uv run python examples/coding_agent.py --help` for the recording and replay commands. Choose your server and model with `--url` and `--model`.

</details>

## CLI reference

Use `example` from [Connect your agent](#connect-your-agent). For `good` and `bad`, expand **Inspect the runs yourself** under [Try the offline demo](#try-the-offline-demo) and record both runs.

If you’re working from the cloned repository, prefix each command below with `uv run`.

| Command | Purpose |
| --- | --- |
| `tracewake record --name example -- python agent.py` | Run a program and write a cassette |
| `tracewake ls` | List runs in `.tracewake/` |
| `tracewake show example` | List the steps in a run |
| `tracewake show example --step 0` | Inspect one step |
| `tracewake show example -o report.html` | Write a standalone HTML report |
| `tracewake replay example --evidence` | Replay offline and show what happened at each step |
| `tracewake replay example --strict-endpoint` | Fail if the model server address changes |
| `tracewake diff good bad` | Compare two runs in the terminal |
| `tracewake view good bad -o comparison.html` | Save an HTML comparison |
| `tracewake export example --check -o cassette` | Preview the contents, size, and destination without writing files |
| `tracewake export example -o cassette` | Write a portable recording |
| `tracewake verify cassette` | Check a cassette and its blobs |
| `tracewake import cassette --store other-store` | Load a cassette into another store |

Export checks for known credentials and replaces the entire destination directory if it exists. Review prompts, source code, and tool output before sharing a cassette.

## Hosted reports

Upload a recording with `tracewake remote upload`. Once validation finishes, use `tracewake remote analyze` to generate a timeline for one run or compare two runs. Download the results as HTML or JSON.

The Go control plane saves each job and its pending notification in one PostgreSQL transaction. On AWS, the service publishes notifications to SQS. A Python worker validates recordings and renders reports, which are stored in versioned S3 objects. If a worker’s lease expires, Tracewake can retry the job and rejects any late result from the expired attempt.

```mermaid
flowchart TD
  Agent["Python agent"] --> CLI["tracewake CLI"]
  CLI --> Store["Local cassette"]
  Store --> Inspect["show / diff / HTML"]
  Store --> Replay["Offline replay"]
  Store --> Remote["tracewake remote"]
  Remote -->|Submit jobs| Control["Go control plane"]
  Remote -->|Upload bundles| S3["Amazon S3"]
  Control -->|Store jobs and outbox| Postgres["PostgreSQL"]
  Control -->|Publish notifications| Queue["Amazon SQS"]
  Queue -->|Deliver notifications| Worker["Python worker"]
  Worker -->|Claim jobs and commit results| Control
  S3 -->|Read bundles| Worker
  Worker -->|Write reports| S3
```

## Repository layout

| Folder | What's inside |
| --- | --- |
| [tracewake/](tracewake/) | Python library, CLI, and worker for recording, replaying, and analyzing runs. |
| [controlplane/](controlplane/) | Go service that authenticates clients and workers, queues jobs, and manages retries. |
| [contracts/](contracts/README.md) | Shared API and worker protocols, bundle format, schemas, and database migrations. |
| [contracttest/](contracttest/README.md) | Shared fixtures and Go tests for checking compatibility with Python. |
| [deploy/](deploy/aws/README.md) | Terraform configuration for deploying Tracewake on AWS. |
| [evidence/](evidence/README.md) | Recovery and performance tests for the local control plane and worker. |
| [examples/](examples/) | Offline demo, OpenAI-compatible agent, and coding agent. |
| [scripts/](scripts/local-control-plane) | Launcher for PostgreSQL, the control plane, and the worker without Docker. |
| [tests/](tests/) | Python tests for the library, CLI, worker, and shared contracts. |
| [.github/](.github/workflows/ci.yml) | GitHub Actions workflow for tests, builds, and deployment checks. |

## Development

```sh
uv sync --locked
uv run ruff check .
uv run mypy
PYTHONHASHSEED=0 uv run pytest
```

## License

[MIT](LICENSE)
