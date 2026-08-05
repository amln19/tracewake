"""The `examples/` demo is the portability story: an agent using the generic
tool-calling shape, not this repo's own, still gets a comparison.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

EXAMPLES = Path(__file__).parent.parent / "examples"


def test_the_demo_records_replays_and_compares_runs() -> None:
    result = subprocess.run(
        [sys.executable, str(EXAMPLES / "demo.py")], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "3 matched, 0 missed" in result.stdout
    assert "added" in result.stdout
    assert "changed" in result.stdout
    assert "file edits changed: error-log.txt, trip-notes.txt" in result.stdout


def test_check_fix_without_replay_does_not_create_a_recording(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(EXAMPLES / "coding_agent.py"), "--check-fix"],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert "requires tracewake replay" in result.stderr
    assert not (tmp_path / ".tracewake").exists()
