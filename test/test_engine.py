# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

"""Parser and replay engine: parsing, state over time, entanglement graph, validation,
and the incremental replay against the from-scratch reference.
"""

from __future__ import annotations

import json
import logging
import random

import pytest
from helpers import (
    loaded,
    make_bounded_events,
    make_linear_graph_state_events,
    make_random_events,
    make_two_node_events,
)

from q2nsviz import EventFileParser, SimulationStateManager, UnionFind

_NODE = {"type": "createNode", "t_ns": 0, "label": "A", "x": 0.0, "y": 0.0}


def _groups(states) -> set[frozenset[str]]:
    return {frozenset(members) for members in states.values()}


def _edges(snap) -> dict[str, set[str]]:
    return {label: set(neighbors) for label, neighbors in snap.ent_graph.items() if neighbors}


def _assert_matches_reference(sm: SimulationStateManager, ref: SimulationStateManager, t: int) -> None:
    assert sm.snapshot_at(t) == ref._snapshot_at_uncached(t), f"snapshot mismatch at t={t}"
    assert {k: v.node for k, v in sm.qubits.items()} == {k: v.node for k, v in ref.qubits.items()}
    assert {k: v.node for k, v in sm.cbits.items()} == {k: v.node for k, v in ref.cbits.items()}
    assert {k: set(v) for k, v in sm.ent_graph.items() if v} == {k: set(v) for k, v in ref.ent_graph.items() if v}
    assert sm.measured_qubits == ref.measured_qubits
    full = {group for group in _groups(sm.get_entanglement_groups()) if len(group) > 1}
    assert _groups(sm.get_entangled_states()) == full, f"entangled-states query mismatch at t={t}"


# ---------------------------------------------------------------------------
# Parsing and loading
# ---------------------------------------------------------------------------


def test_parser_reads_json_arrays_ndjson_and_files(tmp_path):
    """A trace is read as a JSON array or as NDJSON, from a string or from a file."""
    line = json.dumps(_NODE)
    assert EventFileParser.parse(json.dumps([_NODE])) == ([_NODE], [])
    assert EventFileParser.parse(f"\n{line}\n\n{line}\n") == ([_NODE, _NODE], [])
    assert EventFileParser.parse("") == ([], [])
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps([_NODE, _NODE]), encoding="utf-8")
    assert EventFileParser.load_from_file(str(trace)) == ([_NODE, _NODE], [])


def test_parser_reports_invalid_input_and_keeps_the_valid_lines(tmp_path):
    """Invalid JSON is reported, the valid NDJSON lines around it are kept, and a missing file raises."""
    for text in ("[not valid json]", "not json at all"):
        events, errors = EventFileParser.parse(text)
        assert events == [] and errors
    line = json.dumps(_NODE)
    events, errors = EventFileParser.parse(f"{line}\n{{broken\n{line}")
    assert events == [_NODE, _NODE] and len(errors) == 1
    with pytest.raises(OSError):
        EventFileParser.load_from_file(str(tmp_path / "missing.json"))


def test_loading_builds_the_topology_and_the_timeline():
    """Channels are kept once per pair and kind, and the timeline holds every keyframe, sorted and unique."""
    nodes = [{"type": "createNode", "t_ns": 0, "label": label} for label in ("A", "B")]
    links = [("A", "B", "quantum"), ("B", "A", "quantum"), ("A", "B", "quantum"), ("A", "B", "classical")]
    sm = loaded(nodes + [{"type": "createChannel", "t_ns": 0, "from": a, "to": b, "kind": k} for a, b, k in links])
    assert set(sm.nodes) == {"A", "B"}
    assert sorted((c.kind, c.from_node, c.to_node) for c in sm.channels) == [
        ("classical", "A", "B"),
        ("quantum", "A", "B"),
    ]

    events = make_two_node_events()
    events += [
        {"type": "sendQubit", "t0_ns": 110, "t1_ns": 510, "bit": "q0", "from": "Alice", "to": "Bob"},
        {"type": "entangle", "t_ns": 150, "duration_ns": 50, "bits": ["q0", "q1"]},
    ]
    sm = loaded(events)
    assert sm.time_array == sorted(set(sm.time_array))
    assert {0, 10, 100, 125, 150} <= set(sm.time_array)  # events, gate window and its midpoint
    assert {210, 310, 410} <= set(sm.time_array)  # frames of the transfer
    assert sm.t_max == 510


