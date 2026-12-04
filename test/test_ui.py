# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

"""Interface: window size, playback with idle time skipped, charts, side-panel tables,
fitted network view, zoom and automatic arrangement of the nodes.
"""

from __future__ import annotations

import bisect
import collections
import itertools
import json
import math
import os
import pathlib
import random
import time

import pytest

pytest.importorskip("PyQt6")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from helpers import loaded, make_random_events, make_two_node_events
from PyQt6.QtCore import QEvent, QPointF, QRectF
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QDialog, QPlainTextEdit

from q2nsviz import SimulationStateManager
from q2nsviz.logic import EventFileParser
from q2nsviz.ui.canvas import NetworkCanvas
from q2nsviz.ui.charts import MATPLOTLIB_AVAILABLE, _band, _live_qubit_series
from q2nsviz.ui.layout import arrange, fit_scale
from q2nsviz.ui.panels import ControlPanel, InfoPanel
from q2nsviz.ui.window import PlaybackController, QuantumVisualizerWindow

_EXAMPLES = sorted((pathlib.Path(__file__).parent.parent / "q2nsviz" / "example_traces").glob("*.json"))


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# What a 1280 x 720 screen leaves to the window once its frame and a task bar are drawn.
# The minimum width of the window depends on the fonts of the system, about 1080-1100 px.
_LAPTOP_SIZE = (1200, 680)


def test_window_can_be_made_small_enough_for_a_laptop_screen(app):
    """Test that the window accepts sizes that fit a 1280 x 720 screen, and that it does
    not open larger than the screen it is on.
    """
    win = QuantumVisualizerWindow()
    win.show()
    app.processEvents()
    smallest = win.minimumSizeHint()
    assert smallest.width() <= _LAPTOP_SIZE[0] and smallest.height() <= _LAPTOP_SIZE[1], smallest
    available = app.primaryScreen().availableGeometry()
    assert win.width() <= max(available.width(), smallest.width())
    assert win.height() <= max(available.height(), smallest.height())
    win.resize(*_LAPTOP_SIZE)
    app.processEvents()
    assert (win.width(), win.height()) == _LAPTOP_SIZE
    win.close()


def _play(path, *, skip_idle: bool) -> tuple[PlaybackController, list[int]]:
    """Load *path*, tick the playback clock to the end, and return the times it showed."""
    sm = SimulationStateManager()
    sm.load_events(str(path))
    panel = ControlPanel()
    panel.skip_idle.setChecked(skip_idle)
    playback = PlaybackController(sm, panel, lambda: None)
    playback.connect_signals()
    playback.setup_for_file()
    playback.is_playing = True
    times = [playback.current_sim_time_ns]
    while playback.is_playing and len(times) < 100_000:
        playback._tick()
        times.append(playback.current_sim_time_ns)
    return playback, times


def _ordinary_tick(times: list[int]) -> int:
    return collections.Counter(b - a for a, b in itertools.pairwise(times)).most_common(1)[0][0]


@pytest.mark.parametrize("path", _EXAMPLES[:2], ids=lambda p: p.stem)
def test_skipping_idle_time_never_skips_a_state(app, path):
    """Test that, with "Skip idle" on, the clock jumps only inside a stretch between two
    keyframes in which nothing is moving, so every keyframe is still reached by an
    ordinary tick; that no still stretch outlasts the pause it is shortened to; and that
    every stretch it shortens is still shown, in a playback that takes less time.
    """
    playback, times = _play(path, skip_idle=True)
    _, uniform = _play(path, skip_idle=False)
    keyframes = playback.state_manager.time_array
    starts, ends = playback._busy_starts, playback._busy_ends
    tick = _ordinary_tick(times)

    def busy(t: int) -> bool:
        k = bisect.bisect_right(starts, t) - 1
        return k >= 0 and t < ends[k]

    jumps = 0
    still = 0
    for a, b in itertools.pairwise(times):
        crossed = bisect.bisect_right(keyframes, b) - bisect.bisect_right(keyframes, a)
        if b - a > tick:
            jumps += 1
            assert crossed == 0, f"the jump {a} -> {b} crosses a keyframe"
            assert not busy(a) and not busy(b), f"the jump {a} -> {b} touches a transfer or an operation"
            assert not any(a < s <= b for s in starts), (
                f"the jump {a} -> {b} passes over a transfer or an operation"
            )
        still = 0 if busy(a) or crossed else still + 1
        assert still <= PlaybackController.IDLE_PAUSE_TICKS + 1
    assert jumps > 0
    assert times[-1] == playback.state_manager.t_max and not playback.is_playing
    assert len(times) < len(uniform) / 2

    shown = {bisect.bisect_right(keyframes, t) for t in times}
    pause = PlaybackController.IDLE_PAUSE_TICKS * tick
    for i, (start, end) in enumerate(itertools.pairwise(keyframes), start=1):
        if end - start > pause + tick:
            assert i in shown, f"the stretch {start}..{end} is never shown"


