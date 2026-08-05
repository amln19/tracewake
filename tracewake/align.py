"""Trajectory alignment for comparing agent runs.

Uses Gotoh affine-gap alignment over weighted step similarity. The hosted
profile parameters are defined here and must change only with a new profile.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import zip_longest
from typing import Any

from .events import (
    FsWriteEvent,
    ModelCallEvent,
    StoredEvent,
    ToolCallEvent,
)
from .matching import text_difference, value_difference

# Hosted profile parameters. Change them only with a new profile.

WEIGHT_TOOL = 0.45
WEIGHT_ARGS = 0.25
WEIGHT_REASONING = 0.20
WEIGHT_FILES = 0.10

# Inside the argument component, the file or pattern the action targeted carries
# most of the weight because it identifies the resource being changed.
WEIGHT_TARGET = 0.70
WEIGHT_ARG_REST = 0.30

# Column score from similarity s ∈ [0, 1]. Maps identity to +1 and unrelated
# steps to −1 with no extra offset to choose.
def score_from_similarity(s: float) -> float:
    return 2.0 * s - 1.0


GAP_OPEN = -1.0
GAP_EXTEND = -0.2

# A read fifty lines away is a different region of the file.
LINE_FALLOFF = 50.0

_TOKEN = re.compile(r"[A-Za-z0-9_./-]+")
MAX_COMPARISON_CELLS = 1_000_000
MAX_VECTOR_VALUES = 2_000_000
MAX_FILE_HISTORY_ENTRIES = 2_000_000


@dataclass(frozen=True)
class Step:
    name: str
    args: dict[str, Any]
    target: str = ""
    reasoning: str = ""
    # (path, content-digest) pairs written up to and including this step.
    changed_files: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    # Parallel batches are one step; names/targets are then multi-valued.
    batch_names: tuple[str, ...] = ()
    batch_targets: tuple[str, ...] = ()
    # Paths this step alone wrote. `changed_files` accumulates, so it cannot say
    # which step did the writing, and its second element means different things
    # to different adapters. No alignment component reads this field.
    writes: frozenset[str] = field(default_factory=frozenset)
    results: tuple[tuple[str, str, str | None], ...] = ()
    edits: tuple[tuple[str, str], ...] = ()

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.batch_names) if self.batch_names else frozenset({self.name})

    @property
    def targets(self) -> frozenset[str]:
        if self.batch_targets:
            return frozenset(t for t in self.batch_targets if t)
        return frozenset({self.target}) if self.target else frozenset()


def target_of(args: dict[str, Any]) -> str:
    for field_name in ("path", "query"):
        if field_name in args:
            return str(args[field_name])
    return ""


def steps_agree(a: Step, b: Step) -> bool:
    return (
        a.name == b.name
        and a.batch_names == b.batch_names
        and a.args == b.args
        and a.results == b.results
        and a.edits == b.edits
    )


@dataclass(frozen=True)
class StepTrace:
    """A step with the events it came from, for anything that reports on steps."""

    step: Step
    parent_call_id: str
    tools: tuple[ToolCallEvent, ...]


def extract_steps(events: Sequence[StoredEvent]) -> list[Step]:
    return [t.step for t in extract_traces(events)]


def extract_traces(events: Sequence[StoredEvent]) -> list[StepTrace]:
    """Build the alignment sequence from a run's event log.

    Insertion order, not `canonical_order`: the latter sorts by string
    `tool_call_id`, which puts step10 before step2. Parallel tool calls that
    share a parent model call collapse into one step — a batch is a partial
    order, and treating completion order as sequence would invent divergence.
    """
    models = {
        e.event.call_id: e.event
        for e in events
        if isinstance(e.event, ModelCallEvent)
    }
    writes_by_tool: dict[tuple[str | None, str], list[tuple[str, str]]] = {}
    tool_groups: dict[str, list[ToolCallEvent]] = {}
    group_order: list[str] = []

    for stored in events:
        event = stored.event
        if isinstance(event, FsWriteEvent) and event.tool_call_id:
            writes_by_tool.setdefault((event.parent_call_id, event.tool_call_id), []).append(
                (event.path, event.content.digest)
            )
        elif isinstance(event, ToolCallEvent):
            key = event.parent_call_id
            if key not in tool_groups:
                tool_groups[key] = []
                group_order.append(key)
            tool_groups[key].append(event)

    changed: set[tuple[str, str]] = set()
    files: frozenset[tuple[str, str]] = frozenset()
    history_entries = 0
    out: list[StepTrace] = []
    for parent_id in group_order:
        tools = sorted(tool_groups[parent_id], key=lambda t: t.batch_index)
        written: set[str] = set()
        edits: list[tuple[str, str]] = []
        for tool in tools:
            step_writes = writes_by_tool.get((parent_id, tool.tool_call_id), ())
            changed.update(step_writes)
            edits.extend(step_writes)
            written.update(path for path, _ in step_writes)
        parent = models.get(parent_id)
        reason = ""
        if parent is not None and parent.response.text:
            reason = " ".join(parent.response.text.split())
        # Share immutable snapshots across read-only steps. Repeated edits
        # otherwise copy a growing set once per step, before alignment starts.
        if len(changed) != len(files):
            history_entries += len(changed)
            if history_entries > MAX_FILE_HISTORY_ENTRIES:
                raise ValueError("comparison file history too large. Inspect each run with tracewake show")
            files = frozenset(changed)
        results = tuple(
            (t.result.digest if t.result else "", t.status,
             t.failure.describe(include_location=False) if t.failure else t.error)
            for t in tools
        )
        if len(tools) == 1:
            tool = tools[0]
            args = dict(tool.args)
            step = Step(
                name=tool.name,
                args=args,
                target=target_of(args),
                reasoning=reason,
                changed_files=files,
                writes=frozenset(written),
                results=results,
                edits=tuple(edits),
            )
        else:
            names = tuple(t.name for t in tools)
            targets = tuple(target_of(dict(t.args)) for t in tools)
            step = Step(
                name="+".join(sorted(set(names))),
                args={"batch": [dict(t.args) for t in tools]},
                target="",
                reasoning=reason,
                changed_files=files,
                batch_names=names,
                batch_targets=targets,
                writes=frozenset(written),
                results=results,
                edits=tuple(edits),
            )
        out.append(StepTrace(step=step, parent_call_id=parent_id, tools=tuple(tools)))
    return out


# ---------------------------------------------------------------------------
# Distance components
# ---------------------------------------------------------------------------


def path_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    pa = [p for p in a.split("/") if p]
    pb = [p for p in b.split("/") if p]
    if not pa or not pb:
        return 1.0 if a == b else 0.0
    common = 0
    for left, right in zip(reversed(pa), reversed(pb)):
        if left != right:
            break
        common += 1
    return common / max(len(pa), len(pb))


def token_jaccard(a: str, b: str) -> float:
    if a == b:
        return 1.0
    ta = set(_TOKEN.findall(a.lower()))
    tb = set(_TOKEN.findall(b.lower()))
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def text_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def number_similarity(a: Any, b: Any) -> float:
    try:
        x = float(a)
        y = float(b)
    except (TypeError, ValueError):
        return text_similarity(str(a), str(b))
    return max(0.0, 1.0 - abs(x - y) / LINE_FALLOFF)


def jaccard_files(a: frozenset[tuple[str, str]], b: frozenset[tuple[str, str]]) -> float:
    # Two runs that have written nothing are in the same state.
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def _value_similarity(key: str, a: Any, b: Any) -> float:
    if a == b:
        return 1.0
    if key in ("path",):
        return path_similarity(str(a), str(b))
    if key in ("query", "old", "new"):
        return token_jaccard(str(a), str(b)) if key == "query" else text_similarity(str(a), str(b))
    if key in ("around", "at"):
        return number_similarity(a, b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return number_similarity(a, b)
    return text_similarity(str(a), str(b))


def argument_similarity(a: Step, b: Step) -> float:
    if a.batch_names or b.batch_names:
        # Set-valued steps: compare targets by Jaccard; remaining args ignored.
        ta, tb = a.targets, b.targets
        if not ta and not tb:
            target_sim = 1.0
        elif not ta or not tb:
            target_sim = 0.0
        else:
            target_sim = len(ta & tb) / len(ta | tb)
        return WEIGHT_TARGET * target_sim + WEIGHT_ARG_REST * target_sim

    target_a, target_b = a.target, b.target
    if target_a or target_b:
        if "path" in a.args or "path" in b.args:
            target_sim = path_similarity(target_a, target_b)
        elif "query" in a.args or "query" in b.args:
            target_sim = token_jaccard(target_a, target_b)
        else:
            target_sim = 1.0 if target_a == target_b else 0.0
    else:
        target_sim = 1.0

    keys = (set(a.args) | set(b.args)) - {"path", "query"}
    if not keys:
        rest_sim = 1.0
    else:
        parts = []
        for key in sorted(keys):
            if key not in a.args or key not in b.args:
                parts.append(0.0)
            else:
                parts.append(_value_similarity(key, a.args[key], b.args[key]))
        rest_sim = sum(parts) / len(parts)
    return WEIGHT_TARGET * target_sim + WEIGHT_ARG_REST * rest_sim


def tool_similarity(a: Step, b: Step) -> float:
    return 1.0 if a.names == b.names else 0.0


def cosine(u: Sequence[float], v: Sequence[float]) -> float:
    if len(u) != len(v):
        raise ValueError(
            f"embedding lengths differ ({len(u)} vs {len(v)}). The embedder must "
            f"return a fixed-width vector for every text."
        )
    dot = sum(x * y for x, y in zip(u, v))
    nu = math.sqrt(sum(x * x for x in u))
    nv = math.sqrt(sum(y * y for y in v))
    if nu == 0.0 or nv == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (nu * nv)))


def step_similarity(
    a: Step,
    b: Step,
    *,
    reasoning_vectors: tuple[Sequence[float], Sequence[float]] | None = None,
) -> float:
    if reasoning_vectors is None:
        vectors = LexicalEmbedder()([a.reasoning, b.reasoning])
        reasoning_vectors = (vectors[0], vectors[1])
    return (
        WEIGHT_TOOL * tool_similarity(a, b)
        + WEIGHT_ARGS * argument_similarity(a, b)
        + WEIGHT_FILES * jaccard_files(a.changed_files, b.changed_files)
        + WEIGHT_REASONING * cosine(*reasoning_vectors)
    )



class LexicalEmbedder:
    """Count words over the two runs' shared vocabulary."""

    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        filled = [t if t.strip() else "." for t in texts]
        vocab: dict[str, int] = {}
        tokenized = [_TOKEN.findall(t.lower()) for t in filled]
        for tokens in tokenized:
            for tok in tokens:
                if tok not in vocab:
                    vocab[tok] = len(vocab)
        dim = max(len(vocab), 1)
        if len(texts) * dim > MAX_VECTOR_VALUES:
            raise ValueError("comparison vocabulary too large. Inspect each run with tracewake show")
        out: list[list[float]] = []
        for tokens in tokenized:
            vec = [0.0] * dim
            for tok in tokens:
                vec[vocab[tok]] += 1.0
            out.append(vec)
        return out


