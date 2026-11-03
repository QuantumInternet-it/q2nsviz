# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

"""Trace builders shared by the tests."""

from __future__ import annotations

import itertools
import random
from pathlib import Path

from q2nsviz import SimulationStateManager


def loaded(source: list[dict] | str | Path, interval: int = 256) -> SimulationStateManager:
    """Return a manager with *source* loaded and checkpoints every *interval* actions."""
    manager = SimulationStateManager(checkpoint_interval=interval)
    manager.load_events(source)
    return manager


def make_two_node_events(*, with_entangle: bool = False) -> list[dict]:
    """Return a minimal valid event list: Alice and Bob with one quantum channel.

    Timeline when *with_entangle* is False:  [0, 10]
    Timeline when *with_entangle* is True:   [0, 10, 100, 125, 150]
    (the entangle gate starts at t=100 and commits at t=150)
    """
    events: list[dict] = [
        {"type": "createNode", "t_ns": 0, "label": "Alice", "x": 25.0, "y": 50.0},
        {"type": "createNode", "t_ns": 0, "label": "Bob", "x": 75.0, "y": 50.0},
        {"type": "createChannel", "t_ns": 0, "from": "Alice", "to": "Bob", "kind": "quantum"},
        {"type": "createQubit", "t_ns": 10, "label": "q0", "node": "Alice"},
        {"type": "createQubit", "t_ns": 10, "label": "q1", "node": "Bob"},
    ]
    if with_entangle:
        events.append({"type": "entangle", "t_ns": 150, "duration_ns": 50, "bits": ["q0", "q1"]})
    return events


def make_linear_graph_state_events() -> list[dict]:
    """Three-qubit linear graph state: q0--q1--q2 (edges added at t=100).

    Useful for testing graph-state measurement operations where removing or
    measuring the central qubit q1 changes the topology for q0 and q2.
    """
    return [
        {"type": "createNode", "t_ns": 0, "label": "Alice", "x": 25.0, "y": 50.0},
        {"type": "createNode", "t_ns": 0, "label": "Bob", "x": 75.0, "y": 50.0},
        {"type": "createChannel", "t_ns": 0, "from": "Alice", "to": "Bob", "kind": "quantum"},
        {"type": "createQubit", "t_ns": 10, "label": "q0", "node": "Alice"},
        {"type": "createQubit", "t_ns": 10, "label": "q1", "node": "Alice"},
        {"type": "createQubit", "t_ns": 10, "label": "q2", "node": "Bob"},
        {"type": "entangle", "t_ns": 100, "bits": ["q0", "q1"]},
        {"type": "entangle", "t_ns": 100, "bits": ["q1", "q2"]},
    ]