def test_reset_and_reload_start_from_an_empty_state():
    """A fresh, reset or reloaded manager keeps nothing of a previous trace."""
    sm = SimulationStateManager()
    assert (sm.nodes, sm.channels, sm.qubits, sm.cbits, sm.t_max, sm.time_array) == ({}, [], {}, {}, 0, [])
    sm.load_events(make_two_node_events(with_entangle=True))
    sm.snapshot_at(100)
    sm.reset()
    assert (sm.nodes, sm.channels, sm.qubits, sm.cbits, sm.events, sm.t_max) == ({}, [], {}, {}, [], 0)
    assert not (sm.time_array or sm.measured_qubits or sm.removed_qubits or sm.validation_issues)
    assert not (sm._actions or sm._checkpoints) and sm._cursor is None
    sm.load_events(make_two_node_events(with_entangle=True))
    sm.load_events([{"type": "createNode", "t_ns": 0, "label": "Charlie"}])
    assert set(sm.nodes) == {"Charlie"} and sm._actions == []


# ---------------------------------------------------------------------------
# State over time
# ---------------------------------------------------------------------------


def test_qubits_are_created_sent_and_leave_the_live_set():
    """A qubit exists from its creation, travels during a transfer, and is not live once removed or measured."""
    events = make_two_node_events()
    events += [
        {"type": "sendQubit", "t0_ns": 20, "t1_ns": 80, "bit": "q0", "from": "Alice", "to": "Bob"},
        {"type": "removeQubit", "t_ns": 90, "bit": "q0"},
        {"type": "measure", "t_ns": 95, "bit": "q1", "base": "Z"},
    ]
    sm = loaded(events)
    assert "q0" not in sm.snapshot_at(5).qubits
    snap = sm.snapshot_at(10)
    assert {label: qubit.node for label, qubit in snap.qubits.items()} == {"q0": "Alice", "q1": "Bob"}
    assert snap.live_qubit_labels == {"q0", "q1"}
    assert sm.snapshot_at(50).inflight_qubits == {"q0"}
    snap = sm.snapshot_at(80)
    assert not snap.inflight_qubits and snap.qubits["q0"].node == "Bob"
    snap = sm.snapshot_at(90)
    assert snap.removed_qubits == {"q0"} and snap.live_qubit_labels == {"q1"}
    snap = sm.snapshot_at(95)
    assert snap.measured_qubits == {"q1"} and not snap.live_qubit_labels


def test_removal_reasons_separate_lost_from_discarded_qubits():
    """A removal counts as a loss unless discarded, and a qubit discarded after its measurement is not lost."""
    events = make_two_node_events()
    events += [
        {"type": "createQubit", "t_ns": 10, "label": "q2", "node": "Alice"},
        {"type": "createQubit", "t_ns": 10, "label": "q3", "node": "Alice"},
        {"type": "measure", "t_ns": 40, "bit": "q3", "base": "Bell"},
        {"type": "removeQubit", "t_ns": 40, "bit": "q3", "reason": "discarded"},
        {"type": "removeQubit", "t_ns": 50, "bit": "q0", "reason": "lost"},
        {"type": "removeQubit", "t_ns": 50, "bit": "q1", "reason": "discarded"},
        {"type": "removeQubit", "t_ns": 50, "bit": "q2"},
    ]
    snap = loaded(events).snapshot_at(50)
    assert snap.removed_qubits == {"q0", "q1", "q2", "q3"}
    assert snap.discarded_qubits == {"q1", "q3"}
    assert snap.lost_qubits == {"q0", "q2"}
    assert snap.measured_qubits == {"q3"} and not snap.live_qubit_labels