Aligned = list[tuple[int | None, int | None]]


def gotoh(
    scores: list[list[float]],
    *,
    gap_open: float = GAP_OPEN,
    gap_extend: float = GAP_EXTEND,
) -> tuple[float, Aligned]:
    """Global alignment with affine gap costs.

    `scores[i][j]` is the substitution score for A[i] vs B[j]. Returns the
    total score and an alignment as pairs of indices (None = gap).
    """
    n = len(scores)
    m = len(scores[0]) if n else 0
    if n == 0 and m == 0:
        return (0.0, [])
    if n == 0:
        return (gap_open + (m - 1) * gap_extend, [(None, j) for j in range(m)])
    if m == 0:
        return (gap_open + (n - 1) * gap_extend, [(i, None) for i in range(n)])

    neg = -1e30
    # M: match/mismatch; X: gap in B (consume A); Y: gap in A (consume B).
    M = [[neg] * (m + 1) for _ in range(n + 1)]
    X = [[neg] * (m + 1) for _ in range(n + 1)]
    Y = [[neg] * (m + 1) for _ in range(n + 1)]
    M[0][0] = 0.0
    for i in range(1, n + 1):
        X[i][0] = gap_open + (i - 1) * gap_extend
    for j in range(1, m + 1):
        Y[0][j] = gap_open + (j - 1) * gap_extend

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            s = scores[i - 1][j - 1]
            M[i][j] = max(M[i - 1][j - 1], X[i - 1][j - 1], Y[i - 1][j - 1]) + s
            X[i][j] = max(M[i - 1][j] + gap_open, X[i - 1][j] + gap_extend)
            Y[i][j] = max(M[i][j - 1] + gap_open, Y[i][j - 1] + gap_extend)

    # Traceback from the best of the three terminals.
    i, j = n, m
    best = max(M[i][j], X[i][j], Y[i][j])
    state = "M" if M[i][j] == best else ("X" if X[i][j] == best else "Y")
    pairs: Aligned = []
    while i > 0 or j > 0:
        if i > 0 and j > 0 and state == "M":
            pairs.append((i - 1, j - 1))
            prev = max(
                (M[i - 1][j - 1], "M"),
                (X[i - 1][j - 1], "X"),
                (Y[i - 1][j - 1], "Y"),
            )[1]
            i -= 1
            j -= 1
            state = prev
        elif i > 0 and state == "X":
            pairs.append((i - 1, None))
            # Prefer staying in X when scores tie, so an excursion is one run.
            if X[i - 1][j] + gap_extend >= M[i - 1][j] + gap_open and i > 1:
                state = "X"
            else:
                state = "M"
            i -= 1
            if i == 0:
                state = "Y" if j > 0 else state
        elif j > 0:
            pairs.append((None, j - 1))
            if j > 1 and Y[i][j - 1] + gap_extend >= M[i][j - 1] + gap_open:
                state = "Y"
            else:
                state = "M"
            j -= 1
            if j == 0 and i > 0:
                state = "X"
        else:
            break
    pairs.reverse()
    return (best, pairs)


