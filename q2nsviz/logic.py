# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

import bisect
import itertools
import json
import logging
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Set
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_NEVER = sys.maxsize

_TIMED_EVENT_TYPES = frozenset(
    {"createQubit", "createCbit", "entangle", "measure", "graphMeasure", "removeQubit", "removeCbit", "traceText"}
)
_TRANSFER_EVENT_TYPES = frozenset({"sendQubit", "sendCbit", "sendPacket"})
_UNTIMED_EVENT_TYPES = frozenset({"traceFormat", "createNode", "createChannel"})
_SUPPORTED_EVENT_TYPES = _UNTIMED_EVENT_TYPES | _TIMED_EVENT_TYPES | _TRANSFER_EVENT_TYPES


class _UnreplayableError(Exception):
    """An event that cannot be replayed; the message says why, and the event is skipped."""


def _absent(event: dict[str, Any], field: str) -> str:
    """Describe a field without a value: missing from *event*, or null."""
    return f"'{field}' is {'null' if field in event else 'missing'}"


def _index_before_skipping(idx: int, skipped: list[int]) -> int:
    """Map *idx* back to the list given to ``load_events()``, from which the sorted *skipped* were removed."""
    for dropped in skipped:
        if dropped > idx:
            break
        idx += 1
    return idx


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class Node:
    """A network node with a canvas-relative position.

    @param label   Unique identifier used in events and displayed on the canvas.
    @param x_pct   Horizontal position as a percentage [0, 100] of the layout area.
    @param y_pct   Vertical position as a percentage [0, 100] of the layout area.
    @param has_explicit_position:   True when (x, y) were set by a createNode event;
                                    False triggers the automatic circular layout.
    @ingroup q2nsviz_engine
    """

    label: str
    x_pct: float
    y_pct: float
    has_explicit_position: bool = False


@dataclass
class Channel:
    """A directed communication link between two network nodes.

    @param from_node    Label of the source node.
    @param to_node      Label of the destination node.
    @param kind         Channel type: ``"quantum"`` or ``"classical"``.
                        Unknown kinds are stored but not rendered by the canvas.
    @ingroup q2nsviz_engine
    """

    from_node: str
    to_node: str
    kind: str  # "quantum" or "classical"


@dataclass
class Qubit:
    """A qubit residing at a network node, tracked by label.

    @param label    Unique identifier matching the Q2NS ``createQubit`` label field.
    @param node     Current host node label.  Updated by ``sendQubit`` events.
                    ``None`` while the qubit is in transit.
    @ingroup q2nsviz_engine
    """

    label: str
    node: str | None = None


@dataclass
class ClassicalBit:
    """A classical bit residing at a network node, tracked by label.

    @param label    Unique identifier matching the Q2NS ``createCbit`` label field.
    @param node     Current host node label.  Updated by ``sendCbit`` events.
                    ``None`` while the bit is in transit.
    @ingroup q2nsviz_engine
    """

    label: str
    node: str | None = None


# ---------------------------------------------------------------------------
# Replay checkpoint (used by the incremental replay engine)
# ---------------------------------------------------------------------------


@dataclass
class _StateSnapshot:
    """Replay state captured at one checkpoint of the action stream.

    Produced by ``_build_checkpoints()`` and consumed by ``snapshot_at()``,
    which restores the nearest checkpoint at or before the requested time
    and replays the remaining actions.  Only the part of the state that can
    shrink is stored here -- the entanglement graph, the live qubits and
    classical bits, the marker counts and the operation windows -- so a
    checkpoint is as large as the live state, not as the history of the
    trace.  Everything that only accumulates (the qubits ever created, the
    measured and removed ones, ...) is recorded once per trace and read
    through the replay position; see ``SimulationStateManager._build_history()``.
    Containers are stored as copies so a restore cannot corrupt the stored
    snapshot.  Operation-window sets (inflight, gate, measuring) are stored
    as reference counters so that overlapping windows on the same label
    survive a restore-and-continue.
    @ingroup q2nsviz_engine
    """

    ent_graph: dict[str, frozenset[str]]
    live_qubits: tuple[str, ...]
    live_cbits: tuple[str, ...]
    measured_per_node: dict[str, int]
    lost_per_node: dict[str, int]
    qubits_per_node: dict[str, int]
    inflight_qubits: dict[str, int]
    inflight_cbits: dict[str, int]
    gate_qubits: dict[str, int]
    measuring_qubits: dict[str, int]
    graph_measuring_qubits: dict[str, int]


@dataclass
class _ReferenceState:
    """Plain containers filled by the from-scratch reference replay."""

    qubits: dict[str, "Qubit"] = field(default_factory=dict)
    cbits: dict[str, "ClassicalBit"] = field(default_factory=dict)
    measured_qubits: set[str] = field(default_factory=set)
    removed_qubits: set[str] = field(default_factory=set)
    discarded_qubits: set[str] = field(default_factory=set)
    removed_cbits: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Read-only views of the history of a trace at one replay position
# ---------------------------------------------------------------------------


class _FrozenSetLike(Set):
    """Read-only set that answers like the ``frozenset`` it stands for.

    Operators, comparisons, ``len()``, membership and iteration come from
    ``collections.abc.Set``; the named methods of ``frozenset``, hashing,
    copying and pickling are added here, each through the plain
    ``frozenset`` of the same labels.
    """

    __slots__ = ()

    @classmethod
    def _from_iterable(cls, iterable: Iterable[str]) -> frozenset[str]:
        return frozenset(iterable)

    def copy(self) -> frozenset[str]:
        return frozenset(self)

    def union(self, *others: Iterable[str]) -> frozenset[str]:
        return frozenset(self).union(*others)

    def intersection(self, *others: Iterable[str]) -> frozenset[str]:
        return frozenset(self).intersection(*others)

    def difference(self, *others: Iterable[str]) -> frozenset[str]:
        return frozenset(self).difference(*others)

    def symmetric_difference(self, other: Iterable[str]) -> frozenset[str]:
        return frozenset(self).symmetric_difference(other)

    def issubset(self, other: Iterable[str]) -> bool:
        return frozenset(self).issubset(other)

    def issuperset(self, other: Iterable[str]) -> bool:
        return frozenset(self).issuperset(other)

    def __hash__(self) -> int:
        return hash(frozenset(self))

    def __reduce__(self):
        return (frozenset, (tuple(self),))

    def __repr__(self) -> str:
        return repr(frozenset(self))


class _LabelsBefore(_FrozenSetLike):
    """Read-only set of the labels first recorded before a replay position."""

    __slots__ = ("_first", "_n", "_order", "_pos")

    def __init__(self, order: list[str], firsts: list[int], first: dict[str, int], pos: int):
        self._order = order
        self._first = first
        self._pos = pos
        self._n = bisect.bisect_left(firsts, pos)

    def __contains__(self, label: object) -> bool:
        try:
            return self._first[label] < self._pos
        except (KeyError, TypeError):
            return False

    def __iter__(self) -> Iterator[str]:
        return itertools.islice(self._order, self._n)

    def __len__(self) -> int:
        return self._n


class _LostLabels(_FrozenSetLike):
    """Read-only set of the lost qubits at a replay position.

    A qubit is lost while it is removed and neither measured nor discarded.
    """

    __slots__ = ("_d_first", "_m_first", "_n", "_pos", "_r_first", "_removed")

    def __init__(
        self,
        removed: _LabelsBefore,
        r_first: dict[str, int],
        m_first: dict[str, int],
        d_first: dict[str, int],
        pos: int,
        n: int,
    ):
        self._removed = removed
        self._r_first = r_first
        self._m_first = m_first
        self._d_first = d_first
        self._pos = pos
        self._n = n

    def __contains__(self, label: object) -> bool:
        pos = self._pos
        try:
            return (
                self._r_first[label] < pos
                and self._m_first.get(label, _NEVER) >= pos
                and self._d_first.get(label, _NEVER) >= pos
            )
        except (KeyError, TypeError):
            return False

    def __iter__(self) -> Iterator[str]:
        pos, measured, discarded = self._pos, self._m_first, self._d_first
        return (
            label
            for label in self._removed
            if measured.get(label, _NEVER) >= pos and discarded.get(label, _NEVER) >= pos
        )

    def __len__(self) -> int:
        return self._n


class _RecordsBefore(Mapping):
    """Read-only mapping of every label created before a replay position to its record.

    The record (a ``Qubit`` or a ``ClassicalBit``) carries the host node at
    that position, looked up in the list of the node changes of the label.
    Iteration follows the creation order.
    """

    __slots__ = ("_first", "_n", "_node_at", "_nodes", "_order", "_pos", "_record")

    def __init__(
        self,
        record: type,
        order: list[str],
        firsts: list[int],
        first: dict[str, int],
        node_at: dict[str, list[int]],
        nodes: dict[str, list[str | None]],
        pos: int,
    ):
        self._record = record
        self._order = order
        self._first = first
        self._node_at = node_at
        self._nodes = nodes
        self._pos = pos
        self._n = bisect.bisect_left(firsts, pos)

    def __getitem__(self, label: str):
        try:
            created = self._first[label] < self._pos
        except (KeyError, TypeError):
            created = False
        if not created:
            raise KeyError(label)
        changes = self._node_at[label]
        last = bisect.bisect_left(changes, self._pos) - 1 if len(changes) > 1 else 0
        return self._record(label=label, node=self._nodes[label][last])

    def __contains__(self, label: object) -> bool:
        try:
            return self._first[label] < self._pos
        except (KeyError, TypeError):
            return False

    def __iter__(self) -> Iterator[str]:
        return itertools.islice(self._order, self._n)

    def __len__(self) -> int:
        return self._n

    def copy(self) -> dict:
        return dict(self)

    def __reduce__(self):
        return (dict, (list(self.items()),))

    def __repr__(self) -> str:
        return repr(dict(self))


