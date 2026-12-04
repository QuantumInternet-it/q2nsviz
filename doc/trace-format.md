# Q2NSViz trace format

Version 2

This document specifies the trace format read by Q2NSViz. A trace records the events of a quantum-network simulation, from which Q2NSViz reconstructs the network state at any simulated time. The format is plain JSON and does not depend on the simulator that writes it. The JSON Schema [`trace-format.schema.json`](trace-format.schema.json) describes the same events in machine-readable form.

The key words MUST, SHOULD and MAY are to be interpreted as described in [RFC 2119](https://www.rfc-editor.org/rfc/rfc2119).

## 1. Encoding

A trace is a UTF-8 text file holding a sequence of events, each a JSON object, in one of two forms:

- NDJSON: one event per line, blank lines ignored;
- JSON array: a single array of events.

A file whose first non-blank character is `[` is read as a JSON array, any other file as NDJSON. A line of an NDJSON trace that is not valid JSON is reported and ignored.

```json
{"type": "createNode", "t_ns": 0, "label": "Alice", "x": 25, "y": 50}
{"type": "createNode", "t_ns": 0, "label": "Bob", "x": 75, "y": 50}
{"type": "createChannel", "t_ns": 0, "from": "Alice", "to": "Bob", "kind": "quantum"}
{"type": "createQubit", "t_ns": 1000, "label": "q0", "node": "Alice"}
{"type": "createQubit", "t_ns": 1000, "label": "q1", "node": "Alice"}
{"type": "entangle", "t_ns": 1300, "duration_ns": 300, "bits": ["q0", "q1"]}
{"type": "sendQubit", "t0_ns": 1400, "t1_ns": 1500, "bit": "q1", "from": "Alice", "to": "Bob"}
{"type": "traceText", "t_ns": 1500, "node": "Bob", "text": "q1 arrived, Bell pair shared"}
{"type": "measure", "t_ns": 2100, "duration_ns": 100, "bit": "q0", "base": "Z"}
{"type": "removeQubit", "t_ns": 2100, "bit": "q0", "reason": "discarded"}
```

Complete traces of five protocols are distributed in `q2nsviz/example_traces/`.

## 2. Fields

| Field | Type | Constraint |
|---|---|---|
| `type` | string | An event type of Section 3 |
| `t_ns`, `t0_ns`, `t1_ns`, `duration_ns` | integer | Non-negative, in nanoseconds |
| `label`, `node`, `from`, `to`, `bit`, `supportNode` | string | A label: non-empty |
| `bits` | array of strings | At least two labels |
| `x`, `y` | number | From 0 to 100, in percent of the canvas |
| `kind`, `base`, `reason`, `protocol`, `text` | string | As described in Section 3 |

Labels identify nodes, qubits and classical bits. A node label MUST be unique among the nodes, and a qubit or classical-bit label MUST be unique among the qubits and classical bits.

## 3. Events

Every event MUST carry a `type`.

| Event | Required fields | Optional fields | Semantics |
|---|---|---|---|
| `createNode` | `t_ns`, `label` | `x`, `y` | Declares a node. Given together, `x` and `y` set its position; otherwise the node is placed automatically. |
| `createChannel` | `t_ns`, `from`, `to`, `kind` | | Declares a channel between two nodes, of kind `quantum` or `classical`. A channel declared in both directions is drawn once; channels of other kinds are kept but not drawn. |
| `createQubit` | `t_ns`, `label`, `node` | | Creates a qubit at a node. |
| `createCbit` | `t_ns`, `label`, `node` | | Creates a classical bit at a node. |
| `entangle` | `t_ns`, `bits` | `duration_ns` | Toggles the entanglement edge of every pair of the listed qubits, like a CZ gate: applied twice to the same pair, it removes the edge. Pairs that include a measured or removed qubit are left unchanged. |
| `measure` | `t_ns`, `bit`, `base` | `duration_ns` | Measures a qubit, which loses its entanglement edges. `base` is displayed and does not affect the replay. |
| `graphMeasure` | `t_ns`, `bit`, `base` | `supportNode`, `duration_ns` | Measures a qubit of a graph state in the Pauli basis `base`, one of `X`, `Y` and `Z` in either case, and updates the entanglement graph as specified in Section 4. |
| `sendQubit` | `t0_ns`, `t1_ns`, `bit`, `from`, `to` | | Transfers a qubit, which is in flight during `[t0_ns, t1_ns)` and at `to` from `t1_ns`. |
| `sendCbit` | `t0_ns`, `t1_ns`, `bit`, `from`, `to` | | Transfers a classical bit in the same way. |
| `sendPacket` | `t0_ns`, `t1_ns`, `from`, `to`, `label` | `protocol` | Draws a classical packet in flight during `[t0_ns, t1_ns)`; `tcp` and `udp` select its color. |
| `removeQubit` | `t_ns`, `bit` | `reason` | Removes a qubit. A qubit removed with `reason` equal to `discarded` is counted as discarded; any other qubit not measured before is counted as lost. |
| `removeCbit` | `t_ns`, `bit` | | Removes a classical bit. |
| `traceText` | `t_ns`, `text` | `node` | Adds a line to the event log, also shown on the canvas at its time. |
| `traceFormat` | `version` | | Declares the version of the format, as described in Section 7. |

Nodes and channels exist for the whole replay, whatever their `t_ns`.

## 4. Graph-state measurements

A `graphMeasure` of qubit *a* updates the entanglement graph according to the rules of Hein, Eisert and Briegel (Phys. Rev. A 69, 062311, 2004), where τ<sub>v</sub> denotes the local complementation at vertex *v*:

| Basis | Update of the entanglement graph |
|---|---|
| `Z` | Removal of *a* |
| `Y` | τ<sub>a</sub>, then removal of *a* |
| `X` | τ<sub>b</sub>, τ<sub>a</sub>, removal of *a*, τ<sub>b</sub>, where *b* is the `supportNode`, a neighbor of *a* |

If `supportNode` is missing or is not a neighbor of *a*, the first neighbor in alphabetical order is used instead, and the event is reported when the trace is loaded (Section 8): the resulting graph is equivalent to that of the simulator up to local operations, but may be drawn differently. A qubit without neighbors is removed in every basis.

## 5. Time

- `t_ns` is the instant at which an event takes effect.
- An operation with a `duration_ns` is written at its completion. It is in progress during `[t_ns - duration_ns, t_ns)`, drawn as a ring around its qubits, and takes effect at `t_ns`. Without `duration_ns`, the operation is instantaneous.
- A transfer is written at its departure, `t0_ns`, and completes at its arrival, `t1_ns`.
- An event without the time that places it on the timeline, `t_ns` or, for a transfer, `t0_ns` and `t1_ns`, is reported and skipped, rather than placed at an arbitrary time. Nodes and channels do not depend on time.

## 6. Order

Events SHOULD appear in non-decreasing order of time, the time of a transfer being its `t0_ns`. Events with the same time take effect in the order of the file. A trace out of order is replayed in order of time, and every deviation is reported.

## 7. Versioning

This document defines version 2 of the format. A trace MAY declare its version with a header record placed before its events:

```json
{"type": "traceFormat", "version": 2}
```

A trace without the header is read as version 2. Compatible extensions, such as new optional fields or new event types, keep version 2. An incompatible change, such as a new meaning of an existing field, defines version 3, whose traces MUST carry the header. Q2NSViz reports a version it does not support rather than misreading the trace.

## 8. Validation

When a trace is loaded, Q2NSViz reports, with the index of the event:

1. negative times, and times lower than that of a previous event;
2. transfers whose departure follows their arrival;
3. nodes, qubits and classical bits created without a label or with a label already in use;
4. references to undeclared nodes, references to qubits or classical bits not yet created, missing `bit` fields, `entangle` events with fewer than two qubits, and events without a `type`;
5. operations whose window starts before time zero or before the creation of one of their qubits;
6. unsupported format versions;
7. graph measurements in a basis other than `X`, `Y` and `Z`, replayed as `Z`, whose graph may then differ from that of the simulator;
8. event types not defined in Section 3, once per type, with the number of its events, which are not replayed.

Loading a trace also replays it once, and reports what the replay cannot honor: the pairs of an `entangle` event that include a qubit already measured or removed, left unchanged, and the `graphMeasure` events in the `X` basis without a valid `supportNode` (Section 4).

The trace is replayed in every case. Events that cannot be replayed at all are reported and skipped: records that are not JSON objects, times that are not numbers, events without their time (Section 5), and fields of a type that could not be drawn, such as a label that is not a string or a coordinate that is not a number. Types and required fields can be checked beforehand against the JSON Schema.

The desktop application counts the issues in its status bar, and lists them on a click, until the next trace is loaded. A script reads them from `SimulationStateManager.validation_issues`.

## 9. Extension

A producer MAY add fields to any event and MAY write event types not defined here. Unknown fields do not affect the replay. Events of unknown type are not replayed, and are reported once per type when the trace is loaded (Section 8), while the rest of the trace is replayed. A producer can thus record, for instance, fidelities or protocol-specific events, and annotate the steps of its protocol through `traceText`, while remaining compatible with Q2NSViz.

Giving a new event type an effect in Q2NSViz requires changes in three places:

1. `SimulationStateManager._build_actions()`, in `q2nsviz/logic.py`, which compiles each event into timed actions;
2. `SimulationStateManager._apply_action()`, which applies an action to the live state, together with `_build_history()` for the state that only accumulates along the trace;
3. `NetworkCanvas`, in `q2nsviz/ui/canvas.py`, which draws the state.

An event with a visual effect only, such as `sendPacket`, requires changes to the canvas alone. The reference replay, `_snapshot_at_uncached()`, MUST implement the same semantics, since the test suite compares it with the incremental replay at every keyframe.