def align(
    a: Sequence[Step], b: Sequence[Step]
) -> tuple[float, Aligned, list[list[float]]]:
    if not a or not b:
        n = len(a) or len(b)
        pairs: Aligned = [(i, None) for i in range(n)] if a else [(None, j) for j in range(n)]
        return (GAP_OPEN + (n - 1) * GAP_EXTEND if n else 0.0), pairs, []
    # The score grid and three affine-gap matrices all grow with the product.
    if len(a) * len(b) > MAX_COMPARISON_CELLS:
        raise ValueError(
            f"comparison too large ({len(a)} × {len(b)} steps). Inspect each run with tracewake show"
        )
    vectors = LexicalEmbedder()([step.reasoning for step in (*a, *b)])
    scores = [
        [
            score_from_similarity(
                step_similarity(left, right, reasoning_vectors=(vectors[i], vectors[len(a) + j]))
            )
            for j, right in enumerate(b)
        ]
        for i, left in enumerate(a)
    ]
    total, pairs = gotoh(scores)
    return total, pairs, scores



@dataclass(frozen=True)
class DiffResult:
    good_steps: list[Step]
    bad_steps: list[Step]
    alignment: Aligned
    score: float
    length_ratio: float
    # scores[i][j] for the aligned columns, so a report can show how strongly a
    # column matched rather than only whether it agreed at target width.
    scores: list[list[float]] = field(default_factory=list)
    good_calls: list[tuple[int, ModelCallEvent]] = field(default_factory=list)
    bad_calls: list[tuple[int, ModelCallEvent]] = field(default_factory=list)

    def column_similarity(self, i: int | None, j: int | None) -> float | None:
        if i is None or j is None or not self.scores:
            return None
        return (self.scores[i][j] + 1.0) / 2.0



