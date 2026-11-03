# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

"""Shipped example traces, the JSON Schema of the trace format, and the package entry points."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest
from helpers import loaded

from q2nsviz import EventFileParser, __version__

_REPO = pathlib.Path(__file__).parent.parent
_EXAMPLES = sorted((_REPO / "q2nsviz" / "example_traces").glob("*.json"))

# State at the end of each example, as listed in the README: entangled groups, measured and lost qubits.
_END_STATES = {
    "q2nsviz-channel-loss-example": ([{"fly_4", "mem_4"}], set(), {"fly_1", "fly_2", "fly_3"}),
    "q2nsviz-entanglement-distribution-example": (
        [{"bell_0_a", "bell_0_b"}, {"bell_1_a", "bell_1_b"}, {"bell_2_a", "bell_2_b"}],
        set(),
        set(),
    ),
    "q2nsviz-graphstate-gen-example": ([{"q0", "q2", "q4"}], {"q1", "q3"}, set()),
    "q2nsviz-repeater-swap-example": ([{"q_a", "q_b"}], {"rep_a", "rep_b"}, set()),
    "q2nsviz-teleportation-example": ([], {"psi", "alice_epr", "bob_epr"}, set()),
}


def _run(*args: str) -> str:
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, check=True, cwd=_REPO).stdout


@pytest.mark.parametrize("path", _EXAMPLES, ids=lambda p: p.stem)
def test_example_replays_exactly_and_ends_in_its_documented_state(path):
    """The example loads with no issue, replays like the reference at every keyframe, and ends as documented."""
    events, errors = EventFileParser.load_from_file(str(path))
    sm, ref = loaded(events), loaded(events)
    assert events and errors == [] and sm.validation_issues == []
    for t in sm.time_array:
        assert sm.snapshot_at(t) == ref._snapshot_at_uncached(t), f"mismatch at t={t}"
    entangled, measured, lost = _END_STATES[path.stem]
    end = sm.snapshot_at(sm.t_max)
    assert {frozenset(m) for m in end.entangled_states.values()} == {frozenset(m) for m in entangled}
    assert end.measured_qubits == measured
    assert end.lost_qubits == lost


def test_examples_conform_to_the_schema():
    """The JSON Schema is valid, accepts every event of the examples and rejects a malformed one."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((_REPO / "doc" / "trace-format.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    for path in _EXAMPLES:
        for event in EventFileParser.load_from_file(str(path))[0]:
            validator.validate(event)
    assert not validator.is_valid({"type": "entangle", "t_ns": "10", "bits": ["q0"]})


def test_engine_runs_without_qt_and_the_command_line_starts():
    """The engine imports without Qt and loads a trace path, and the command line reports its usage and version."""
    assert _run("-c", "import q2nsviz, sys; print([m for m in sys.modules if 'PyQt' in m])").strip() == "[]"
    usage = _run("-m", "q2nsviz", "--help")
    assert "trace_file" in usage and "--log-level" in usage
    assert _run("-m", "q2nsviz", "--version").strip() == f"q2nsviz {__version__}"
    path = _EXAMPLES[0]
    reference = loaded(EventFileParser.load_from_file(str(path))[0])
    for source in (str(path), path):
        sm = loaded(source)
        assert sm.time_array == reference.time_array
        assert sm.snapshot_at(sm.t_max) == reference.snapshot_at(reference.t_max)