@pytest.mark.skipif(not MATPLOTLIB_AVAILABLE, reason="matplotlib unavailable")
def test_chart_series_follow_the_replay_and_keep_the_shape_of_dense_data():
    """The live-qubit series equals the engine at every keyframe, and the band of a dense series
    keeps its area and its extremes.
    """
    for events in ([], make_two_node_events(), make_random_events(2)):
        sm = loaded(events)
        series = _live_qubit_series(sm.events, sm.time_array)
        assert list(series) == [float(len(sm.snapshot_at(t).live_qubit_labels)) for t in sm.time_array]
    assert _band([0.0, 10.0], [0.0, 10.0], columns=5)[3] == pytest.approx([1, 3, 5, 7, 9])
    rng = random.Random(2)
    xs, ys = [0.0], [rng.random()]
    for _ in range(5000):
        xs.append(xs[-1] + rng.choice((0.0, 0.01, 0.3, 2.5)))
        ys.append(rng.uniform(-3, 9))
    positions, lows, highs, means = _band(xs, ys, columns=64)
    assert (positions[0], positions[-1]) == (xs[0], xs[-1])
    width = (xs[-1] - xs[0]) / 64
    area = sum((ys[i] + ys[i + 1]) / 2 * (xs[i + 1] - xs[i]) for i in range(len(xs) - 1))
    assert math.isclose(sum(means) * width, area, rel_tol=1e-9)
    for x, y in zip(xs, ys, strict=True):
        column = min(63, int((x - xs[0]) / width))
        assert lows[column] - 1e-9 <= y <= highs[column] + 1e-9