def make_random_events(seed: int, n_steps: int = 400) -> list[dict]:
    """Random, chronologically consistent trace for comparing the two replay paths.

    Qubits and classical bits are created under fresh labels, entangled,
    sent (never while already in flight), measured in the computational
    basis or as graph-state vertices, lost, discarded and removed, with
    events sharing a timestamp and operations carrying a duration.  Labels
    stay in use after their qubit is measured or removed, so that late
    events on dead qubits are exercised as well.
    """
    rng = random.Random(seed)
    nodes = ["A", "B", "C", "D"]
    events: list[dict] = [
        {"type": "createNode", "t_ns": 0, "label": n, "x": 20.0 * i, "y": 50.0} for i, n in enumerate(nodes)
    ]
    events += [
        {"type": "createChannel", "t_ns": 0, "from": a, "to": b, "kind": "quantum"}
        for a, b in itertools.pairwise(nodes)
    ]
    qubits: list[str] = []
    cbits: list[str] = []
    busy: dict[str, int] = {}
    t = 10
    for _ in range(n_steps):
        t += rng.choice((0, 0, 5, 20, 60))
        duration = rng.choice((0, 0, 4, 15))
        kind = rng.choice(
            (
                "create",
                "create",
                "entangle",
                "entangle",
                "send",
                "measure",
                "graph",
                "remove",
                "cbit",
                "sendc",
                "removec",
            )
        )
        if kind == "create" or len(qubits) < 3:
            label = f"q{len(qubits)}"
            qubits.append(label)
            events.append({"type": "createQubit", "t_ns": t, "label": label, "node": rng.choice(nodes)})
        elif kind == "entangle":
            event = {"type": "entangle", "t_ns": t, "bits": rng.sample(qubits[-12:], rng.choice((2, 2, 3)))}
            if duration:
                event["duration_ns"] = duration
            events.append(event)
        elif kind == "send":
            label = rng.choice(qubits[-12:])
            if busy.get(label, 0) <= t:
                busy[label] = t + rng.choice((5, 30, 80))
                events.append(
                    {
                        "type": "sendQubit",
                        "t0_ns": t,
                        "t1_ns": busy[label],
                        "bit": label,
                        "from": rng.choice(nodes),
                        "to": rng.choice(nodes),
                    }
                )
        elif kind == "measure":
            event = {"type": "measure", "t_ns": t, "bit": rng.choice(qubits[-12:]), "base": "Z"}
            if duration:
                event["duration_ns"] = duration
            events.append(event)
        elif kind == "graph":
            event = {
                "type": "graphMeasure",
                "t_ns": t,
                "bit": rng.choice(qubits[-12:]),
                "base": rng.choice("XYZ"),
                "supportNode": rng.choice(qubits[-12:]),
            }
            if duration:
                event["duration_ns"] = duration
            events.append(event)
        elif kind == "remove":
            event = {"type": "removeQubit", "t_ns": t, "bit": rng.choice(qubits[-12:])}
            reason = rng.choice(("lost", "discarded", None))
            if reason:
                event["reason"] = reason
            events.append(event)
        elif kind == "cbit":
            label = f"c{len(cbits)}"
            cbits.append(label)
            events.append({"type": "createCbit", "t_ns": t, "label": label, "node": rng.choice(nodes)})
        elif kind == "sendc" and cbits:
            label = rng.choice(cbits[-6:])
            if busy.get(label, 0) <= t:
                busy[label] = t + rng.choice((5, 30))
                events.append(
                    {
                        "type": "sendCbit",
                        "t0_ns": t,
                        "t1_ns": busy[label],
                        "bit": label,
                        "from": rng.choice(nodes),
                        "to": rng.choice(nodes),
                    }
                )
        elif kind == "removec" and cbits:
            events.append({"type": "removeCbit", "t_ns": t, "bit": rng.choice(cbits[-6:])})
    return events


def make_bounded_events(n_rounds: int = 600) -> list[dict]:
    """Long trace whose live state stays small: every round creates a pair, entangles
    it, sends one half, then measures and removes both qubits.  The qubits ever
    created grow with the rounds, the live ones never exceed two.
    """
    events: list[dict] = [
        {"type": "createNode", "t_ns": 0, "label": "Alice", "x": 25.0, "y": 50.0},
        {"type": "createNode", "t_ns": 0, "label": "Bob", "x": 75.0, "y": 50.0},
        {"type": "createChannel", "t_ns": 0, "from": "Alice", "to": "Bob", "kind": "quantum"},
    ]
    t = 100
    for i in range(n_rounds):
        a, b = f"a{i}", f"b{i}"
        events += [
            {"type": "createQubit", "t_ns": t, "label": a, "node": "Alice"},
            {"type": "createQubit", "t_ns": t, "label": b, "node": "Alice"},
            {"type": "entangle", "t_ns": t + 20, "duration_ns": 10, "bits": [a, b]},
            {"type": "sendQubit", "t0_ns": t + 20, "t1_ns": t + 60, "bit": b, "from": "Alice", "to": "Bob"},
            {"type": "measure", "t_ns": t + 70, "bit": a, "base": "Z"},
            {"type": "measure", "t_ns": t + 70, "bit": b, "base": "Z"},
            {"type": "removeQubit", "t_ns": t + 80, "bit": a, "reason": "discarded"},
            {"type": "removeQubit", "t_ns": t + 80, "bit": b, "reason": "lost" if i % 5 == 0 else "discarded"},
        ]
        t += 100
    return events
