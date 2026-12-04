<p align="center">
  <a href="https://qnattynet.quantuminternet.it/"><img src="https://raw.githubusercontent.com/QuantumInternet-it/q2nsviz/main/.doxygen/assets/logo-qnattynet.png" height="120px" alt="QNattyNet"></a>
</p>

<p align="center">
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square"></a>
  <a href="https://github.com/QuantumInternet-it/q2nsviz/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/QuantumInternet-it/q2nsviz/tests.yml?branch=main&label=tests&style=flat-square"></a>
  <a href="https://quantuminternet-it.github.io/q2nsviz/"><img src="https://img.shields.io/badge/documentation-blue?style=flat-square&logo=read%20the%20docs"></a>
  <a href="https://doi.org/10.5281/zenodo.21216676"><img src="https://img.shields.io/badge/DOI-10.5281%2Fzenodo.21216676-1682D4?style=flat-square"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-brightgreen?style=flat-square">
  <img src="https://img.shields.io/badge/PyQt-6.6+-brightgreen?style=flat-square">
</p>

# Q2NSViz: Quantum Network Trace Visualizer

**Q2NSViz** is a desktop companion for [Q2NS](https://github.com/QuantumInternet-it/q2ns) that replays JSON trace files into an interactive, time-stepped view of quantum network protocols: physical and entanglement-connectivity graphs rendered jointly, with support for entangled-state manipulations. More details can be found in our documentation and related works!

**Q2NS** and its companion tool **Q2NSViz** are developed within the [ERC-CoG QNattyNet](https://qnattynet.quantuminternet.it/) project (grant n. 101169850) at the [University of Naples Federico II](https://www.unina.it/), funded by the European Research Council.

## Key Features

- **Time-step replay**: scrub forward and backward through the simulation timeline with transport controls
- **Network canvas**: QPainter-rendered topology showing nodes, qubits (color-coded), in-flight transfers, and channel kinds; the view is fitted so that node cards never overlap, can be zoomed and moved with the mouse, and the nodes can be re-arranged automatically from their links when the positions given by the trace are hard to read
- **Entanglement graph**: live view of the entanglement graph including graph-state measurements and local complementations
- **Charts panel**: time-series plots of live qubits, entangled states, and cumulative measurements, plus a per-node qubit distribution, updated along the timeline; long series are summarized by a band (lowest to highest) and a mean line
- **Event log**: list of `traceText` protocol messages emitted by the simulation
- **Trace checks**: what a trace holds but the replay cannot show as written (inconsistencies, events skipped, unsupported event types) is reported once, when the trace is loaded, and counted in the status bar, which lists it on a click

## Installation

The viewer is built with **PyQt6** for the GUI and **Matplotlib** for the charts. Clone the repository and install with pip:

```bash
git clone https://github.com/QuantumInternet-it/q2nsviz.git
cd q2nsviz
pip install .
```

This pulls in the dependencies and installs a `q2nsviz` launcher command. For development, use an editable install with the test extras instead:

```bash
pip install -e ".[test]"
```

> [!NOTE]
> Q2NSViz is tested with **Python 3.12 to 3.14**. Use an isolated environment (`venv` or `conda`) to avoid dependency conflicts. To use an older PyQt6, pin its Qt runtime to the same version, e.g. `pip install PyQt6==6.6.0 PyQt6-Qt6==6.6.0`: PyQt6 does not pin it, and mismatched versions fail at import.

## Getting Started

Once installed, launch the viewer with the `q2nsviz` command:

```bash
# Open the viewer (no trace loaded)
q2nsviz

# Load a trace file on startup
q2nsviz q2nsviz/example_traces/q2nsviz-teleportation-example.json

# Set log verbosity (DEBUG, INFO, WARNING, ERROR, CRITICAL; default: WARNING)
q2nsviz --log-level DEBUG

# Print the version
q2nsviz --version
```

> [!TIP]
> Running from a clone without installing? Use `python -m q2nsviz` in place of `q2nsviz` with the same arguments.

Use the **Load Simulation** button in the top bar to open a trace at any time. The file dialog opens in the bundled example traces by default. They ship as package data, so the same folder is found whether you run from a clone, an editable install, or a wheel.

## Example Traces

The `q2nsviz/example_traces/` directory contains ready-to-load traces:

| File | Protocol | State at the end |
|------|----------|------------------|
| `q2nsviz-teleportation-example.json` | Quantum teleportation | All three qubits measured, no entanglement left |
| `q2nsviz-graphstate-gen-example.json` | Graph-state generation and measurement | `q0`, `q2`, `q4` at the three clients share a graph state; `q1`, `q3` measured in X |
| `q2nsviz-entanglement-distribution-example.json` | Entanglement distribution | Three Bell pairs, one for each pair of nodes |
| `q2nsviz-repeater-swap-example.json` | Entanglement swapping (1 repeater) | `q_a` at Alice and `q_b` at Bob entangled; repeater qubits measured |
| `q2nsviz-channel-loss-example.json` | Lossy quantum channel | Three photons lost and their memories discarded; the fourth pair shared |

The repeater-swap example replayed in the viewer, with the network canvas and the event log:

<p align="center">
  <img src="https://raw.githubusercontent.com/QuantumInternet-it/q2nsviz/main/doc/assets/q2nsviz-canvas.gif" alt="Network canvas replaying the bundled repeater-swap example" width="62%">
  <img src="https://raw.githubusercontent.com/QuantumInternet-it/q2nsviz/main/doc/assets/q2nsviz-eventlog.gif" alt="Event log during the same replay" width="31%">
</p>

## Trace Format

Q2NSViz replays traces in a simple JSON format, written by Q2NS or by any other simulator or script: one event object per line (NDJSON, as in the bundled examples) or a single JSON array. A minimal trace:

```json
{"type": "createNode", "t_ns": 0, "label": "Alice", "x": 25, "y": 50}
{"type": "createNode", "t_ns": 0, "label": "Bob", "x": 75, "y": 50}
{"type": "createChannel", "t_ns": 0, "from": "Alice", "to": "Bob", "kind": "quantum"}
{"type": "createQubit", "t_ns": 1000, "label": "q0", "node": "Alice"}
{"type": "createQubit", "t_ns": 1000, "label": "q1", "node": "Alice"}
{"type": "entangle", "t_ns": 1300, "duration_ns": 300, "bits": ["q0", "q1"]}
{"type": "sendQubit", "t0_ns": 1400, "t1_ns": 1500, "bit": "q1", "from": "Alice", "to": "Bob"}
{"type": "traceText", "t_ns": 1500, "node": "Bob", "text": "q1 arrived - Bell pair shared"}
{"type": "measure", "t_ns": 2100, "duration_ns": 100, "bit": "q0", "base": "Z"}
{"type": "removeQubit", "t_ns": 2100, "bit": "q0", "reason": "discarded"}
```

The format is specified in [`doc/trace-format.md`](doc/trace-format.md): event types and fields, timing, ordering, validation, versioning and extension. Traces can be checked against the JSON Schema in [`doc/trace-format.schema.json`](doc/trace-format.schema.json) with standard tools.

> [!NOTE]
> A measurement removes the entanglement edges of the measured qubit and never infers new ones. After an entanglement swap, the producer writes an explicit `entangle` event for the swapped pair, as Q2NS does when the Bell-state measurement completes.

## Programmatic API

The replay engine (`q2nsviz/logic.py`) is Qt-free and can be used directly from Python scripts, independently of the GUI: importing `q2nsviz` never loads Qt. `load_events()` accepts a trace-file path (or a pre-parsed event list), and `snapshot_at(t_ns)` reconstructs the network state at any simulation time as an immutable `Snapshot`:

```python
from q2nsviz import SimulationStateManager

sm = SimulationStateManager()
sm.load_events("q2nsviz/example_traces/q2nsviz-repeater-swap-example.json")

snap = sm.snapshot_at(4000)            # state at t = 4 µs, mid-BSM
print(sorted(snap.live_qubit_labels))  # ['q_a', 'q_b', 'rep_a', 'rep_b']
print(snap.entangled_states)           # {'q_a': ('q_a', 'rep_a'), 'q_b': ('q_b', 'rep_b')}
print(sorted(snap.measuring_qubits))   # ['rep_a', 'rep_b']
```

> [!TIP]
> A `Snapshot` carries the node/channel topology, the qubit and classical-bit registries, the entanglement graph and its connected components, the measured/removed/lost sets, and the in-flight and operation-window sets; see the `Snapshot` docstring for the full field list.

## Development

### Install dev tools

Pre-commit runs **ruff** for linting, import sorting, and formatting on every commit.

```bash
pip install ruff pre-commit
pre-commit install
```

Run the hooks manually with `pre-commit run --all-files`, or invoke ruff directly with `ruff check --fix .` and `ruff format .`.

### Run the tests

The test suite covers the trace parser, the replay engine, the interface, and the bundled example traces, including their conformance to the JSON Schema of the format.

```bash
pip install -e ".[test]"
pytest
```

### Build the documentation

The API reference is generated with [Doxygen](https://www.doxygen.nl/) (with [Graphviz](https://graphviz.org/) for the class and call diagrams), e.g. `brew install doxygen graphviz` on macOS or the `doxygen` and `graphviz` packages of a Linux distribution. Then run:

```bash
doxygen .doxygen/Doxyfile
```

The HTML site is written to `.doxygen-build/html/`; open `.doxygen-build/html/index.html` in a browser. Generated output is not committed to the repository.

The same build is published to GitHub Pages by [`.github/workflows/docs.yml`](.github/workflows/docs.yml) on every published release (with Pages set to build from GitHub Actions).

## Repository Layout

```
q2nsviz/
  __init__.py             # Public API: the Qt-free replay engine
  __main__.py             # `python -m q2nsviz` entry point
  cli.py                  # Argument parsing; backs the `q2nsviz` console script
  logic.py                # Trace parser and quantum state replay engine
  example_traces/         # Sample JSON traces, shipped as package data
  ui/
    window.py             # QMainWindow, playback controller, and main() launcher
    canvas.py             # Network topology renderer (QPainter)
    charts.py             # Matplotlib time-series charts
    panels.py             # Control panel and info tabs
    layout.py             # Fitted view and automatic node arrangement
    theme.py              # Shared colors and fonts
test/                     # Pytest suite: parser and replay engine, interface, examples
doc/                      # Trace-format specification and JSON Schema, Doxygen mainpage, README assets
pyproject.toml            # Project metadata, ruff and pytest configuration
MANIFEST.in               # Source-distribution packaging rules
CITATION.cff              # Citation metadata
LICENSE                   # MIT license
.pre-commit-config.yaml   # Pre-commit hook definitions
.doxygen/                 # Doxyfile, HTML theme, and documentation assets
.github/workflows/        # CI: builds and publishes docs to GitHub Pages
```

## Contributors & Supporters

Q2NSViz, like Q2NS, is developed by our [Quantum Internet Research Group](https://qnattynet.quantuminternet.it/) team, under the [ERC-CoG QNattyNet](https://www.quantuminternet.it/qnattynet/) project.

Thank you to all the researchers who have helped develop Q2NS and Q2NSViz!

<!-- Add new contributors below following the same pattern -->
<table align="center" border="0" cellspacing="12" cellpadding="0"><tr>
  <td align="center" style="border:none;">
    <a href="https://github.com/pearsona">
      <img src="https://wsrv.nl/?url=github.com/pearsona.png&w=60&h=60&mask=circle" width="60" height="60" alt="Adam Pearson" title="Adam Pearson" />
    </a>
  </td>
  <td align="center" style="border:none;">
    <a href="https://github.com/framazzaa">
      <img src="https://wsrv.nl/?url=github.com/framazzaa.png&w=60&h=60&mask=circle" width="60" height="60" alt="Francesco Mazza" title="Francesco Mazza" />
    </a>
  </td>
  <td align="center" style="border:none;">
    <a href="https://github.com/AngelaSara">
      <img src="https://wsrv.nl/?url=github.com/AngelaSara.png&w=60&h=60&mask=circle" width="60" height="60" alt="Angela Sara Cacciapuoti" title="Angela Sara Cacciapuoti" />
    </a>
  </td>
</tr></table>

Q2NSViz is and will remain free, open-source software.
We are committed to keeping it open and actively maintained for the quantum networking research community.

To support this endeavor, please consider:

- Starring and sharing the repository: https://github.com/QuantumInternet-it/q2nsviz
- Contributing code, documentation, tests, or examples via issues and pull requests
- Citing Q2NS and Q2NSViz in your publications (see [Cite This](#cite-this))
- Sharing feedback and use cases with the team

## Cite This

If you use Q2NSViz in your research, please cite our reference paper:
_Q2NSViz: An Open-source Standalone Visualizer for Quantum Network Simulations_ ([arXiv:2607.12444](https://doi.org/10.48550/arXiv.2607.12444), submitted)

You can use the GitHub **"Cite this repository"** button (top-right of this page) for a ready-to-use citation in multiple formats, or use the BibTeX entry below:

```bibtex
@article{q2nsviz-2026,
  title   = {{Q2NSViz: An Open-source Standalone Visualizer for Quantum Network Simulations}},
  author  = {Mazza, Francesco and Caleffi, Marcello and Cacciapuoti, Angela Sara},
  journal = {arXiv preprint arXiv:2607.12444},
  year    = {2026},
  doi     = {10.48550/arXiv.2607.12444},
  note    = {Submitted for publication}
}
```

You may additionally cite the software itself. It is archived on Zenodo under a DOI that always resolves to the latest release ([10.5281/zenodo.21216676](https://doi.org/10.5281/zenodo.21216676)):

```bibtex
@software{q2nsviz-software,
  title     = {{Q2NSViz: Quantum Network Trace Visualizer}},
  author    = {Mazza, Francesco and Caleffi, Marcello and Cacciapuoti, Angela Sara},
  year      = {2026},
  version   = {0.2.1},
  doi       = {10.5281/zenodo.21216676},
  publisher = {Zenodo},
  url       = {https://doi.org/10.5281/zenodo.21216676}
}
```

## License

Q2NSViz is released under the [MIT License](LICENSE).

## Related Publications

The following papers present the Q2NS and Q2NSViz tools, or motivate the research behind them. If your work belongs here, please open an issue or pull request.

[[1]](https://ieeexplore.ieee.org/document/11322738) _Quantum Internet Architecture: Unlocking Quantum-Native Routing via Quantum Addressing (invited paper)_. Marcello Caleffi and Angela Sara Cacciapuoti. IEEE Transactions on Communications, vol. 74, pp. 3577–3599, 2026.

[[2]](https://doi.org/10.1016/j.comnet.2026.112292) _An Extensible Quantum Network Simulator Built on ns-3: Q2NS Design and Evaluation_. Adam Pearson, Francesco Mazza, Marcello Caleffi, Angela Sara Cacciapuoti. Computer Networks (Elsevier), 2026.

[[3]](https://ieeexplore.ieee.org/document/11500383) _Q2NS: A Modular Framework for Quantum Network Simulation in ns-3 (invited paper)_. Adam Pearson, Francesco Mazza, Marcello Caleffi, Angela Sara Cacciapuoti. Proc. of QCNC 2026, pp. 465–470.

[[4]](https://ieeexplore.ieee.org/document/11627587) _Q2NS Demo: A Quantum Network Simulator Based on ns-3_. Francesco Mazza, Adam Pearson, Marcello Caleffi, Angela Sara Cacciapuoti. Proc. of IEEE SMARTCOMP Companion 2026, pp. 138–140.

[[5]](https://doi.org/10.48550/arXiv.2607.12444) _Q2NSViz: An Open-source Standalone Visualizer for Quantum Network Simulations_. Francesco Mazza, Marcello Caleffi, Angela Sara Cacciapuoti. 2026 (submitted).

## Acknowledgements

This work has been funded by the **European Union** under Horizon Europe ERC-CoG grant **QNattyNet**, n.101169850. Views and opinions expressed are however those of the author(s) only and do not necessarily reflect those of the European Union or the European Research Council Executive Agency. Neither the European Union nor the granting authority can be held responsible for them.

<p align="center">
  <a href="https://qnattynet.quantuminternet.it/">
    <img src="https://raw.githubusercontent.com/QuantumInternet-it/q2nsviz/main/.doxygen/assets/logo-full.png" height="80px" alt="QNattyNet">
  </a>
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="https://raw.githubusercontent.com/QuantumInternet-it/q2nsviz/main/.doxygen/assets/logo-erc.png" height="70px" alt="European Research Council">
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="https://raw.githubusercontent.com/QuantumInternet-it/q2nsviz/main/.doxygen/assets/logo-unina.png" height="70px" alt="Università Federico II">
</p>
