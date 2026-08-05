"""The `examples/` demo is the portability story: an agent using the generic
tool-calling shape, not this repo's own, still gets a comparison.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

DEMO = Path(__file__).parent.parent / "examples" / "demo.py"


def test_the_demo_records_replays_and_compares_runs() -> None:
    result = subprocess.run(
        [sys.executable, str(DEMO)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "3 matched, 0 missed" in result.stdout
    assert "added" in result.stdout
    assert "changed" in result.stdout