# ---------------------------------------------------------------------------
# Union-Find (for entanglement groups)
# ---------------------------------------------------------------------------


class UnionFind:
    """Disjoint-set data structure with path compression and union by rank.

    Used by ``SimulationStateManager`` to compute the connected components of
    the entanglement graph.
    @ingroup q2nsviz_engine
    """

    def __init__(self):
        self.parent: dict[str, str] = {}
        self.rank: dict[str, int] = {}

    def find(self, x: str) -> str:
        """Find the root representative of the set containing *x*.

        Inserts *x* into the structure on first access.  Uses iterative
        two-pass path compression so the call stack never grows with set size.

        @param x  Element label to look up.
        @returns  Root representative of the component containing *x*.
        """
        if x not in self.parent:
            self.parent[x] = x
            self.rank[x] = 0
        root = x
        while self.parent[root] != root:
            if self.parent[root] not in self.parent:
                self.parent[self.parent[root]] = self.parent[root]
                self.rank[self.parent[root]] = 0
            root = self.parent[root]
        node = x
        while node != root:
            nxt = self.parent[node]
            self.parent[node] = root
            node = nxt
        return root

    def union(self, a: str, b: str):
        """Merge the sets containing *a* and *b* using union by rank.

        @param a  First element label.
        @param b  Second element label.
        """
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            self.parent[ra] = rb
        elif self.rank[ra] > self.rank[rb]:
            self.parent[rb] = ra
        else:
            self.parent[rb] = ra
            self.rank[ra] += 1

    def groups(self) -> dict[str, list[str]]:
        """Return all components as ``{root: [members]}``.

        @returns  Dictionary mapping each component root to its member list.
                  Every element appears in exactly one list.
        """
        result: dict[str, list[str]] = defaultdict(list)
        for x in list(self.parent.keys()):
            result[self.find(x)].append(x)
        return dict(result)