def test_classical_bits_are_created_sent_and_removed():
    """A classical bit is created at a node, travels to another one and is removed."""
    events = make_two_node_events()
    events += [
        {"type": "createCbit", "t_ns": 10, "label": "c0", "node": "Alice"},
        {"type": "sendCbit", "t0_ns": 20, "t1_ns": 80, "bit": "c0", "from": "Alice", "to": "Bob"},
        {"type": "removeCbit", "t_ns": 100, "bit": "c0"},
    ]
    sm = loaded(events)
    assert sm.snapshot_at(10).cbits["c0"].node == "Alice"
    assert sm.snapshot_at(50).inflight_cbits == {"c0"}
    assert sm.snapshot_at(80).cbits["c0"].node == "Bob"
    assert sm.snapshot_at(100).removed_cbits == {"c0"}


def test_operations_with_a_duration_mark_their_qubits_until_completion():
    """An operation marks its qubits during its window and takes effect when the window ends."""
    events = make_two_node_events(with_entangle=True)  # gate window [100, 150)
    events += [
        {"type": "measure", "t_ns": 240, "duration_ns": 40, "bit": "q0", "base": "Z"},
        {"type": "graphMeasure", "t_ns": 240, "duration_ns": 40, "bit": "q1", "base": "Z"},
    ]
    sm = loaded(events)
    assert not sm.snapshot_at(99).gate_qubits
    snap = sm.snapshot_at(125)
    assert snap.gate_qubits == {"q0", "q1"} and not snap.measuring_qubits and not _edges(snap)
    snap = sm.snapshot_at(150)
    assert not snap.gate_qubits and _edges(snap) == {"q0": {"q1"}, "q1": {"q0"}}
    snap = sm.snapshot_at(220)
    assert snap.measuring_qubits == {"q0"} and snap.graph_measuring_qubits == {"q1"}
    assert not snap.measured_qubits
    assert sm.snapshot_at(240).measured_qubits == {"q0", "q1"}


def test_trace_text_is_logged_up_to_the_requested_time():
    """traceText events are returned and counted up to the requested time."""
    assert loaded(make_two_node_events()).get_log_events(9999) == []
    events = make_two_node_events()
    events += [
        {"type": "traceText", "t_ns": 50, "text": "early"},
        {"type": "traceText", "t_ns": 150, "text": "late"},
    ]
    sm = loaded(events)
    assert [event["text"] for event in sm.get_log_events(100)] == ["early"]
    assert [sm.log_count_at(t) for t in (49, 100, 150)] == [0, 1, 2]


# ---------------------------------------------------------------------------
# Entanglement graph
# ---------------------------------------------------------------------------


def test_entangle_toggles_symmetric_edges_between_unmeasured_qubits():
    """entangle links the listed qubits both ways, a repeated pair is unlinked, a measurement cuts the edges."""
    events = make_two_node_events()
    events += [
        {"type": "createQubit", "t_ns": 10, "label": "q2", "node": "Alice"},
        {"type": "createQubit", "t_ns": 10, "label": "q3", "node": "Bob"},
        {"type": "measure", "t_ns": 50, "bit": "q3", "base": "Z"},
        {"type": "entangle", "t_ns": 100, "bits": ["q0", "q1", "q2"]},
        {"type": "entangle", "t_ns": 100, "bits": ["q2", "q3"]},
        {"type": "entangle", "t_ns": 200, "bits": ["q0", "q1"]},
        {"type": "measure", "t_ns": 300, "bit": "q2", "base": "Z"},
    ]
    sm = loaded(events)
    assert _edges(sm.snapshot_at(100)) == {"q0": {"q1", "q2"}, "q1": {"q0", "q2"}, "q2": {"q0", "q1"}}
    assert _edges(sm.snapshot_at(200)) == {"q0": {"q2"}, "q1": {"q2"}, "q2": {"q0", "q1"}}
    assert _edges(sm.snapshot_at(300)) == {}