def length_ratio(a: Sequence[Step], b: Sequence[Step]) -> float:
    shorter = min(len(a), len(b))
    if shorter == 0:
        return float(max(len(a), len(b), 1))
    return max(len(a), len(b)) / shorter


def diff_runs(good_events: Sequence[StoredEvent], bad_events: Sequence[StoredEvent]) -> DiffResult:
    good = extract_steps(good_events)
    bad = extract_steps(bad_events)
    total, pairs, scores = align(good, bad)
    return DiffResult(
        good, bad, pairs, total, length_ratio(good, bad), scores,
        good_calls=[(e.seq, e.event) for e in good_events if isinstance(e.event, ModelCallEvent)],
        bad_calls=[(e.seq, e.event) for e in bad_events if isinstance(e.event, ModelCallEvent)],
    )


def _model_changes(result: DiffResult) -> list[str]:
    """Compare model calls by position, including calls without a tool batch."""
    lines: list[str] = []
    for number, (left, right) in enumerate(zip_longest(result.good_calls, result.bad_calls), 1):
        if left is None or right is None:
            if left is None:
                assert right is not None
                lines.append(f"Call {number} added at comparison step {right[0]}")
            else:
                lines.append(f"Call {number} removed from baseline step {left[0]}")
            continue
        old_step, before = left
        new_step, after = right
        changes = []
        for index, (old, new) in enumerate(zip_longest(before.messages, after.messages), 1):
            if old is None or new is None:
                message = old or new
                assert message is not None
                action = "added" if old is None else "removed"
                changes.append(f"  prompt {index} ({message.role}) {action}")
                continue
            role = old.role if old.role == new.role else f"{old.role} → {new.role}"
            if old.content != new.content:
                changes.append(f"  prompt {index} ({role}) · {text_difference(old.content, new.content)}")
            elif old.role != new.role:
                changes.append(f"  prompt {index} role · {role}")
        for label, old_text, new_text in (
            ("response", before.response.text, after.response.text),
            ("reported reasoning", before.response.reasoning or "", after.response.reasoning or ""),
        ):
            if old_text != new_text:
                changes.append(f"  {label} · {text_difference(old_text, new_text)}")
        # Servers generate fresh IDs on each run. Compare the requested actions.
        old_tools = [(t.name, t.args) for t in before.response.tool_calls]
        new_tools = [(t.name, t.args) for t in after.response.tool_calls]
        if old_tools != new_tools:
            changes.append("  " + value_difference("requested tools", old_tools, new_tools))
        if changes:
            lines.append(f"Call {number} · baseline step {old_step} → comparison step {new_step}")
            lines.extend(changes)
    return lines