# ---------------------------------------------------------------------------
# Public snapshot (returned by SimulationStateManager.snapshot_at)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """Immutable view of the reconstructed network state at one instant.

    Returned by ``SimulationStateManager.snapshot_at()``.  This is the unit
    of state that the ``QuantumVisualizerWindow`` controller dispatches to
    the views, and the object a script inspects after reconstructing a
    chosen simulation time.  Dynamic containers are copies or immutable
    views; advancing the manager afterwards never mutates an
    already-returned ``Snapshot``.

    The fields that describe the live state (``ent_graph``,
    ``entangled_states``, ``live_qubits``, the operation windows, ...) are
    plain immutable containers.  The fields that describe the history of
    the trace (``qubits``, ``cbits``, ``measured_qubits``,
    ``removed_qubits``, ``discarded_qubits``, ``lost_qubits``,
    ``removed_cbits``) are read-only mappings and sets: membership tests,
    lookups and ``len()`` do not depend on the length of the trace, and
    only iterating over them does.

    @param t_ns              Simulation timestamp this snapshot reflects.
    @param nodes             Node topology (label -> ``Node``), built once at load time.
    @param channels          Channel list, built once at load time.
    @param qubits            Every qubit created up to ``t_ns`` (label -> ``Qubit``, with its current host node).
    @param cbits             Every classical bit created up to ``t_ns`` (label -> ``ClassicalBit``).
    @param ent_graph         Entanglement-graph adjacency (label -> neighbor labels);
                             vertices with no edges are omitted.
    @param entangled_states  Entangled components of two or more qubits, keyed by the
                             lexicographically smallest member (root -> sorted member tuple).
    @param measured_qubits   Qubits measured at or before ``t_ns``.
    @param removed_qubits    Qubits explicitly removed from the simulation.
    @param discarded_qubits  Qubits removed with ``reason == "discarded"``.
    @param lost_qubits       ``removed_qubits - measured_qubits - discarded_qubits``.
    @param live_qubit_labels Qubits neither measured nor removed.
    @param live_qubits       The same qubits, in the order of their creation.
    @param live_cbits        Classical bits not removed, in the order of their creation.
    @param measured_per_node Number of measured qubits hosted at each node (node -> count;
                             nodes with none are omitted).
    @param lost_per_node     Number of lost qubits last hosted at each node, likewise.
    @param qubits_per_node   Number of qubits hosted at each node and not removed, likewise.
    @param inflight_qubits   Qubits in transit inside a ``sendQubit`` window.
    @param inflight_cbits    Classical bits in transit inside a ``sendCbit`` window.
    @param gate_qubits       Qubits inside an ``entangle`` processing window
                             (``[t_ns - duration_ns, t_ns)``; the edges commit at ``t_ns``).
    @param measuring_qubits  Qubits inside a ``measure`` ``duration_ns`` window.
    @param graph_measuring_qubits  Qubits inside a ``graphMeasure`` ``duration_ns`` window.
    @param removed_cbits     Classical bits removed by ``removeCbit``.
    @ingroup q2nsviz_engine
    """

    t_ns: int
    nodes: dict[str, Node]
    channels: list[Channel]
    qubits: Mapping[str, Qubit]
    cbits: Mapping[str, ClassicalBit]
    ent_graph: dict[str, frozenset[str]]
    entangled_states: dict[str, tuple[str, ...]]
    measured_qubits: Set[str]
    removed_qubits: Set[str]
    discarded_qubits: Set[str]
    lost_qubits: Set[str]
    live_qubit_labels: frozenset[str]
    inflight_qubits: frozenset[str]
    inflight_cbits: frozenset[str]
    gate_qubits: frozenset[str]
    measuring_qubits: frozenset[str]
    graph_measuring_qubits: frozenset[str]
    removed_cbits: Set[str]
    live_qubits: tuple[str, ...] = ()
    live_cbits: tuple[str, ...] = ()
    measured_per_node: Mapping[str, int] = field(default_factory=dict)
    lost_per_node: Mapping[str, int] = field(default_factory=dict)
    qubits_per_node: Mapping[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Simulation State Manager
# ---------------------------------------------------------------------------


class SimulationStateManager:
    """Replays a Q2NS simulation event stream and exposes the quantum state.

    Usage pattern::

        sm = SimulationStateManager()
        sm.load_events(parsed_events)
        snap = sm.snapshot_at(t_ns)
        groups = snap.entangled_states

    Key invariants
    ---------------
    - ``snapshot_at(t_ns)`` returns an immutable ``Snapshot`` carrying all
      per-instant state; prefer its fields over the query helpers.  The
      helpers reflect the state positioned by the most recent
      ``snapshot_at()`` call; calling them on a fresh instance returns
      empty results silently.
    - ``ent_graph`` is restored or advanced to the requested time on every
      ``snapshot_at()`` call.  Do not cache pointers to its contents.
    - Only the live state is replayed and checkpointed: the entanglement
      graph, the live qubits and classical bits, and the operation windows.
      What only accumulates along a trace -- the qubits ever created, their
      host nodes, the measured, removed and discarded ones -- is recorded
      once at load time and read through the replay position.  A checkpoint
      is therefore as large as the live state, and moving to a time *t*
      costs a checkpoint restore plus at most ``checkpoint_interval``
      actions, whatever the length of the trace.
    - The class is **not** thread-safe; all calls must originate from the
      Qt main thread.

    JSON event types handled
    -------------------------
    ``createNode``, ``createChannel``,
    ``createQubit``, ``sendQubit``, ``removeQubit``,
    ``createCbit``, ``sendCbit``, ``removeCbit``,
    ``entangle``, ``measure``, ``graphMeasure``,
    ``sendPacket``, ``traceText``, and the ``traceFormat`` header.
    Events of any other type are reported in ``validation_issues``, once
    per type, and not replayed.
    @ingroup q2nsviz_engine
    """

    def __init__(self, checkpoint_interval: int = 256):
        """Initialize all tracking collections to empty state.

        Call ``reset()`` to return to this state after loading events,
        or ``load_events()`` to populate from a parsed trace file.

        @param checkpoint_interval  Actions replayed between two stored checkpoints.
        @warning                    Raises ``ValueError`` if it is not a positive integer.
        """
        if not isinstance(checkpoint_interval, int) or checkpoint_interval < 1:
            raise ValueError(f"checkpoint_interval must be a positive integer, got {checkpoint_interval!r}")
        self.checkpoint_interval = checkpoint_interval
        self.validation_issues: list[str] = []
        self.nodes: dict[str, Node] = {}
        self.channels: list[Channel] = []
        self.ent_graph: dict[str, set[str]] = defaultdict(set)
        self.events: list[dict[str, Any]] = []
        self.events_by_type: dict[str, list[dict[str, Any]]] = {}
        self.log_events: list[dict[str, Any]] = []
        self._log_times: list[int] = []
        self.t_max: int = 0
        self.time_array: list[int] = []
        # Replay engine: (t_ns, event_idx, phase, kind, event) actions,
        # sparse checkpoints, and the (t_ns, next_action_idx) live cursor.
        self._actions: list[tuple[int, int, int, str, dict[str, Any]]] = []
        self._checkpoints: list[tuple[int, _StateSnapshot]] = []
        self._checkpoint_times: list[int] = []
        self._cursor: tuple[int, int] | None = None
        self._win_inflight_qubits: dict[str, int] = {}
        self._win_inflight_cbits: dict[str, int] = {}
        self._win_gate: dict[str, int] = {}
        self._win_measuring: dict[str, int] = {}
        self._win_graph_measuring: dict[str, int] = {}
        self._live_qubits: dict[str, None] = {}
        self._live_cbits: dict[str, None] = {}
        self._measured_per_node: dict[str, int] = {}
        self._lost_per_node: dict[str, int] = {}
        self._present_per_node: dict[str, int] = {}
        self._pos: int = 0
        self._ent_version: int = 0
        self._ref: _ReferenceState | None = None
        self._notes: list[tuple[int, str]] | None = None
        self._clear_history()

    # -- History of the trace, read through the replay position ---------------

    def _clear_history(self) -> None:
        """Start empty records.  New objects, so earlier snapshots keep theirs."""
        self._q_order: list[str] = []
        self._q_firsts: list[int] = []
        self._q_first: dict[str, int] = {}
        self._q_node_at: dict[str, list[int]] = {}
        self._q_nodes: dict[str, list[str | None]] = {}
        self._c_order: list[str] = []
        self._c_firsts: list[int] = []
        self._c_first: dict[str, int] = {}
        self._c_node_at: dict[str, list[int]] = {}
        self._c_nodes: dict[str, list[str | None]] = {}
        self._m_order: list[str] = []
        self._m_firsts: list[int] = []
        self._m_first: dict[str, int] = {}
        self._r_order: list[str] = []
        self._r_firsts: list[int] = []
        self._r_first: dict[str, int] = {}
        self._d_order: list[str] = []
        self._d_firsts: list[int] = []
        self._d_first: dict[str, int] = {}
        self._rc_order: list[str] = []
        self._rc_firsts: list[int] = []
        self._rc_first: dict[str, int] = {}
        self._lost_starts: list[int] = []
        self._lost_ends: list[int] = []
        self._marker_deltas: dict[int, list[tuple[int, str, int]]] = {}

    @property
    def qubits(self) -> Mapping[str, Qubit]:
        """Every qubit created up to the positioned time (label -> ``Qubit``)."""
        if self._ref is not None:
            return self._ref.qubits
        return _RecordsBefore(
            Qubit, self._q_order, self._q_firsts, self._q_first, self._q_node_at, self._q_nodes, self._pos
        )

    @property
    def cbits(self) -> Mapping[str, ClassicalBit]:
        """Every classical bit created up to the positioned time (label -> ``ClassicalBit``)."""
        if self._ref is not None:
            return self._ref.cbits
        return _RecordsBefore(
            ClassicalBit, self._c_order, self._c_firsts, self._c_first, self._c_node_at, self._c_nodes, self._pos
        )

    @property
    def measured_qubits(self) -> Set[str]:
        """Qubits measured at or before the positioned time."""
        if self._ref is not None:
            return self._ref.measured_qubits
        return _LabelsBefore(self._m_order, self._m_firsts, self._m_first, self._pos)

    @property
    def removed_qubits(self) -> Set[str]:
        """Qubits removed at or before the positioned time."""
        if self._ref is not None:
            return self._ref.removed_qubits
        return _LabelsBefore(self._r_order, self._r_firsts, self._r_first, self._pos)

    @property
    def discarded_qubits(self) -> Set[str]:
        """Qubits removed with ``reason == "discarded"`` at or before the positioned time."""
        if self._ref is not None:
            return self._ref.discarded_qubits
        return _LabelsBefore(self._d_order, self._d_firsts, self._d_first, self._pos)

    @property
    def removed_cbits(self) -> Set[str]:
        """Classical bits removed at or before the positioned time."""
        if self._ref is not None:
            return self._ref.removed_cbits
        return _LabelsBefore(self._rc_order, self._rc_firsts, self._rc_first, self._pos)

    def _is_measured(self, label: str) -> bool:
        if self._ref is not None:
            return label in self._ref.measured_qubits
        return self._m_first.get(label, _NEVER) < self._pos

    def _is_removed(self, label: str) -> bool:
        if self._ref is not None:
            return label in self._ref.removed_qubits
        return self._r_first.get(label, _NEVER) < self._pos

    def _build_history(self) -> None:
        """Record, in one pass over the actions, everything that only accumulates.

        For every qubit and classical bit: the position of its creation and
        of each change of its host node.  For the measured, removed and
        discarded sets: the position at which each label first enters.  From
        these, the content of any such set at a replay position is a prefix
        of the record, and the host node of a qubit is one binary search
        away; nothing of it has to be replayed or copied into a checkpoint.

        The pass also derives the changes of the per-node counts -- measured
        qubits, lost qubits, qubits not removed -- keyed by the position that
        causes them, so that the replay keeps those counts current without
        scanning the history.
        @ingroup q2nsviz_engine
        """
        self._clear_history()
        q_first, q_order, q_node_at, q_nodes = self._q_first, self._q_order, self._q_node_at, self._q_nodes
        c_first, c_order, c_node_at, c_nodes = self._c_first, self._c_order, self._c_node_at, self._c_nodes
        m_first, m_order = self._m_first, self._m_order
        r_first, r_order = self._r_first, self._r_order
        d_first, d_order = self._d_first, self._d_order
        rc_first, rc_order = self._rc_first, self._rc_order
        deltas = self._marker_deltas
        shown: tuple[dict[str, str], dict[str, str], dict[str, str]] = ({}, {}, {})

        def refresh(k: int, label: str) -> None:
            node = q_nodes[label][-1] if label in q_first else None
            measured = label in m_first
            removed = label in r_first
            lost = removed and not measured and label not in d_first
            for which, flag in ((0, measured), (1, lost), (2, not removed)):
                wanted = node if flag and node else None
                have = shown[which].get(label)
                if have == wanted:
                    continue
                bucket = deltas.setdefault(k, [])
                if have is not None:
                    bucket.append((which, have, -1))
                if wanted is not None:
                    bucket.append((which, wanted, 1))
                    shown[which][label] = wanted
                else:
                    del shown[which][label]

        for k, (_t, _idx, _phase, kind, event) in enumerate(self._actions):
            if kind == "createQubit":
                label = event["label"]
                if label not in q_first:
                    q_first[label] = k
                    q_order.append(label)
                    q_node_at[label] = [k]
                    q_nodes[label] = [event.get("node")]
                else:
                    q_node_at[label].append(k)
                    q_nodes[label].append(event.get("node"))
                refresh(k, label)
            elif kind == "arriveEndQubit":
                bit = event["bit"]
                if bit in q_first:
                    q_node_at[bit].append(k)
                    q_nodes[bit].append(event.get("to"))
                    refresh(k, bit)
            elif kind == "createCbit":
                label = event["label"]
                if label not in c_first:
                    c_first[label] = k
                    c_order.append(label)
                    c_node_at[label] = [k]
                    c_nodes[label] = [event.get("node")]
                else:
                    c_node_at[label].append(k)
                    c_nodes[label].append(event.get("node"))
            elif kind == "arriveEndCbit":
                bit = event["bit"]
                if bit in c_first:
                    c_node_at[bit].append(k)
                    c_nodes[bit].append(event.get("to"))
            elif kind in ("measureCommit", "graphMeasureCommit"):
                bit = event.get("bit")
                if bit:
                    if bit not in m_first:
                        m_first[bit] = k
                        m_order.append(bit)
                    refresh(k, bit)
            elif kind == "removeQubit":
                bit = event["bit"]
                if bit not in r_first:
                    r_first[bit] = k
                    r_order.append(bit)
                if event.get("reason") == "discarded" and bit not in d_first:
                    d_first[bit] = k
                    d_order.append(bit)
                refresh(k, bit)
            elif kind == "removeCbit":
                bit = event["bit"]
                if bit not in rc_first:
                    rc_first[bit] = k
                    rc_order.append(bit)

        self._q_firsts = [q_first[label] for label in q_order]
        self._c_firsts = [c_first[label] for label in c_order]
        self._m_firsts = [m_first[label] for label in m_order]
        self._r_firsts = [r_first[label] for label in r_order]
        self._d_firsts = [d_first[label] for label in d_order]
        self._rc_firsts = [rc_first[label] for label in rc_order]
        starts, ends = [], []
        for label in r_order:
            start = r_first[label]
            end = min(m_first.get(label, _NEVER), d_first.get(label, _NEVER))
            if end > start:
                starts.append(start)
                ends.append(end)
        ends.sort()
        self._lost_starts, self._lost_ends = starts, ends

    def _lost_at(self, pos: int) -> _LostLabels:
        removed = _LabelsBefore(self._r_order, self._r_firsts, self._r_first, pos)
        count = bisect.bisect_left(self._lost_starts, pos) - bisect.bisect_left(self._lost_ends, pos)
        return _LostLabels(removed, self._r_first, self._m_first, self._d_first, pos, count)

    def reset(self):
        """Clear all loaded state.

        The containers that outlive a load -- the event list, and the nodes
        and channels held by every ``Snapshot`` -- are replaced rather than
        emptied, so that the list given to ``load_events()`` and the snapshots
        already returned never change.
        """
        self.validation_issues = []
        self.nodes = {}
        self.channels = []
        self.events = []
        self.events_by_type = {}
        self.log_events = []
        self._log_times = []
        self.t_max = 0
        self.time_array.clear()
        self._actions.clear()
        self._checkpoints.clear()
        self._checkpoint_times.clear()
        self._cursor = None
        self._ref = None
        self._pos = 0
        self._clear_history()
        self._clear_replay_state()

    # -- Event loading ------------------------------------------------------

    def load_events(self, source: str | Path | list[dict[str, Any]]):
        """Ingest a trace and build the simulation timeline.

        Accepts either an already-parsed event list or a path to a trace
        file; a path is parsed with ``EventFileParser`` first, with any
        parse errors logged as warnings.  Processes ``createNode`` and
        ``createChannel`` events immediately; all other event types are
        deferred to ``snapshot_at()``.  Runs ``_validate_events()``, keeps the
        issues in ``validation_issues`` and logs them; malformed events are skipped.
        What the replay itself cannot honor -- an entanglement with a qubit
        already measured, a missing or invalid ``supportNode`` -- is found
        during the single full replay made here, and reported with the rest.

        @param source  List of raw event dictionaries from
                       ``EventFileParser``, or the path of a JSON/NDJSON
                       trace file to load.  A list is kept as given, unless
                       events are skipped, and never changed by the manager;
                       it must not be changed while the trace is loaded.

        Calls ``reset()`` before loading, so any previously loaded state is
        discarded.  Each call to ``load_events()`` always starts from a clean
        slate.
        """
        if isinstance(source, str | Path):
            events, errors = EventFileParser.load_from_file(str(source))
            for error in errors:
                logger.warning("Trace parse: %s", error)
        else:
            events = source
        self.reset()
        skipped: list[int] = []
        self.validation_issues = self._validate_events(events, skipped)
        if skipped:
            drop = set(skipped)
            events = [event for idx, event in enumerate(events) if idx not in drop]
        self.events = events

        seen_channels: set[tuple] = set()
        for event in events:
            event_type = event.get("type")

            if event_type == "createNode":
                label = event.get("label")
                if not label:
                    logger.warning("createNode event missing 'label': %s", event)
                    continue
                node = Node(
                    label=label,
                    x_pct=event.get("x", 0.0),
                    y_pct=event.get("y", 0.0),
                    has_explicit_position=("x" in event and "y" in event),
                )
                self.nodes[label] = node

            elif event_type == "createChannel":
                from_node = event.get("from")
                to_node = event.get("to")
                if not from_node or not to_node:
                    logger.warning("createChannel missing 'from'/'to': %s", event)
                    continue
                kind = event.get("kind", "quantum")
                # One undirected line is drawn per {pair, kind}; a link declared in
                # both directions collapses to a single channel.
                key = (*sorted((from_node, to_node)), kind)
                if key in seen_channels:
                    continue
                seen_channels.add(key)
                self.channels.append(Channel(from_node=from_node, to_node=to_node, kind=kind))

        self._build_index()
        self._build_timeline()
        self._build_actions()
        self._build_history()
        self._notes = []
        try:
            self._build_checkpoints()
        finally:
            notes, self._notes = self._notes, None
        if notes:
            reported = []
            for pos, note in notes:
                _, idx, _, _, event = self._actions[pos]
                reported.append(f"Event #{_index_before_skipping(idx, skipped)} ({event['type']}): {note}")
            self.validation_issues.extend(dict.fromkeys(reported))
        for issue in self.validation_issues:
            logger.warning("Trace validation: %s", issue)

    def _build_index(self):
        """Group the events by type, and collect the ``traceText`` events in time order.

        Both indexes are built once per load so that the per-frame consumers --
        the canvas animation passes and ``get_log_events()`` -- never rescan the
        full event list.
        """
        by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for event in self.events:
            by_type[event.get("type", "")].append(event)
        self.events_by_type = dict(by_type)
        self.log_events = sorted(self.events_by_type.get("traceText", []), key=lambda e: e.get("t_ns", 0))
        self._log_times = [e.get("t_ns", 0) for e in self.log_events]

    # -- Timeline -----------------------------------------------------------

    def _build_timeline(self):
        """Build a sorted array of keyframe times from the event list."""
        self.t_max = 0
        for event in self.events:
            if "t_ns" in event and event["t_ns"] is not None:
                self.t_max = max(self.t_max, event["t_ns"])
            if "t1_ns" in event and event["t1_ns"] is not None:
                self.t_max = max(self.t_max, event["t1_ns"])

        time_set: set[int] = set()
        for event in self.events:
            if "t_ns" in event and event["t_ns"] is not None:
                time_set.add(event["t_ns"])
            if "t0_ns" in event and "t1_ns" in event and event["t0_ns"] is not None and event["t1_ns"] is not None:
                t0, t1 = event["t0_ns"], event["t1_ns"]
                time_set.add(t0)
                time_set.add(t1)
                # Interpolation frames for smooth animation
                k_frames = 3
                for k in range(1, k_frames + 1):
                    time_set.add(int(t0 + (k / (k_frames + 1)) * (t1 - t0)))
            if "duration_ns" in event and event.get("t_ns") is not None:
                duration = event["duration_ns"]
                if duration and duration > 0:
                    t_end = event["t_ns"]
                    t_start = max(0, t_end - duration)
                    time_set.add(t_start)
                    # Midpoint keyframe, so stepping cannot skip over the operation ring
                    time_set.add((t_start + t_end) // 2)

        self.time_array = sorted(time_set)

    # -- Validation ---------------------------------------------------------

    def _validate_events(self, events: list[dict[str, Any]], skipped: list[int] | None = None) -> list[str]:
        """Validate the event stream and return a list of issue descriptions.

        Checks performed:
        - Events can be replayed; the indices of those that cannot are appended to *skipped*:
          events without their time, and fields of a type that could not be drawn.
        - Timestamps are non-negative and non-decreasing (transfers by their departure).
        - t0_ns <= t1_ns for movement events (sendQubit, sendCbit, sendPacket).
        - Labels are present, created once, and referenced after createQubit / createNode.
        - duration_ns windows (``[t_ns - duration_ns, t_ns)``) that reach back
          before t=0 or before the referenced qubit existed.
        - Graph-measurement bases are X, Y or Z.
        - Event types are supported; the others are reported once per type.
        """
        issues: list[str] = []
        known_bits: dict[str, int] = {}
        known_nodes: set[str] = set()
        unsupported: dict[str, tuple[int, int]] = {}
        last_t: int = -1

        for idx, ev in enumerate(events):
            try:
                ev_type = ev.get("type", "")
                t = ev.get("t_ns")
                if t is not None:
                    start = t
                elif ev_type in _TIMED_EVENT_TYPES:
                    raise _UnreplayableError(_absent(ev, "t_ns"))
                else:
                    start = ev.get("t0_ns")

                if ev_type in _TRANSFER_EVENT_TYPES:
                    t0 = ev.get("t0_ns")
                    t1 = ev.get("t1_ns")
                    if t0 is None or t1 is None:
                        raise _UnreplayableError(_absent(ev, "t0_ns" if t0 is None else "t1_ns"))
                    if t0 > t1:
                        issues.append(f"Event #{idx} ({ev_type}): t0_ns={t0} > t1_ns={t1}")

                if start is not None:
                    if start < 0:
                        issues.append(f"Event #{idx} ({ev_type}): negative time {start}")
                    if start < last_t:
                        issues.append(
                            f"Event #{idx} ({ev_type}): time {start} precedes the previous time "
                            f"{last_t} (events out of chronological order)"
                        )
                    last_t = max(last_t, start)
                elif ev.get("t_ns", 0) is None or ev.get("t0_ns", 0) is None:
                    raise TypeError("null time")

                if ev_type == "createNode":
                    label = ev.get("label")
                    if not label:
                        issues.append(f"Event #{idx} (createNode): missing 'label' field")
                    else:
                        if not isinstance(label, str):
                            raise _UnreplayableError("'label' is not a string")
                        for coordinate in ("x", "y"):
                            if coordinate in ev and not isinstance(ev[coordinate], int | float):
                                raise _UnreplayableError(f"'{coordinate}' is not a number")
                        if label in known_nodes:
                            issues.append(f"Event #{idx} (createNode): '{label}' already created")
                        known_nodes.add(label)

                elif ev_type == "createChannel":
                    for field in ("from", "to", "kind"):
                        if field in ev and not isinstance(ev[field], str):
                            raise _UnreplayableError(f"'{field}' is not a string")
                    for field in ("from", "to"):
                        ref = ev.get(field)
                        if ref and ref not in known_nodes:
                            issues.append(
                                f"Event #{idx} (createChannel): '{field}' references unknown node '{ref}'"
                            )

                elif ev_type in {"createQubit", "createCbit"}:
                    node = ev.get("node")
                    if node is not None and not isinstance(node, str):
                        raise _UnreplayableError("'node' is not a string")
                    label = ev.get("label")
                    if not label:
                        issues.append(f"Event #{idx} ({ev_type}): missing 'label' field")
                    else:
                        if label in known_bits:
                            issues.append(f"Event #{idx} ({ev_type}): '{label}' already created")
                        known_bits[label] = t if t is not None else 0

                elif ev_type in {"measure", "graphMeasure", "removeQubit"}:
                    if ev_type == "graphMeasure":
                        basis = ev.get("base", "Z")
                        if not isinstance(basis, str):
                            raise _UnreplayableError("'base' is not a string")
                        if basis.upper() not in {"X", "Y", "Z"}:
                            issues.append(
                                f"Event #{idx} (graphMeasure): unknown basis '{basis}', replayed as Z: "
                                "the replayed graph may differ from the simulator's"
                            )
                    qubit_label = ev.get("bit")
                    if not qubit_label:
                        issues.append(f"Event #{idx} ({ev_type}): missing 'bit' field")
                    elif qubit_label not in known_bits:
                        issues.append(
                            f"Event #{idx} ({ev_type}): qubit '{qubit_label}' referenced before createQubit"
                        )
                    if ev_type != "removeQubit" and qubit_label:
                        issues.extend(
                            self._window_issues(idx, ev_type, t, ev.get("duration_ns"), [qubit_label], known_bits)
                        )

                elif ev_type == "removeCbit":
                    cbit_label = ev.get("bit")
                    if not cbit_label:
                        issues.append(f"Event #{idx} ({ev_type}): missing 'bit' field")
                    elif cbit_label not in known_bits:
                        issues.append(
                            f"Event #{idx} ({ev_type}): cbit '{cbit_label}' referenced before createCbit"
                        )

                elif ev_type == "sendQubit":
                    qubit_label = ev.get("bit")
                    if not qubit_label:
                        issues.append(f"Event #{idx} (sendQubit): missing 'bit' field")
                    elif qubit_label not in known_bits:
                        issues.append(
                            f"Event #{idx} (sendQubit): qubit '{qubit_label}' referenced before createQubit"
                        )
                    for field in ("from", "to"):
                        ref = ev.get(field)
                        if ref and ref not in known_nodes:
                            issues.append(f"Event #{idx} (sendQubit): '{field}' references unknown node '{ref}'")

                elif ev_type == "sendCbit":
                    cbit_label = ev.get("bit")
                    if not cbit_label:
                        issues.append(f"Event #{idx} (sendCbit): missing 'bit' field")
                    elif cbit_label not in known_bits:
                        issues.append(f"Event #{idx} (sendCbit): cbit '{cbit_label}' referenced before createCbit")
                    for field in ("from", "to"):
                        ref = ev.get(field)
                        if ref and ref not in known_nodes:
                            issues.append(f"Event #{idx} (sendCbit): '{field}' references unknown node '{ref}'")

                elif ev_type == "sendPacket":
                    label = ev.get("label")
                    if label is not None and not isinstance(label, str):
                        raise _UnreplayableError("'label' is not a string")
                    if "protocol" in ev and not isinstance(ev["protocol"], str):
                        raise _UnreplayableError("'protocol' is not a string")
                    for field in ("from", "to"):
                        ref = ev.get(field)
                        if ref and ref not in known_nodes:
                            issues.append(f"Event #{idx} (sendPacket): '{field}' references unknown node '{ref}'")

                elif ev_type == "entangle":
                    bits = ev.get("bits", [])
                    if len(bits) < 2:
                        issues.append(f"Event #{idx} (entangle): fewer than two qubits in 'bits'")
                    for qubit_label in bits:
                        if qubit_label not in known_bits:
                            if not isinstance(qubit_label, str):
                                raise TypeError("label is not a string")
                            issues.append(
                                f"Event #{idx} (entangle): qubit '{qubit_label}' referenced before createQubit"
                            )
                    issues.extend(self._window_issues(idx, ev_type, t, ev.get("duration_ns"), bits, known_bits))

                elif ev_type == "traceFormat":
                    if ev.get("version") != 2:
                        issues.append(f"Event #{idx}: trace format version {ev.get('version')} is not supported")

                elif not ev_type:
                    issues.append(f"Event #{idx}: missing 'type' field")

                elif ev_type not in _SUPPORTED_EVENT_TYPES:
                    first, count = unsupported.get(ev_type, (idx, 0))
                    unsupported[ev_type] = (first, count + 1)

            except _UnreplayableError as reason:
                issues.append(f"Event #{idx} ({ev_type}): {reason}, skipped")
                if skipped is not None:
                    skipped.append(idx)
            except (AttributeError, TypeError):
                issues.append(f"Event #{idx}: malformed event, skipped")
                if skipped is not None:
                    skipped.append(idx)

        for ev_type, (first, count) in unsupported.items():
            events_of_type = "1 event" if count == 1 else f"{count} events"
            issues.append(f"Event #{first} ({ev_type}): event type not supported, {events_of_type} not replayed")
        return issues

    @staticmethod
    def _window_issues(
        idx: int, ev_type: str, t: int | None, duration: int | None, bits: list[str], known_bits: dict[str, int]
    ) -> list[str]:
        """Check one durationed event's back-window ``[t - duration, t)`` for acausality."""
        issues: list[str] = []
        if t is None or not duration or duration <= 0:
            return issues
        t_start = t - duration
        if t_start < 0:
            issues.append(
                f"Event #{idx} ({ev_type}): duration_ns={duration} exceeds t_ns={t} "
                f"(processing window clipped at t=0)"
            )
        for bit in bits:
            created = known_bits.get(bit)
            if created is not None and t_start < created:
                issues.append(
                    f"Event #{idx} ({ev_type}): window [{t_start}, {t}) starts before "
                    f"createQubit of '{bit}' at t_ns={created} (acausal duration_ns)"
                )
        return issues

    # -- Replay engine ------------------------------------------------------

    def _build_actions(self) -> None:
        """Compile ``self.events`` into a time-sorted list of atomic state actions.

        Each action is ``(t_ns, event_idx, phase, kind, event)``.  Sorting by
        ``(t_ns, event_idx, phase)`` preserves the file order of same-time
        events, so order-sensitive semantics (``entangle`` toggling, measured
        guards) replay exactly as in ``_snapshot_at_uncached()`` for
        chronologically consistent traces.  Events with a ``duration_ns``
        window expand into start/end actions that maintain the operation-ring
        sets; transfers expand into departure/arrival actions.  Malformed
        events are warned about once here and skipped.

        The actions are ordered by ``(t_ns, event index, phase)``, which is unique
        per action, so that sorting never compares two events.
        @ingroup q2nsviz_engine
        """
        actions: list[tuple[int, int, int, str, dict[str, Any]]] = []
        for idx, event in enumerate(self.events):
            event_type = event.get("type")
            t = event.get("t_ns", 0)

            if event_type == "createQubit":
                if not event.get("label"):
                    logger.warning("createQubit event missing 'label': %s", event)
                    continue
                actions.append((t, idx, 0, "createQubit", event))

            elif event_type == "createCbit":
                if not event.get("label"):
                    logger.warning("createCbit event missing 'label': %s", event)
                    continue
                actions.append((t, idx, 0, "createCbit", event))

            elif event_type == "sendQubit":
                if not event.get("bit"):
                    logger.warning("sendQubit event missing 'bit': %s", event)
                    continue
                actions.append((event["t0_ns"], idx, 0, "transitStartQubit", event))
                actions.append((event["t1_ns"], idx, 1, "arriveEndQubit", event))

            elif event_type == "sendCbit":
                if not event.get("bit"):
                    logger.warning("sendCbit event missing 'bit': %s", event)
                    continue
                actions.append((event["t0_ns"], idx, 0, "transitStartCbit", event))
                actions.append((event["t1_ns"], idx, 1, "arriveEndCbit", event))

            elif event_type == "entangle":
                duration = event.get("duration_ns", 0) or 0
                if duration > 0:
                    actions.append((max(0, t - duration), idx, 0, "gateStart", event))
                    actions.append((t, idx, 1, "gateEnd", event))
                actions.append((t, idx, 2, "entangleCommit", event))

            elif event_type == "measure":
                duration = event.get("duration_ns", 0) or 0
                if duration > 0:
                    actions.append((max(0, t - duration), idx, 0, "measureStart", event))
                    actions.append((t, idx, 1, "measureEnd", event))
                actions.append((t, idx, 2, "measureCommit", event))

            elif event_type == "graphMeasure":
                duration = event.get("duration_ns", 0) or 0
                if duration > 0:
                    actions.append((max(0, t - duration), idx, 0, "graphMeasureStart", event))
                    actions.append((t, idx, 1, "graphMeasureEnd", event))
                actions.append((t, idx, 2, "graphMeasureCommit", event))

            elif event_type == "removeQubit":
                if not event.get("bit"):
                    logger.warning("removeQubit event missing 'bit': %s", event)
                    continue
                actions.append((t, idx, 0, "removeQubit", event))

            elif event_type == "removeCbit":
                if not event.get("bit"):
                    logger.warning("removeCbit event missing 'bit': %s", event)
                    continue
                actions.append((t, idx, 0, "removeCbit", event))

        actions.sort()
        self._actions = actions

    @staticmethod
    def _counter_inc(counter: dict[str, int], key: str) -> None:
        counter[key] = counter.get(key, 0) + 1

    @staticmethod
    def _counter_dec(counter: dict[str, int], key: str) -> None:
        n = counter.get(key, 0)
        if n <= 1:
            counter.pop(key, None)
        else:
            counter[key] = n - 1

    def _apply_action(self, kind: str, event: dict[str, Any]) -> None:
        """Apply one atomic action to the live replay state.

        ``self._pos`` is the index of the action.  Only what can shrink is
        updated here; what accumulates is read from the records of
        ``_build_history()`` through the position.
        """
        if kind == "createQubit":
            label = event["label"]
            pos = self._pos
            if self._r_first.get(label, _NEVER) >= pos and self._m_first.get(label, _NEVER) >= pos:
                self._live_qubits[label] = None
        elif kind == "createCbit":
            label = event["label"]
            if self._rc_first.get(label, _NEVER) >= self._pos:
                self._live_cbits[label] = None
        elif kind == "transitStartQubit":
            self._counter_inc(self._win_inflight_qubits, event["bit"])
        elif kind == "arriveEndQubit":
            self._counter_dec(self._win_inflight_qubits, event["bit"])
        elif kind == "transitStartCbit":
            self._counter_inc(self._win_inflight_cbits, event["bit"])
        elif kind == "arriveEndCbit":
            self._counter_dec(self._win_inflight_cbits, event["bit"])
        elif kind == "gateStart":
            for label in event.get("bits", []):
                self._counter_inc(self._win_gate, label)
        elif kind == "gateEnd":
            for label in event.get("bits", []):
                self._counter_dec(self._win_gate, label)
        elif kind == "entangleCommit":
            labels = event.get("bits", [])
            for i in range(len(labels)):
                for j in range(i + 1, len(labels)):
                    refused = self._ent_graph_add_edge(labels[i], labels[j])
                    if refused is not None and self._notes is not None:
                        self._notes.append((self._pos, f"{refused}, the entanglement is not replayed"))
        elif kind == "measureStart":
            bit = event.get("bit")
            if bit:
                self._counter_inc(self._win_measuring, bit)
        elif kind == "measureEnd":
            bit = event.get("bit")
            if bit:
                self._counter_dec(self._win_measuring, bit)
        elif kind == "measureCommit":
            bit = event.get("bit")
            if bit:
                self._live_qubits.pop(bit, None)
            self._ent_graph_remove_vertex(bit)
        elif kind == "graphMeasureStart":
            bit = event.get("bit")
            if bit:
                self._counter_inc(self._win_graph_measuring, bit)
        elif kind == "graphMeasureEnd":
            bit = event.get("bit")
            if bit:
                self._counter_dec(self._win_graph_measuring, bit)
        elif kind == "graphMeasureCommit":
            target = event.get("bit")
            if target:
                self._live_qubits.pop(target, None)
            note = self._perform_graph_measurement(target, event.get("base", "Z"), event.get("supportNode"))
            if note is not None and self._notes is not None:
                self._notes.append((self._pos, note))
        elif kind == "removeQubit":
            bit = event["bit"]
            self._live_qubits.pop(bit, None)
            self._ent_graph_remove_vertex(bit)
        elif kind == "removeCbit":
            self._live_cbits.pop(event["bit"], None)

    def _replay(self, i: int, t_ns: int | None, stop: int | None = None) -> int:
        """Apply the actions from index *i* on, up to time *t_ns* or to index *stop*.

        @returns  The index of the first action not applied, which is also the new position.
        """
        actions = self._actions
        deltas = self._marker_deltas
        n = len(actions) if stop is None else stop
        while i < n and (t_ns is None or actions[i][0] <= t_ns):
            self._pos = i
            self._apply_action(actions[i][3], actions[i][4])
            if i in deltas:
                per_node = (self._measured_per_node, self._lost_per_node, self._present_per_node)
                for which, node, change in deltas[i]:
                    counts = per_node[which]
                    value = counts.get(node, 0) + change
                    if value:
                        counts[node] = value
                    else:
                        counts.pop(node, None)
            i += 1
        self._pos = i
        return i

    def _clear_replay_state(self) -> None:
        """Reset the live replay state to the pre-simulation (t < 0) state."""
        self._ent_version += 1
        self.ent_graph.clear()
        self._live_qubits.clear()
        self._live_cbits.clear()
        self._measured_per_node.clear()
        self._lost_per_node.clear()
        self._present_per_node.clear()
        self._win_inflight_qubits.clear()
        self._win_inflight_cbits.clear()
        self._win_gate.clear()
        self._win_measuring.clear()
        self._win_graph_measuring.clear()
        self._pos = 0

    def _capture_snapshot(self) -> _StateSnapshot:
        """Copy the live replay state into an immutable checkpoint."""
        return _StateSnapshot(
            ent_graph={k: frozenset(v) for k, v in self.ent_graph.items()},
            live_qubits=tuple(self._live_qubits),
            live_cbits=tuple(self._live_cbits),
            measured_per_node=dict(self._measured_per_node),
            lost_per_node=dict(self._lost_per_node),
            qubits_per_node=dict(self._present_per_node),
            inflight_qubits=dict(self._win_inflight_qubits),
            inflight_cbits=dict(self._win_inflight_cbits),
            gate_qubits=dict(self._win_gate),
            measuring_qubits=dict(self._win_measuring),
            graph_measuring_qubits=dict(self._win_graph_measuring),
        )

    def _restore_snapshot(self, snap: _StateSnapshot) -> None:
        """Replace the live replay state with fresh mutable copies of *snap*."""
        self._ent_version += 1
        self.ent_graph = defaultdict(set, {k: set(v) for k, v in snap.ent_graph.items()})
        self._live_qubits = dict.fromkeys(snap.live_qubits)
        self._live_cbits = dict.fromkeys(snap.live_cbits)
        self._measured_per_node = dict(snap.measured_per_node)
        self._lost_per_node = dict(snap.lost_per_node)
        self._present_per_node = dict(snap.qubits_per_node)
        self._win_inflight_qubits = dict(snap.inflight_qubits)
        self._win_inflight_cbits = dict(snap.inflight_cbits)
        self._win_gate = dict(snap.gate_qubits)
        self._win_measuring = dict(snap.measuring_qubits)
        self._win_graph_measuring = dict(snap.graph_measuring_qubits)

    def _build_checkpoints(self) -> None:
        """Replay the action stream once, storing sparse checkpoints.

        A checkpoint is stored after roughly every ``checkpoint_interval``
        applied actions, always on a boundary between distinct timestamps so
        that a restored checkpoint reflects every action at its time.  Each
        one holds the live state only, so the memory is O(actions / interval)
        times the size of the live state; traces shorter than the interval
        store none and replay from the empty state on demand.

        Called automatically at the end of ``load_events()``.  Leaves the
        live state cleared; ``snapshot_at()`` positions it on first use.
        @ingroup q2nsviz_engine
        """
        self._checkpoints.clear()
        self._checkpoint_times.clear()
        self._clear_replay_state()
        actions = self._actions
        n = len(actions)
        i = 0
        last_checkpoint = 0
        while i < n:
            t_block = actions[i][0]
            i = self._replay(i, t_block)
            if i - last_checkpoint >= self.checkpoint_interval and i < n:
                self._checkpoint_times.append(t_block)
                self._checkpoints.append((i, self._capture_snapshot()))
                last_checkpoint = i
        self._clear_replay_state()
        self._cursor = None

    # -- State reduction ----------------------------------------------------

    def _make_snapshot(
        self,
        t_ns: int,
        *,
        qubits: Mapping[str, Qubit],
        cbits: Mapping[str, ClassicalBit],
        measured_qubits: Set[str],
        removed_qubits: Set[str],
        discarded_qubits: Set[str],
        lost_qubits: Set[str],
        removed_cbits: Set[str],
        live_qubits: Iterable[str],
        live_cbits: Iterable[str],
        measured_per_node: Mapping[str, int],
        lost_per_node: Mapping[str, int],
        qubits_per_node: Mapping[str, int],
        inflight_qubits: Iterable[str],
        gate_qubits: Iterable[str],
        measuring_qubits: Iterable[str],
        graph_measuring_qubits: Iterable[str],
        inflight_cbits: Iterable[str],
    ) -> Snapshot:
        """Package the current replay state as an immutable ``Snapshot``.

        Both the incremental engine (``snapshot_at()``) and the from-scratch
        reference (``_snapshot_at_uncached()``) position the state
        independently and then delegate here.  Each caller computes what it
        tracks in its own way and passes it in: the incremental engine hands
        over its views of the history and the counts it maintains, the
        reference replay its plain containers and the same quantities derived
        by brute force.  Shared packaging therefore cannot mask a divergence
        between the two replay paths.  Empty adjacency entries are dropped
        from ``ent_graph`` and entangled components are keyed by their
        smallest member, so snapshots from the two paths compare equal
        whenever the underlying state matches.
        @ingroup q2nsviz_engine
        """
        groups = self.get_entangled_states()
        live = tuple(live_qubits)
        return Snapshot(
            t_ns=t_ns,
            nodes=self.nodes,
            channels=self.channels,
            qubits=qubits,
            cbits=cbits,
            ent_graph={q: frozenset(nbrs) for q, nbrs in self.ent_graph.items() if nbrs},
            entangled_states={min(members): tuple(sorted(members)) for members in groups.values()},
            measured_qubits=measured_qubits,
            removed_qubits=removed_qubits,
            discarded_qubits=discarded_qubits,
            lost_qubits=lost_qubits,
            live_qubit_labels=frozenset(live),
            inflight_qubits=frozenset(inflight_qubits),
            inflight_cbits=frozenset(inflight_cbits),
            gate_qubits=frozenset(gate_qubits),
            measuring_qubits=frozenset(measuring_qubits),
            graph_measuring_qubits=frozenset(graph_measuring_qubits),
            removed_cbits=removed_cbits,
            live_qubits=live,
            live_cbits=tuple(live_cbits),
            measured_per_node=dict(measured_per_node),
            lost_per_node=dict(lost_per_node),
            qubits_per_node=dict(qubits_per_node),
        )

    def seek(self, t_ns: int) -> None:
        """Position the replay state at *t_ns* without packaging a ``Snapshot``.

        A short step forward continues incrementally from the last queried
        position.  Any other move, backward or forward past a checkpoint,
        restores the nearest checkpoint at or before *t_ns* and replays the
        gap, which is about ``checkpoint_interval`` actions at most (a
        checkpoint is never taken between two actions at the same time).
        Valid for arbitrary timestamps, not only keyframes in ``time_array``.

        This is the positioning primitive shared by ``snapshot_at()``: its
        cost is the number of actions advanced, plus the size of the live
        state when a checkpoint is restored.  Use it directly for bulk
        timeline scans, then read the query helpers
        (``get_entangled_states()`` and friends) on the positioned state.

        @param t_ns  Simulation timestamp in nanoseconds.
        @ingroup q2nsviz_engine
        """
        self._ref = None
        pos = bisect.bisect_right(self._checkpoint_times, t_ns) - 1
        cursor = self._cursor
        if cursor is not None and t_ns >= cursor[0] and (pos < 0 or self._checkpoints[pos][0] <= cursor[1]):
            i = cursor[1]
        elif pos >= 0:
            i, snap = self._checkpoints[pos]
            self._restore_snapshot(snap)
        else:
            self._clear_replay_state()
            i = 0
        i = self._replay(i, t_ns)
        self._cursor = (t_ns, i)

    def snapshot_at(self, t_ns: int) -> Snapshot:
        """Advance or restore the replay state to *t_ns* and return a ``Snapshot``.

        Positions the state via ``seek()`` and packages it as an immutable
        ``Snapshot``.  This is the per-instant entry point used by the
        ``QuantumVisualizerWindow`` controller and by scripts.

        ``_snapshot_at_uncached()`` is retained as the from-scratch reference
        implementation and produces identical results for chronologically
        consistent traces.

        @param t_ns  Simulation timestamp in nanoseconds.
        @returns     ``Snapshot`` of the reconstructed state at *t_ns*.
        @ingroup q2nsviz_engine
        """
        self.seek(t_ns)
        return self._make_snapshot(
            t_ns,
            qubits=self.qubits,
            cbits=self.cbits,
            measured_qubits=self.measured_qubits,
            removed_qubits=self.removed_qubits,
            discarded_qubits=self.discarded_qubits,
            lost_qubits=self._lost_at(self._pos),
            removed_cbits=self.removed_cbits,
            live_qubits=self._live_qubits,
            live_cbits=self._live_cbits,
            measured_per_node=self._measured_per_node,
            lost_per_node=self._lost_per_node,
            qubits_per_node=self._present_per_node,
            inflight_qubits=self._win_inflight_qubits,
            gate_qubits=self._win_gate,
            measuring_qubits=self._win_measuring,
            graph_measuring_qubits=self._win_graph_measuring,
            inflight_cbits=self._win_inflight_cbits,
        )

    def _snapshot_at_uncached(self, t_ns: int) -> Snapshot:
        """Replay all events up to *t_ns* from scratch and return a ``Snapshot``.

        The from-scratch reference implementation used to verify the incremental
        replay engine; normal playback uses ``snapshot_at()``.  Durationed events
        (``entangle``, ``measure``, ``graphMeasure``) are stamped at operation
        completion: the state transition commits at ``t_ns``, with the operation
        ring shown during ``[t_ns - duration_ns, t_ns)``.  O(N) in the number of
        events.

        @param t_ns  Simulation timestamp in nanoseconds.
        @returns     ``Snapshot`` of the reconstructed state at *t_ns*.
        """
        # From-scratch replay leaves the incremental cursor stale; invalidate it
        # so a later snapshot_at() restores from a checkpoint instead.
        self._cursor = None
        self._ref = _ReferenceState()
        self._ent_version += 1
        self.ent_graph.clear()
        inflight_qubits: set[str] = set()
        inflight_cbits: set[str] = set()
        gate_qubits: set[str] = set()
        measuring_qubits: set[str] = set()
        graph_measuring_qubits: set[str] = set()

        for event in self.events:
            event_type = event.get("type")
            event_t = event.get("t_ns", 0)

            if event_type == "createQubit" and event_t <= t_ns:
                label = event.get("label")
                if not label:
                    logger.warning("createQubit event missing 'label': %s", event)
                    continue
                qubit = Qubit(label=label, node=event.get("node"))
                self.qubits[label] = qubit

            elif event_type == "sendQubit":
                qubit_label = event.get("bit")
                if not qubit_label:
                    logger.warning("sendQubit event missing 'bit': %s", event)
                    continue
                if event.get("t1_ns", 0) <= t_ns and qubit_label in self.qubits:
                    self.qubits[qubit_label].node = event.get("to")
                if event.get("t0_ns", 0) <= t_ns < event.get("t1_ns", float("inf")):
                    inflight_qubits.add(qubit_label)

            elif event_type == "createCbit" and event_t <= t_ns:
                label = event.get("label")
                if not label:
                    logger.warning("createCbit event missing 'label': %s", event)
                    continue
                cbit = ClassicalBit(label=label, node=event.get("node"))
                self.cbits[label] = cbit

            elif event_type == "sendCbit":
                cbit_label = event.get("bit")
                if not cbit_label:
                    logger.warning("sendCbit event missing 'bit': %s", event)
                    continue
                if event.get("t1_ns", 0) <= t_ns and cbit_label in self.cbits:
                    self.cbits[cbit_label].node = event.get("to")
                if event.get("t0_ns", 0) <= t_ns < event.get("t1_ns", float("inf")):
                    inflight_cbits.add(cbit_label)

            elif event_type == "entangle":
                duration_ns = event.get("duration_ns", 0) or 0
                t_start = max(0, event_t - duration_ns)
                # The duration window marks the gate's processing time (the halo);
                # the entanglement edges themselves commit at event_t below.
                if t_start <= t_ns < event_t:
                    for qubit_label in event.get("bits", []):
                        gate_qubits.add(qubit_label)
                if event_t <= t_ns:
                    qubit_labels = event.get("bits", [])
                    for i in range(len(qubit_labels)):
                        for j in range(i + 1, len(qubit_labels)):
                            self._ent_graph_add_edge(qubit_labels[i], qubit_labels[j])

            elif event_type == "measure":
                duration_ns = event.get("duration_ns", 0) or 0
                t_start = max(0, event_t - duration_ns)
                if t_start <= t_ns < event_t:
                    qubit_label = event.get("bit")
                    if qubit_label:
                        measuring_qubits.add(qubit_label)
                if event_t <= t_ns:
                    qubit_label = event.get("bit")
                    if qubit_label:
                        self.measured_qubits.add(qubit_label)
                    self._ent_graph_remove_vertex(qubit_label)

            elif event_type == "graphMeasure":
                duration_ns = event.get("duration_ns", 0) or 0
                t_start = max(0, event_t - duration_ns)
                if t_start <= t_ns < event_t:
                    target = event.get("bit")
                    if target:
                        graph_measuring_qubits.add(target)
                if event_t <= t_ns:
                    target = event.get("bit")
                    if target:
                        self.measured_qubits.add(target)
                    self._perform_graph_measurement(target, event.get("base", "Z"), event.get("supportNode"))

            elif event_type == "removeQubit" and event_t <= t_ns:
                qubit_label = event.get("bit")
                if not qubit_label:
                    logger.warning("removeQubit event missing 'bit': %s", event)
                    continue
                self.removed_qubits.add(qubit_label)
                if event.get("reason") == "discarded":
                    self.discarded_qubits.add(qubit_label)
                self._ent_graph_remove_vertex(qubit_label)

            elif event_type == "removeCbit" and event_t <= t_ns:
                cbit_label = event.get("bit")
                if not cbit_label:
                    logger.warning("removeCbit event missing 'bit': %s", event)
                    continue
                self.removed_cbits.add(cbit_label)

        ref = self._ref
        qubits = {k: Qubit(label=v.label, node=v.node) for k, v in ref.qubits.items()}
        cbits = {k: ClassicalBit(label=v.label, node=v.node) for k, v in ref.cbits.items()}
        measured = frozenset(ref.measured_qubits)
        removed = frozenset(ref.removed_qubits)
        discarded = frozenset(ref.discarded_qubits)
        removed_cbits = frozenset(ref.removed_cbits)
        lost = removed - measured - discarded

        def per_node(labels: Iterable[str]) -> dict[str, int]:
            counts: dict[str, int] = {}
            for label in labels:
                qubit = qubits.get(label)
                if qubit is not None and qubit.node:
                    counts[qubit.node] = counts.get(qubit.node, 0) + 1
            return counts

        return self._make_snapshot(
            t_ns,
            qubits=qubits,
            cbits=cbits,
            measured_qubits=measured,
            removed_qubits=removed,
            discarded_qubits=discarded,
            lost_qubits=lost,
            removed_cbits=removed_cbits,
            live_qubits=tuple(q for q in qubits if q not in removed and q not in measured),
            live_cbits=tuple(c for c in cbits if c not in removed_cbits),
            measured_per_node=per_node(measured),
            lost_per_node=per_node(lost),
            qubits_per_node=per_node(q for q in qubits if q not in removed),
            inflight_qubits=inflight_qubits,
            gate_qubits=gate_qubits,
            measuring_qubits=measuring_qubits,
            graph_measuring_qubits=graph_measuring_qubits,
            inflight_cbits=inflight_cbits,
        )

    # -- Entanglement graph helpers ------------------------------------------

    def _ent_graph_add_edge(self, qubit1: str, qubit2: str) -> str | None:
        """Toggle the entanglement edge between *qubit1* and *qubit2*.

        Models a generic entangling operation: applying it twice is the
        identity, so a second ``entangle`` event on the same pair
        dis-entangles them.

        @returns  ``None``, or why the edge is left unchanged: one of the
                  qubits is already measured or removed.
        """
        if self._is_measured(qubit1) or self._is_measured(qubit2):
            return f"'{qubit1 if self._is_measured(qubit1) else qubit2}' is already measured"
        if self._is_removed(qubit1) or self._is_removed(qubit2):
            return f"'{qubit1 if self._is_removed(qubit1) else qubit2}' is already removed"
        self._ent_version += 1
        if qubit2 in self.ent_graph.get(qubit1, set()):
            self.ent_graph[qubit1].discard(qubit2)
            self.ent_graph[qubit2].discard(qubit1)
        else:
            self.ent_graph[qubit1].add(qubit2)
            self.ent_graph[qubit2].add(qubit1)
        return None

    def _ent_graph_remove_vertex(self, qubit: str):
        """Remove *qubit* from the entanglement graph and clean up its edges."""
        if qubit in self.ent_graph:
            self._ent_version += 1
            for connected in self.ent_graph[qubit]:
                if connected in self.ent_graph:
                    self.ent_graph[connected].discard(qubit)
            del self.ent_graph[qubit]

    def _ent_graph_local_complement(self, target: str):
        """Toggle all edges between neighbors of *target* (graph-state LC op)."""
        if target not in self.ent_graph:
            logger.debug("Qubit %s not found in entanglement graph", target)
            return

        self._ent_version += 1
        neighbors = list(self.ent_graph[target])
        logger.debug("Local complementation on %s, neighbors: %s", target, neighbors)

        for i in range(len(neighbors)):
            for j in range(i + 1, len(neighbors)):
                n1, n2 = neighbors[i], neighbors[j]
                if n2 in self.ent_graph.get(n1, set()):
                    self.ent_graph[n1].discard(n2)
                    self.ent_graph[n2].discard(n1)
                    logger.debug("  Removed edge: [%s, %s]", n1, n2)
                else:
                    self.ent_graph[n1].add(n2)
                    self.ent_graph[n2].add(n1)
                    logger.debug("  Added edge: [%s, %s]", n1, n2)

    def _perform_graph_measurement(self, target: str, basis: str, support_node: str | None = None) -> str | None:
        """Execute a graph-state measurement in the given Pauli basis.

        @returns  ``None``, or a note when the graph may be drawn differently from
                  the simulator's: an X measurement without a valid ``supportNode``.
        """
        basis = basis.upper()
        note = None

        if basis == "Z":
            logger.info("Graph-state Z measurement on %s", target)
            self._ent_graph_remove_vertex(target)

        elif basis == "Y":
            logger.info("Graph-state Y measurement on %s", target)
            self._ent_graph_local_complement(target)
            self._ent_graph_remove_vertex(target)

        elif basis == "X":
            logger.info("Graph-state X measurement on %s", target)
            if target not in self.ent_graph:
                logger.debug("Qubit %s not found in entanglement graph", target)
                return None
            neighbors = sorted(self.ent_graph[target])
            if neighbors:
                if support_node is None or support_node not in neighbors:
                    given = f"supportNode '{support_node}' is not a neighbor" if support_node else "no supportNode"
                    note = (
                        f"{given}, '{neighbors[0]}' used instead (first neighbor in alphabetical order): "
                        "the replayed graph is equivalent to the simulator's up to local operations, "
                        "but may be drawn differently"
                    )
                    support_node = neighbors[0]
                logger.debug("Adjacent: %s, support node: %s", neighbors, support_node)
                self._ent_graph_local_complement(support_node)
                self._ent_graph_local_complement(target)
                self._ent_graph_remove_vertex(target)
                self._ent_graph_local_complement(support_node)
            else:
                self._ent_graph_remove_vertex(target)
                logger.debug("Qubit %s had no neighbors; removed", target)

        else:
            logger.debug("Unknown basis '%s', defaulting to Z measurement", basis)
            self._ent_graph_remove_vertex(target)
        return note

    # -- Query helpers -------------------------------------------------------

    def get_entanglement_groups(self) -> dict[str, list[str]]:
        """Return all entanglement components as ``{root: [members]}``.

        Must be called *after* ``snapshot_at(t_ns)`` so that ``ent_graph``
        and ``qubits`` reflect the desired simulation time.

        Computes connected components of ``ent_graph`` via
        ``UnionFind``, excluding measured and removed qubits.  The result
        therefore correctly reflects graph-state measurements (X/Y/Z) and
        any bridge qubits whose removal splits the graph.

        @returns  Dictionary mapping each component root label to the
                  sorted list of qubit labels in that component.
        """
        gone = self.removed_qubits | self.measured_qubits
        uf = UnionFind()
        for q in self.qubits:
            if q not in gone:
                uf.find(q)
        for q, neighbors in self.ent_graph.items():
            if q in gone:
                continue
            for nbr in neighbors:
                if nbr not in gone:
                    uf.union(q, nbr)
        return dict(uf.groups())

    def get_entangled_states(self) -> dict[str, list[str]]:
        """Return entanglement components with two or more qubits.

        Traverses only the entanglement graph, so the cost scales with the
        number of live entanglement edges rather than with every qubit
        created so far (``get_entanglement_groups()`` also enrolls singleton
        components and therefore scans the full qubit registry).

        @returns  ``{root: members}`` for every component with two or more
                  qubits; equal, as member sets, to filtering
                  ``get_entanglement_groups()`` by ``len(members) >= 2``.
        """
        # Excluding "measured or lost" qubits reduces to "measured or removed";
        # plain membership tests avoid an O(all qubits) set subtraction per call.
        uf = UnionFind()
        measured, removed = self._is_measured, self._is_removed
        for q, neighbors in self.ent_graph.items():
            if measured(q) or removed(q):
                continue
            for nbr in neighbors:
                if not measured(nbr) and not removed(nbr):
                    uf.union(q, nbr)
        return {root: members for root, members in uf.groups().items() if len(members) > 1}

    def entangled_state_counts(self, times: Iterable[int]) -> list[int]:
        """Return the number of entangled states at each of *times*.

        One pass along the trace: the state is positioned at each time in
        turn, and the components are counted again only when the
        entanglement graph has changed since the previous time.  Equal to
        ``len(snapshot_at(t).entangled_states)`` for every *t*, without
        packaging a ``Snapshot`` per time; meant for series over the whole
        timeline, with *times* in increasing order.  Leaves the manager
        positioned at the last time.

        @param times  Simulation timestamps in nanoseconds.
        @returns      One count per timestamp.
        """
        counts: list[int] = []
        version = None
        count = 0
        for t in times:
            self.seek(t)
            if self._ent_version != version:
                count = len(self.get_entangled_states())
                version = self._ent_version
            counts.append(count)
        return counts

    def log_count_at(self, t_ns: int) -> int:
        """Return how many ``traceText`` events have a timestamp <= *t_ns*.

        The log grows monotonically with time, so the GUI uses this count to
        append only the new lines instead of rebuilding the whole log view.

        @param t_ns  Cut-off time in nanoseconds.
        @returns     Index into ``log_events`` one past the last visible entry.
        """
        return bisect.bisect_right(self._log_times, t_ns)

    def get_log_events(self, t_ns: int) -> list[dict[str, Any]]:
        """Return all ``traceText`` events with timestamp <= *t_ns*, in time order.

        @param t_ns  Cut-off time in nanoseconds.
        @returns     List of event dicts with ``type == "traceText"``.
        """
        return self.log_events[: self.log_count_at(t_ns)]