def test_entangled_states_are_the_components_of_two_or_more_live_qubits():
    """Entanglement groups are connected components; entangled states drop singletons and removed qubits."""
    events = make_linear_graph_state_events()  # q0 - q1 - q2 at t=100
    events += [{"type": "createQubit", "t_ns": 100, "label": q, "node": "Bob"} for q in ("q3", "q4", "lone")]
    events += [
        {"type": "entangle", "t_ns": 100, "bits": ["q3", "q4"]},
        {"type": "removeQubit", "t_ns": 200, "bit": "q0"},
    ]
    sm = loaded(events)
    sm.snapshot_at(100)
    assert {frozenset({"q0", "q1", "q2"}), frozenset({"q3", "q4"})} <= _groups(sm.get_entanglement_groups())
    assert _groups(sm.get_entangled_states()) == {frozenset({"q0", "q1", "q2"}), frozenset({"q3", "q4"})}
    sm.snapshot_at(200)
    assert _groups(sm.get_entangled_states()) == {frozenset({"q1", "q2"}), frozenset({"q3", "q4"})}


def test_union_find_joins_labels_transitively():
    """UnionFind merges labels transitively and keeps disjoint sets apart."""
    uf = UnionFind()
    assert uf.find("a") == "a"
    for a, b in (("a", "b"), ("b", "c"), ("c", "d"), ("x", "y")):
        uf.union(a, b)
    uf.find("z")
    assert _groups(uf.groups()) == {frozenset("abcd"), frozenset("xy"), frozenset("z")}


def test_graph_measurements_follow_the_local_complementation_rules():
    """Measuring the center of a star in Z, Y or X leaves the graph given by the local-complementation rules."""
    star = make_two_node_events()
    star += [{"type": "createQubit", "t_ns": 10, "label": q, "node": "Alice"} for q in ("q2", "q3")]
    star += [{"type": "entangle", "t_ns": 100, "bits": ["q1", q]} for q in ("q0", "q2", "q3")]
    for base, support, expected in (
        ("Z", None, {}),
        ("Y", None, {"q0": {"q2", "q3"}, "q2": {"q0", "q3"}, "q3": {"q0", "q2"}}),
        ("X", "q0", {"q0": {"q2", "q3"}, "q2": {"q0"}, "q3": {"q0"}}),
    ):
        event = {"type": "graphMeasure", "t_ns": 200, "bit": "q1", "base": base}
        if support:
            event["supportNode"] = support
        sm = loaded([*star, event])
        snap = sm.snapshot_at(200)
        assert "q1" in snap.measured_qubits and _edges(snap) == expected, base
        full = {group for group in _groups(sm.get_entanglement_groups()) if len(group) > 1}
        assert _groups(snap.entangled_states) == full, base
    events = make_two_node_events()
    events += [
        {"type": "graphMeasure", "t_ns": 50, "bit": "q0", "base": "Z"},
        {"type": "graphMeasure", "t_ns": 60, "bit": "q1", "base": "X"},
    ]
    snap = loaded(events).snapshot_at(60)
    assert snap.measured_qubits == {"q0", "q1"} and not _edges(snap)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_validation_reports_every_inconsistency_and_replays_the_trace(caplog):
    """Each inconsistency is reported and logged, and every event is still replayed."""
    events = make_two_node_events()  # q0 at Alice and q1 at Bob, created at t=10
    events += [
        {"type": "entangle", "t_ns": 30, "duration_ns": 50, "bits": ["q0", "q1"]},
        {"type": "measure", "t_ns": 40, "duration_ns": 35, "bit": "q0", "base": "Z"},
        {"type": "graphMeasure", "t_ns": 60, "duration_ns": 50, "bit": "q1", "base": "X"},
        {"type": "sendQubit", "t0_ns": 100, "t1_ns": 50, "bit": "q1", "from": "Bob", "to": "Nowhere"},
        {"type": "entangle", "t_ns": 110, "bits": ["q0", "ghost"]},
        {"type": "createQubit", "t_ns": 110, "label": "q1", "node": "Bob"},
        {"type": "createNode", "t_ns": 110, "label": "Bob"},
        {"t_ns": 120},
        {"type": "removeQubit", "t_ns": 120},
        {"type": "entangle", "t_ns": 120, "bits": ["q0"]},
        {"type": "traceFormat", "version": 3},
        {"type": "createNode", "t_ns": -1, "label": "C"},
    ]
    with caplog.at_level(logging.WARNING):
        sm = loaded(events)
    issues = "\n".join(sm.validation_issues)
    for expected in (
        "duration_ns=50 exceeds t_ns=30",
        "window [5, 40) starts before createQubit of 'q0'",
        "t0_ns=100 > t1_ns=50",
        "Nowhere",
        "ghost",
        "'q1' already created",
        "'Bob' already created",
        "missing 'type'",
        "missing 'bit'",
        "fewer than two qubits",
        "version 3 is not supported",
        "negative time",
        "out of chronological order",
    ):
        assert expected in issues, expected
    assert "window [10, 60)" not in issues  # a window may start when its qubit is created
    assert all(issue in caplog.text for issue in sm.validation_issues)
    assert len(sm.events) == len(events)


