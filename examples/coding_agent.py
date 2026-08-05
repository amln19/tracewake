"""A local tool-calling agent working on a disposable Python module.

The deliberately buggy edit adds one to the requested increment. Record it
with a local OpenAI-compatible model, then replay offline:

    tracewake record --name counter -- python examples/coding_agent.py
    tracewake replay counter --evidence
    tracewake replay counter -- python examples/coding_agent.py --fixed
    tracewake replay counter -- python examples/coding_agent.py --check-fix

The last two commands intentionally report mismatches. The first shows the
changed edit and the second shows the test passing instead of failing.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import tracewake
from tracewake.fs import Fs

SOURCE = "def advance(n):\n    return n + {amount}\n"
TEST = """import unittest
from counter import advance

class TestCounter(unittest.TestCase):
    def test_advance(self):
        self.assertEqual(advance(10), 12)
"""
TOOLS = [
    {"name": "read_file", "description": "Read counter.py", "parameters": {"type": "object", "properties": {}}},
    {
        "name": "edit_file", "description": "Edit counter.py using the argument named amount",
        "parameters": {
            "type": "object", "properties": {"amount": {"type": "integer", "description": "Amount to add"}},
            "required": ["amount"],
        },
    },
    {"name": "run_tests", "description": "Run the counter unit test", "parameters": {"type": "object", "properties": {}}},
]


def run(session: tracewake.Session, root: Path, args: argparse.Namespace) -> None:
    fs = session.fs.rooted(root)
    if session.can_record:
        (root / "counter.py").write_text(SOURCE.format(amount=0))
        (root / "test_counter.py").write_text(TEST)
    model = tracewake.OpenAIChat(
        session, args.model, base_url=args.url, tools=TOOLS,
        api_key=os.getenv("TRACEWAKE_MODEL_API_KEY") if session.can_record else None,
    )

    def source(values: dict[str, Any], *, fixed: bool) -> str:
        amount = values.get("amount")
        if type(amount) is not int or not 0 <= amount <= 10:
            raise ValueError("expected an integer between 0 and 10")
        return SOURCE.format(amount=amount if fixed else amount + 1)

    def edit(files: Fs, values: dict[str, Any]) -> None:
        files.write_text("counter.py", source(values, fixed=args.fixed))

    def run_tests() -> tracewake.ToolOutcome:
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "test_counter"], cwd=root,
            capture_output=True, text=True, timeout=15, check=False,
        )
        return tracewake.ToolOutcome(
            content=result.stderr, status="ok" if result.returncode == 0 else "error"
        )

    def check_fix(values: dict[str, Any]) -> tracewake.ToolOutcome:
        # Replay verifies the original edit without writing it. Test the proposed
        # fix separately in this run's disposable directory.
        (root / "counter.py").write_text(source(edit_args, fixed=True))
        (root / "test_counter.py").write_text(TEST)
        return run_tests()

    def dispatch(name: str, values: dict[str, Any]) -> tracewake.ToolOutcome:
        if name == "read_file":
            return tracewake.ToolOutcome(content=fs.read_text("counter.py"))
        if name == "edit_file":
            edit(fs, values)
            return tracewake.ToolOutcome(content="Updated counter.py")
        if name == "run_tests":
            return run_tests()
        raise ValueError(f"unexpected tool {name!r}")

    edit_args: dict[str, Any] = {}
    tools = session.tools(dispatch)
    messages = [tracewake.Message(
        role="system", content="You are a coding agent. Call exactly one requested tool per turn.",
    )]
    for name, prompt in [
        ("read_file", "Call read_file with empty arguments {}."),
        ("edit_file", "Fix advance(n) so it adds 2 to n. Request exactly edit_file with JSON arguments {\"amount\": 2}."),
        ("run_tests", "Call run_tests with empty arguments {}."),
    ]:
        messages.append(tracewake.Message(role="user", content=prompt))
        turn = model.create(messages, temperature=0, max_tokens=256)
        response = turn.response
        if len(response.tool_calls) != 1 or response.tool_calls[0].name != name:
            raise ValueError(f"expected one {name} call, got {response.tool_calls!r} ({response.text})")
        call = response.tool_calls[0]
        if name == "edit_file":
            edit_args = call.args
        outcome = tools.call(
            turn.call_id, call,
            verify_write=edit if name == "edit_file" else None,
            verify_result=check_fix if name == "run_tests" and args.check_fix else None,
        )
        messages.extend([
            tracewake.Message(role="assistant", content=response.text),
            tracewake.Message(role="tool", content=outcome.content, tool_call_id=call.id),
        ])
        print(f"{name}: {outcome.status}")
    print(outcome.content)
    session.outcome(status=outcome.status, test_summary=outcome.content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default="qwen2.5:1.5b")
    parser.add_argument("--url", default="http://127.0.0.1:11434/v1")
    fixes = parser.add_mutually_exclusive_group()
    fixes.add_argument("--fixed", action="store_true", help="Use the corrected edit.")
    fixes.add_argument("--check-fix", action="store_true", help="Replay and test the corrected edit in a temporary directory.")
    args = parser.parse_args()
    if args.check_fix and tracewake.current() is None:
        parser.error("--check-fix requires tracewake replay. See --help for an example.")
    with tempfile.TemporaryDirectory(prefix="tracewake-counter-") as directory:
        with tracewake.record("counter") as session:
            if args.check_fix and not session.can_replay:
                parser.error("--check-fix requires a recorded run")
            try:
                run(session, Path(directory), args)
            except tracewake.ReplayMiss:
                # The CLI prints the first mismatch and a command to inspect it.
                raise
            except (tracewake.TracewakeError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