# ---------------------------------------------------------------------------
# Event file parser
# ---------------------------------------------------------------------------


class EventFileParser:
    """Reads Q2NS simulation trace files in NDJSON or JSON-array format.

    Both formats are auto-detected by inspecting the first non-whitespace
    character of the content string:

    - JSON array: content begins with ``[``; the entire file is parsed as
      a single ``json.loads`` call.
    - NDJSON: each non-empty line is an independent JSON object.
    @ingroup q2nsviz_engine
    """

    @staticmethod
    def parse(content: str) -> tuple[list[dict[str, Any]], list[str]]:
        """Parse a string containing a Q2NS trace in NDJSON or JSON-array format.

        @param content  Raw file content as a Unicode string.
        @returns        ``(events, errors)`` where *events* is the list of
                        successfully parsed event dicts and *errors* lists any
                        human-readable parse failures (empty on success).
        """
        content = content.strip()
        if not content:
            return [], []

        if content.startswith("["):
            try:
                data = json.loads(content)
                if isinstance(data, list):
                    return data, []
            except json.JSONDecodeError as exc:
                logger.error("Failed to parse JSON array: %s", exc)
                return [], [f"JSON array parse error: {exc}"]

        events: list[dict[str, Any]] = []
        errors: list[str] = []
        for line_no, raw_line in enumerate(content.split("\n"), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                msg = f"Line {line_no}: {exc}"
                logger.error("NDJSON parse error: %s", msg)
                errors.append(msg)
        return events, errors

    @staticmethod
    def load_from_file(filepath: str) -> tuple[list[dict[str, Any]], list[str]]:
        """Read a simulation trace file from disk and delegate to ``parse()``.

        @param filepath  Absolute or relative path to the trace file.
                         Must be UTF-8 encoded.
        @returns         Same ``(events, errors)`` tuple as ``parse()``.
        @warning         Raises ``OSError`` if the file cannot be opened.
        """
        with open(filepath, encoding="utf-8") as fh:
            return EventFileParser.parse(fh.read())