def test_unreplayable_events_are_skipped_and_unsupported_types_reported():
    """Events without their time, or with a field that could not be drawn, are reported and skipped, and
    every unsupported event type is reported once, with the count of its events, which are not replayed.
    """
    events = make_two_node_events(with_entangle=True)
    skipped = [
        42,
        {"type": "measure", "t_ns": "160", "bit": "q0", "base": "Z"},
        {"type": "measure", "t_ns": None, "bit": "q0", "base": "Z"},
        {"type": "measure", "bit": "q0", "base": "Z"},
        {"type": "entangle", "t_ns": 160, "duration_ns": "5", "bits": ["q0", "q1"]},
        {"type": "entangle", "t_ns": 160, "bits": 5},
        {"type": "entangle", "t_ns": 160, "bits": ["q0", 5]},
        {"type": "sendQubit", "t0_ns": 160, "t1_ns": None, "bit": "q1", "from": "Bob", "to": "Alice"},
        {"type": "sendQubit", "t0_ns": 160, "bit": "q1", "from": "Bob", "to": "Alice"},
        {"type": "createNode", "t_ns": 160, "label": 5},
        {"type": "createNode", "t_ns": 160, "label": "C", "x": "10", "y": 10},
        {"type": "createChannel", "t_ns": 160, "from": "Alice", "to": "Bob", "kind": ["quantum"]},
        {"type": "createQubit", "t_ns": 160, "label": "q2", "node": ["Alice"]},
        {"type": "graphMeasure", "t_ns": 160, "bit": "q0", "base": None},
        {"type": "sendPacket", "t0_ns": 160, "t1_ns": 170, "from": "Alice", "to": "Bob", "protocol": None},
    ]
    first = len(events) + len(skipped)
    unsupported = [
        {"type": "futureEventType", "t_ns": 170, "data": 42},
        {"type": "entanglement", "t_ns": 170, "bits": ["q0", "q1"]},
        {"type": "futureEventType", "t_ns": 180},
    ]
    sm = loaded([*events, *skipped, *unsupported])
    assert sum(issue.endswith(", skipped") for issue in sm.validation_issues) == len(skipped)
    assert sm.validation_issues[-2:] == [
        f"Event #{first} (futureEventType): event type not supported, 2 events not replayed",
        f"Event #{first + 1} (entanglement): event type not supported, 1 event not replayed",
    ]
    assert len(sm.events) == len(events) + len(unsupported)
    end = sm.snapshot_at(sm.t_max)
    assert end.entangled_states == {"q0": ("q0", "q1")} and not end.measured_qubits
    assert sorted(end.nodes) == ["Alice", "Bob"] and len(end.channels) == 1 and sorted(end.qubits) == ["q0", "q1"]


