from __future__ import annotations

import json
from pathlib import Path

CONTRACT = json.loads(
    (Path(__file__).parents[1] / "contracts" / "lifecycle-v1.json").read_text(
        encoding="utf-8"
    )
)


def test_every_transition_has_explicit_preconditions_and_postconditions() -> None:
    names = set()
    states = set(CONTRACT["states"])
    assert set(CONTRACT["terminal_states"]) == {"succeeded", "failed", "cancelled"}
    for transition in CONTRACT["transitions"]:
        assert transition["name"] not in names
        names.add(transition["name"])
        assert transition["preconditions"]
        assert transition["postconditions"]
        assert all(state is None or state in states for state in transition["from"])
        assert transition["to"] in states | {"unchanged"}
