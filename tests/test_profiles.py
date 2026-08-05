from __future__ import annotations

import pytest

from tracewake import align
from tracewake.contracts import AnalysisProfile


def test_align_v1_parameters_are_frozen() -> None:
    profile = AnalysisProfile(
        name="align-v1", version=1, token_pattern=align._TOKEN.pattern, case="lower", blank_token=".",
        weights={"tool": align.WEIGHT_TOOL, "args": align.WEIGHT_ARGS,
                 "reasoning": align.WEIGHT_REASONING, "files": align.WEIGHT_FILES},
        argument_weights={"target": align.WEIGHT_TARGET, "rest": align.WEIGHT_ARG_REST},
        line_falloff=align.LINE_FALLOFF, gap_open=align.GAP_OPEN, gap_extend=align.GAP_EXTEND,
        score_transform="2*s-1", agreement="tool-args-results",
    )
    assert profile.model_dump(mode="json") == {
        "name": "align-v1",
        "version": 1,
        "token_pattern": "[A-Za-z0-9_./-]+",
        "case": "lower",
        "blank_token": ".",
        "weights": {"tool": 0.45, "args": 0.25, "reasoning": 0.2, "files": 0.1},
        "argument_weights": {"target": 0.7, "rest": 0.3},
        "line_falloff": 50.0,
        "gap_open": -1.0,
        "gap_extend": -0.2,
        "score_transform": "2*s-1",
        "agreement": "tool-args-results",
    }


def _pair() -> tuple[list[align.Step], list[align.Step]]:
    good = [
        align.Step(name="read", args={"path": "src/a.py"}, target="src/a.py", reasoning="inspect guard"),
        align.Step(name="edit", args={"path": "src/a.py", "new": "fixed"}, target="src/a.py", reasoning="apply fix"),
        align.Step(name="test", args={"path": "tests/test_a.py"}, target="tests/test_a.py", reasoning="run tests"),
    ]
    bad = [
        align.Step(name="read", args={"path": "src/a.py"}, target="src/a.py", reasoning="inspect guard"),
        align.Step(name="search", args={"query": "other"}, target="other", reasoning="look elsewhere"),
        align.Step(name="test", args={"path": "tests/test_a.py"}, target="tests/test_a.py", reasoning="run tests"),
    ]
    return good, bad


def test_align_v1_has_a_frozen_golden_alignment() -> None:
    good, bad = _pair()

    score, columns, _ = align.align(good, bad)
    assert columns == [(0, 0), (1, 1), (2, 2)]
    assert score == pytest.approx(1.2)