def test_what_the_replay_cannot_honor_is_reported_once_when_the_trace_is_loaded(caplog):
    """Entangling a measured qubit, an X measurement without a valid support node and an unknown basis are
    reported once, at load, and never logged again by the replay; measuring a qubit without edges is no issue.
    """
    events = make_linear_graph_state_events()
    events += [
        {"type": "createQubit", "t_ns": 100, "label": "q3", "node": "Bob"},
        {"type": "graphMeasure", "t_ns": 150, "bit": "q3", "base": "Y"},
        {"type": "graphMeasure", "t_ns": 200, "bit": "q1", "base": "X", "supportNode": "q9"},
        {"type": "measure", "t_ns": 300, "bit": "q0", "base": "Z"},
        {"type": "entangle", "t_ns": 400, "bits": ["q0", "q2"]},
        {"type": "graphMeasure", "t_ns": 500, "bit": "q2", "base": "w"},
    ]
    with caplog.at_level(logging.WARNING):
        sm = loaded(events)
        for _ in range(3):
            for t in (*sm.time_array, 0):
                sm.snapshot_at(t)
    assert sm.validation_issues == [
        "Event #13 (graphMeasure): unknown basis 'w', replayed as Z: "
        "the replayed graph may differ from the simulator's",
        "Event #10 (graphMeasure): supportNode 'q9' is not a neighbor, 'q0' used instead (first neighbor in "
        "alphabetical order): the replayed graph is equivalent to the simulator's up to local operations, "
        "but may be drawn differently",
        "Event #12 (entangle): 'q0' is already measured, the entanglement is not replayed",
    ]
    assert [record.getMessage() for record in caplog.records] == [
        f"Trace validation: {issue}" for issue in sm.validation_issues
    ]
    assert _edges(sm.snapshot_at(250)) == {"q0": {"q2"}, "q2": {"q0"}}
    assert not _edges(sm.snapshot_at(500))


def test_replay_issues_keep_the_numbering_of_the_given_list():
    """Skipped events do not shift the number of a later issue, and an event given twice is reported twice."""
    entangle = {"type": "entangle", "t_ns": 30, "bits": ["a", "b"]}
    events = [
        {"type": "createNode", "label": "N"},
        {"type": "createQubit", "t_ns": 10, "label": "a", "node": "N"},
        {"type": "measure", "bit": "a"},
        {"type": "createQubit", "t_ns": 10, "label": "b", "node": "N"},
        {"type": "measure", "t_ns": 20, "bit": "a"},
        entangle,
        entangle,
    ]
    assert loaded(events).validation_issues == [
        "Event #2 (measure): 't_ns' is missing, skipped",
        "Event #5 (entangle): 'a' is already measured, the entanglement is not replayed",
        "Event #6 (entangle): 'a' is already measured, the entanglement is not replayed",
    ]


# ---------------------------------------------------------------------------
# Incremental replay
# ---------------------------------------------------------------------------


def test_incremental_replay_matches_the_reference_anywhere():
    """At any instant, in any order and with any checkpoint interval, the replay equals the reference."""
    events = make_two_node_events(with_entangle=True)
    sm, ref = loaded(events), loaded(events)
    assert [action[0] for action in sm._actions] == sorted(action[0] for action in sm._actions)
    for t in sorted({*sm.time_array, *(t + 1 for t in sm.time_array), -1, sm.t_max + 50}):
        _assert_matches_reference(sm, ref, t)
    for seed in range(4):
        rng = random.Random(seed)
        events = make_random_events(seed)
        sm, ref = loaded(events, interval=rng.choice((4, 16, 256))), loaded(events)
        assert sm._checkpoints and sm._checkpoint_times == sorted(sm._checkpoint_times)
        instants = [*sm.time_array, *(t + 1 for t in sm.time_array[::7]), -5, sm.t_max + 100]
        rng.shuffle(instants)
        for t in instants:
            _assert_matches_reference(sm, ref, t)