def format_diff(result: DiffResult, *, good_label: str = "BASELINE", bad_label: str = "COMPARISON") -> str:
    lines = []
    if result.alignment:
        lines.extend([f"{'':<9} {good_label:<40} {bad_label}", "-" * 90])

    def cell(idx: int | None, steps: list[Step]) -> str:
        if idx is None:
            return "—"
        step = steps[idx]
        target = f" → {step.target}" if step.target else ""
        return f"{idx + 1}. {step.name}{target}"

    for i, j in result.alignment:
        if i is None:
            mark = "added"
        elif j is None:
            mark = "skipped"
        elif steps_agree(result.good_steps[i], result.bad_steps[j]):
            mark = "same"
        else:
            mark = "changed"
        left = cell(i, result.good_steps)
        right = cell(j, result.bad_steps)
        lines.append(f"{mark:<9} {left:<40} {right}")
        if mark == "changed" and i is not None and j is not None:
            before, after = result.good_steps[i], result.bad_steps[j]
            if before.args != after.args:
                lines.extend([f"  - {before.args}", f"  + {after.args}"])
            if before.edits != after.edits:
                lines.append(f"  file edits changed: {', '.join(sorted(before.writes | after.writes))}")
            if before.results != after.results:
                lines.append("  tool result changed")
    changes = _model_changes(result)
    if changes:
        if lines:
            lines.append("")
        lines.extend(["Model changes in call order", *changes])
    elif not lines:
        return "No prompt or response changes. No tool calls."
    return "\n".join(lines)