def _wait(app, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def _expected_bars(panel, snap) -> list[int]:
    counts = dict.fromkeys(panel.chart_canvas._bar_names, 0)
    for label in snap.live_qubit_labels:
        if label not in snap.inflight_qubits and snap.qubits[label].node in snap.nodes:
            counts[snap.qubits[label].node] += 1
    counts["In-Flight"] = len(snap.inflight_qubits)
    counts["Lost"] = len(snap.lost_qubits)
    return [counts[name] for name in panel.chart_canvas._bar_names]


def test_charts_settle_on_the_last_state_of_a_burst(app, monkeypatch):
    """Test that a burst of updates redraws the charts at most once per refresh interval,
    and that the charts end on the last state of the burst.
    """
    panel = InfoPanel()
    if panel.chart_canvas is None:
        pytest.skip("matplotlib unavailable")
    sm = loaded(make_random_events(5))
    panel.resize(460, 620)
    panel.show()
    panel.tabs.setCurrentWidget(panel._charts_tab)
    app.processEvents()
    drawn = []
    original = panel.chart_canvas.update_charts
    monkeypatch.setattr(
        panel.chart_canvas,
        "update_charts",
        lambda manager, snap: (drawn.append(snap.t_ns), original(manager, snap))[1],
    )
    _wait(app, 2 * panel.CHART_REFRESH_MS / 1000)
    instants = sm.time_array[10:40]
    started = time.monotonic()
    for t in instants:
        panel.update_charts(sm, sm.snapshot_at(t))
    intervals = int((time.monotonic() - started) * 1000 / panel.CHART_REFRESH_MS)
    assert len(drawn) <= 2 + intervals
    deadline = time.monotonic() + 2.0
    while drawn[-1:] != [instants[-1]] and time.monotonic() < deadline:
        _wait(app, panel.CHART_REFRESH_MS / 1000)
    assert drawn[-1] == instants[-1]
    canvas = panel.chart_canvas
    assert [marker.get_xdata()[0] for marker in canvas._markers] == [instants[-1] / 1000] * 3
    assert [bar.get_height() for bar in canvas._bars] == _expected_bars(panel, sm.snapshot_at(instants[-1]))


def _table(table) -> list[list[str]]:
    return [[table.item(r, c).text() for c in range(table.columnCount())] for r in range(table.rowCount())]


def test_tables_show_the_state_of_the_replay_after_any_jump(app, tmp_path):
    """Test that the Entangled States and Statistics tables, which rewrite only the rows
    that change, show after each of a series of jumps in both directions, and after a
    reset and a reload, exactly what the snapshot at that time holds.
    """
    trace = tmp_path / "random.ndjson"
    trace.write_text("\n".join(json.dumps(event) for event in make_random_events(5, 400)))
    win = QuantumVisualizerWindow()
    win.show()
    win.load_file(str(trace))
    manager, panel = win.state_manager, win.info_panel
    rng = random.Random(3)
    sizes = set()

    def check(t_ns: int) -> None:
        win.playback.current_sim_time_ns = t_ns
        win._update_visualization()
        snap = manager.snapshot_at(t_ns)
        states = sorted((sorted(m) for m in snap.entangled_states.values()), key=lambda m: (-len(m), m))
        assert _table(panel.entangle_table) == [[f"State {i + 1}", ", ".join(m)] for i, m in enumerate(states)]
        stats = dict(_table(panel.stats_table))
        assert stats["Live Qubits"] == str(len(snap.live_qubit_labels))
        assert stats["Measured Qubits"] == str(len(snap.measured_qubits))
        assert stats["Lost Qubits"] == str(len(snap.lost_qubits))
        assert stats["Discarded Qubits"] == str(len(snap.discarded_qubits))
        assert stats["Entangled States (\u22652)"] == str(len(snap.entangled_states))
        sizes.add(len(states))

    for _ in range(300):
        check(rng.choice(manager.time_array))
    assert len(sizes) > 2
    win._reset_simulation()
    assert panel.entangle_table.rowCount() == 0
    win.load_file(str(trace))
    for _ in range(30):
        check(rng.choice(manager.time_array))
    win.close()


def test_trace_issues_stay_listed_in_the_status_bar_until_the_next_load(app, tmp_path):
    """Test that the issues found when a trace is loaded are counted in the status bar
    through the whole playback, listed on a click, and cleared by a trace without issues,
    and that the fields which crashed the canvas of v0.2.0 never reach it.
    """
    events = [
        *make_two_node_events(with_entangle=True),
        {"type": "sendPacket", "t0_ns": 160, "t1_ns": 200, "from": "Alice", "to": "Bob", "label": 5},
        {"type": "createNode", "t_ns": 160, "label": 7},
        {"type": "futureEventType", "t_ns": 170},
    ]
    trace = tmp_path / "issues.ndjson"
    trace.write_text("\n".join(json.dumps(event) for event in events) + "\nnot json\n")
    win = QuantumVisualizerWindow()
    win.show()
    win.load_file(str(trace))
    issues = list(win._trace_issues)
    assert len(issues) == 4 and issues[0].startswith("Line 10:")
    for t_ns in win.state_manager.time_array:
        win.playback.current_sim_time_ns = t_ns
        win._update_visualization()
        win.canvas.grab()
        assert win._issues_button.isVisible() and win._issues_button.text() == "⚠ 4 trace issues"
    for _ in range(3):
        win._show_trace_issues()
        dialog = win.findChild(QDialog)
        assert dialog.findChild(QPlainTextEdit).toPlainText().splitlines() == issues
        dialog.close()
        app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert win.findChild(QDialog) is None
    win.load_file(str(_EXAMPLES[0]))
    assert not win._issues_button.isVisible() and win._trace_issues == []
    win.close()


def _chain(n: int) -> list[dict]:
    events = [
        {"type": "createNode", "t_ns": 0, "label": f"N{i}", "x": 100 * i / (n - 1), "y": 50} for i in range(n)
    ]
    for i in range(n - 1):
        events.append({"type": "createChannel", "t_ns": 0, "from": f"N{i}", "to": f"N{i + 1}", "kind": "quantum"})
    events += [{"type": "createQubit", "t_ns": 1, "label": f"q{i}", "node": f"N{i}"} for i in range(n)]
    events += [{"type": "createQubit", "t_ns": 2, "label": f"m{i}", "node": "N3"} for i in range(20)]
    return events + [{"type": "measure", "t_ns": 3, "bit": f"m{i}", "base": "Z"} for i in range(20)]


def _canvas(events: list[dict], size: tuple[int, int] = (1047, 609)) -> NetworkCanvas:
    manager = SimulationStateManager()
    manager.load_events(events)
    canvas = NetworkCanvas(manager)
    canvas.resize(*size)
    canvas.set_snapshot(manager.snapshot_at(manager.t_max))
    canvas.grab()
    return canvas


def _pixels(canvas: NetworkCanvas) -> bytes:
    image = canvas.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    raw = image.constBits()
    raw.setsize(image.sizeInBytes())
    return bytes(raw)


def test_shipped_examples_keep_their_layout_and_crowded_networks_are_fitted(app):
    """Test that the fitted view leaves the shipped examples as v0.1.0 placed them, and
    shrinks the node cards of a crowded network until none overlaps another, all inside
    the canvas.
    """
    for trace in _EXAMPLES:
        canvas = _canvas(EventFileParser.load_from_file(str(trace))[0], (913, 609))
        assert canvas._view_transform().isIdentity()
        for label, node in canvas.state_manager.nodes.items():
            pos = canvas._calculate_positions()[label]
            assert pos.x() == 100 + 210 + (913 - 410) * (node.x_pct / 100)
            assert pos.y() == 75 + (609 - 150) * (node.y_pct / 100)
    unplaced = [{"type": "createNode", "t_ns": 0, "label": f"N{i}"} for i in range(30)]
    for events in (_chain(40), unplaced):
        canvas = _canvas(events)
        assert canvas.FIT_MIN < canvas._fit_scale() < 1.0
        view = canvas._view_transform()
        w, h = canvas.NODE_WIDTH, canvas.NODE_HEIGHT
        centers = canvas._calculate_positions().values()
        cards = [view.mapRect(QRectF(c.x() - w / 2, c.y() - h / 2, w, h)) for c in centers]
        area = QRectF(canvas.LEGEND_RESERVE, 0, canvas.width() - canvas.LEGEND_RESERVE, canvas.height())
        assert all(area.contains(card) for card in cards)
        assert not any(a.intersects(b) for a, b in itertools.combinations(cards, 2))


def test_zoom_keeps_the_pointed_place_and_the_fitted_view_is_restored_exactly(app):
    """Test that a zoom leaves the pointed place of the network under the cursor and stays
    within its range, and that returning to the fitted view restores the picture exactly.
    """
    canvas = _canvas(_chain(12))
    fitted = _pixels(canvas)
    cursor = QPointF(700, 280)
    before, _ = canvas._view_transform().inverted()
    canvas.zoom_by(3.0, cursor)
    after, _ = canvas._view_transform().inverted()
    assert after.map(cursor).x() == pytest.approx(before.map(cursor).x())
    assert after.map(cursor).y() == pytest.approx(before.map(cursor).y())
    assert _pixels(canvas) != fitted
    canvas.zoom_by(1e6, cursor)
    assert canvas._view_transform().m11() == pytest.approx(canvas.ZOOM_MAX)
    canvas.fit_view()
    assert _pixels(canvas) == fitted
    canvas.zoom_by(1.25)
    canvas.zoom_by(0.8)
    assert not canvas._view_moved()


def test_arrangement_keeps_the_links_and_gives_every_node_its_place():
    """Test that the automatic arrangement gives every node of a chain, a ring, a star and
    a lattice a position of its own, the same at every call, with more room for the cards
    than on a single line; that a chain and a large ring are folded along their links;
    and that the links of a lattice stay shorter than the distance between far nodes.
    """
    span, need, margin = (837.0, 609.0), (140.0, 90.0), (100.0, 75.0)
    lattice = [(r * 6 + c, r * 6 + c + 1) for r in range(5) for c in range(5)]
    lattice += [(r * 6 + c, (r + 1) * 6 + c) for r in range(4) for c in range(6)]
    networks = {
        "chain": (50, list(itertools.pairwise(range(50)))),
        "ring": (40, [(i, (i + 1) % 40) for i in range(40)]),
        "star": (40, [(0, i) for i in range(1, 40)]),
        "lattice": (30, lattice),
    }
    placed = {}
    for name, (n, links) in networks.items():
        labels = [f"N{i}" for i in range(n)]
        pairs = [(f"N{a}", f"N{b}") for a, b in links]
        points = arrange(labels, pairs, span, need, margin)
        assert len({(round(x, 6), round(y, 6)) for x, y in points}) == n
        assert all(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in points)
        assert arrange(labels, pairs[::-1], span, need, margin) == points
        in_a_row = [(i / (n - 1), 0.5) for i in range(n)]
        assert fit_scale(points, span, need, margin) > 2 * fit_scale(in_a_row, span, need, margin)
        placed[name] = points
    chain = placed["chain"]
    across = sorted({round(x, 9) for x, _ in chain})[1]
    rows = sorted({round(y, 9) for _, y in chain})
    for a, b in networks["chain"][1]:
        dx, dy = abs(chain[a][0] - chain[b][0]), abs(chain[a][1] - chain[b][1])
        along_row = dy < 1e-9 and math.isclose(dx, across, rel_tol=1e-6)
        along_column = dx < 1e-9 and math.isclose(dy, rows[1] - rows[0], rel_tol=1e-6)
        assert along_row or along_column
    ring = placed["ring"]
    assert all(
        min(abs(ring[a][0] - ring[b][0]), abs(ring[a][1] - ring[b][1])) < 1e-9 for a, b in networks["ring"][1]
    )
    grid = placed["lattice"]
    far = [
        (a, b) for a, b in itertools.combinations(range(30), 2) if abs(a // 6 - b // 6) + abs(a % 6 - b % 6) >= 3
    ]
    assert max(math.dist(grid[a], grid[b]) for a, b in lattice) < min(math.dist(grid[a], grid[b]) for a, b in far)