def test_seek_and_backward_jumps_keep_the_replay_consistent():
    """Seeking in either direction keeps later queries exact, and before the first event the state is empty."""
    events = make_two_node_events(with_entangle=True)
    sm, ref = loaded(events), loaded(events)
    ts = sm.time_array
    for t_seek, t_query in ((ts[-1], ts[0]), (ts[0], ts[-1]), (ts[-1] + 1, ts[1] + 1), (-1, ts[0])):
        sm.seek(t_seek)
        _assert_matches_reference(sm, ref, t_query)
    empty = sm.snapshot_at(-1)
    fields = (
        "qubits", "cbits", "ent_graph", "entangled_states", "inflight_qubits", "inflight_cbits", "removed_qubits",
        "removed_cbits", "measured_qubits", "lost_qubits", "gate_qubits", "measuring_qubits",
        "graph_measuring_qubits", "live_qubit_labels",
    )  # fmt: skip
    assert not any(getattr(empty, name) for name in fields) and not sm.qubits


def test_returned_snapshots_and_given_lists_never_change():
    """A returned snapshot keeps its content while the manager moves, jumps back or loads another trace,
    and the manager never changes the list it is given, even when it loads that list again or is reset.
    """
    events = make_random_events(7)
    sm, ref = loaded(events, interval=16), loaded(events)
    t = sm.time_array[len(sm.time_array) // 2]
    snap, expected = sm.snapshot_at(t), ref._snapshot_at_uncached(t)

    def history(s):
        sets = (s.measured_qubits, s.removed_qubits, s.discarded_qubits, s.lost_qubits, s.removed_cbits)
        topology = (dict(s.nodes), list(s.channels))
        return (*topology, dict(s.qubits), dict(s.cbits), *map(frozenset, sets), s.live_qubits, s.live_cbits)

    before = history(snap)
    sm.snapshot_at(sm.t_max)
    sm.snapshot_at(0)
    sm._snapshot_at_uncached(sm.time_array[3])
    assert snap == expected
    sm.load_events(make_two_node_events())
    sm.snapshot_at(sm.t_max)
    assert history(snap) == before == history(expected)

    given = make_two_node_events()
    first, second = loaded(given), loaded(given)
    first.load_events(given)
    assert len(first.events) == len(given)
    first.reset()
    assert given == make_two_node_events() and len(second.events) == len(given)


def test_checkpoints_hold_the_live_state_and_bound_every_jump(monkeypatch):
    """Checkpoints hold only the live state, and a jump anywhere replays at most two checkpoint intervals."""
    sm = loaded(make_bounded_events())
    created = len(sm.snapshot_at(sm.t_max).qubits)
    assert created == 1200 and len(sm._checkpoints) >= 10
    assert len(sm._actions) > 20 * sm.checkpoint_interval
    for _, snap in sm._checkpoints:
        assert len(snap.live_qubits) <= 2 and len(snap.ent_graph) <= 2
        assert sum(snap.measured_per_node.values()) <= created
        assert not hasattr(snap, "qubits") and not hasattr(snap, "measured_qubits")
    applied = []
    apply = sm._apply_action
    monkeypatch.setattr(sm, "_apply_action", lambda kind, event: (applied.append(kind), apply(kind, event))[1])
    for t in (0, sm.t_max, sm.time_array[7], sm.time_array[-9], sm.t_max // 2, sm.time_array[3]):
        applied.clear()
        sm.seek(t)
        assert len(applied) <= 2 * sm.checkpoint_interval, f"{len(applied)} actions replayed to reach t={t}"


def test_checkpoint_interval_must_be_a_positive_integer():
    """A checkpoint interval that is not a positive integer is rejected."""
    for interval in (0, -1, 2.5, "16", None):
        with pytest.raises(ValueError, match="checkpoint_interval"):
            SimulationStateManager(checkpoint_interval=interval)
