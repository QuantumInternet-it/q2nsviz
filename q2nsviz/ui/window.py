# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

import bisect
import logging
import os
import sys
from importlib import resources

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFontDatabase, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QSplitter,
    QSplitterHandle,
    QVBoxLayout,
    QWidget,
)

from ..logic import EventFileParser, SimulationStateManager
from . import theme as _theme
from .canvas import NetworkCanvas
from .panels import ControlPanel, InfoPanel
from .theme import Theme

logger = logging.getLogger(__name__)


def _example_traces_dir() -> str:
    """Locate the bundled example traces, which ship as package data.

    Empty string when they do not resolve to a real directory, as a non-filesystem
    import (a zipapp) would.
    """
    try:
        traces = resources.files("q2nsviz") / "example_traces"
        if traces.is_dir():
            return str(traces)
    except (ModuleNotFoundError, OSError):
        pass
    return ""


def _primary_modifier_label() -> str:
    """Name of the primary shortcut modifier as it appears on this platform's keyboard.

    Qt maps the ``Ctrl`` of a ``QKeySequence`` onto the Command key on macOS, so the
    key the user actually presses differs from the sequence's spelling.  Shortcut
    hints are labelled from this helper rather than hard-coding either form.
    """
    return "\u2318" if sys.platform == "darwin" else "Ctrl"


def _tinted_pixmap(src: QPixmap, color: QColor) -> QPixmap:
    """Return a copy of *src* recolored to *color*, preserving its alpha silhouette."""
    out = QPixmap(src.size())
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.drawPixmap(0, 0, src)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(out.rect(), color)
    painter.end()
    return out


class _ElidedLabel(QLabel):
    """A label that shortens its text with an ellipsis when there is no room for it.

    A plain ``QLabel`` imposes the width of its text on the layout, and with
    it on the window.  This one accepts any width: it is painted as usual
    when the text fits, and elided otherwise.
    """

    def __init__(self, text: str):
        super().__init__(text)
        self.setMinimumWidth(1)

    def paintEvent(self, event):
        rect = self.contentsRect()
        if self.fontMetrics().horizontalAdvance(self.text()) <= rect.width():
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        elided = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), elided)


class _DividerHandle(QSplitterHandle):
    """Handle of ``_Divider``: a double click restores the default split."""

    def mouseDoubleClickEvent(self, event):
        self.splitter().restore()


class _Divider(QSplitter):
    """Canvas and side panel side by side, with a handle between them that the user can drag.

    Until the handle is dragged, the two share the width as the fixed
    layout of v0.1.0 did, two thirds and one third; a double click on the
    handle returns to that.
    """

    def __init__(self):
        super().__init__(Qt.Orientation.Horizontal)
        self.setHandleWidth(10)
        self.setChildrenCollapsible(False)
        self.setStyleSheet("QSplitter::handle { background: transparent; }")
        self._dragged = False
        self.splitterMoved.connect(self._on_dragged)

    def createHandle(self):
        return _DividerHandle(self.orientation(), self)

    def _on_dragged(self, _position: int, _index: int):
        self._dragged = True

    def restore(self):
        """Return to the default split."""
        self._dragged = False
        self._share()

    def _share(self):
        room = self.width() - self.handleWidth()
        first = round(room * 2 / 3)
        self.setSizes([first, room - first])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self._dragged and self.count() == 2:
            self._share()


class PlaybackController:
    """Owns the simulation clock, playback timer, and all time-navigation logic.

    Decoupled from ``QuantumVisualizerWindow`` so that playback concerns are
    separated from widget construction.  The controller reads
    ``state_manager.time_array`` and ``state_manager.t_max`` and drives the
    ``on_update`` callback after every time advance.

    Call ``connect_signals()`` once after construction to wire ``ControlPanel``
    signals, and ``setup_for_file()`` each time a new trace is loaded.

    Playback advances uniformly in simulated time.  With the "Skip idle"
    toggle on, a stretch in which nothing changes on the canvas -- no
    transfer in flight, no operation in progress, no event -- is shortened
    to ``IDLE_PAUSE_TICKS`` ticks: the clock jumps ahead within the stretch,
    never across a keyframe, so no state and no event is skipped.

    @param state_manager  Shared ``SimulationStateManager`` instance.
    @param control_panel  ``ControlPanel`` providing slider, speed, and loop widgets.
    @param on_update      Callback invoked (with no arguments) after every time step.
    @ingroup q2nsviz_app
    """

    IDLE_PAUSE_TICKS = 30

    def __init__(self, state_manager: SimulationStateManager, control_panel: ControlPanel, on_update):
        self.state_manager = state_manager
        self.control_panel = control_panel
        self._on_update = on_update
        self.current_sim_time_ns: int = 0
        self.is_playing: bool = False
        self._busy_starts: list[int] = []
        self._busy_ends: list[int] = []
        self._timer = QTimer()
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def connect_signals(self):
        """Wire all ``ControlPanel`` signals to the appropriate playback methods."""
        cp = self.control_panel
        cp.play_clicked.connect(self.start)
        cp.pause_clicked.connect(self.pause)
        cp.step_forward.connect(self.step_forward)
        cp.step_backward.connect(self.step_backward)
        cp.time_changed.connect(self._on_time_changed)
        cp.speed_changed.connect(self._on_speed_changed)

    def setup_for_file(self):
        """Reset to time zero and configure the slider for a newly loaded file.

        Called immediately after ``SimulationStateManager.load_events()``.  Does not
        invoke the update callback; the caller is responsible for triggering a
        visualization refresh.
        """
        self.current_sim_time_ns = 0
        self.is_playing = False
        self._timer.stop()
        self.control_panel.set_playing(False)
        self._index_activity()
        if self.state_manager.time_array:
            self.control_panel.time_slider.setMaximum(len(self.state_manager.time_array) - 1)
            self.control_panel.time_slider.blockSignals(True)
            self.control_panel.time_slider.setValue(0)
            self.control_panel.time_slider.blockSignals(False)

    def _index_activity(self) -> None:
        """Record the spans of simulated time in which the canvas is animated.

        Between two keyframes the picture changes only while a qubit, a
        classical bit or a packet is in flight; an operation in progress
        (the ring around a qubit) counts as activity too, so that its
        duration is always played in full.  The spans are merged and kept
        sorted, to answer "is anything moving at time t" by binary search.
        """
        spans: list[tuple[int, int]] = []
        for event in self.state_manager.events:
            t0, t1 = event.get("t0_ns"), event.get("t1_ns")
            if t0 is not None and t1 is not None and t1 > t0:
                spans.append((t0, t1))
            duration, t_end = event.get("duration_ns"), event.get("t_ns")
            if duration and duration > 0 and t_end is not None:
                spans.append((max(0, t_end - duration), t_end))
        spans.sort()
        starts: list[int] = []
        ends: list[int] = []
        for start, end in spans:
            if ends and start <= ends[-1]:
                ends[-1] = max(ends[-1], end)
            else:
                starts.append(start)
                ends.append(end)
        self._busy_starts, self._busy_ends = starts, ends

    def _idle_jump(self, t_ns: int, advance_ns: int) -> int | None:
        """Return the time to jump to when nothing changes for a long while after *t_ns*.

        The jump lands ``IDLE_PAUSE_TICKS`` ticks before the next keyframe,
        so it stays inside the stretch between two keyframes: every
        keyframe is still reached by an ordinary tick.  ``None`` when the
        toggle is off, when something is moving at *t_ns*, or when the next
        keyframe is near enough.
        """
        if not self.control_panel.skip_idle.isChecked():
            return None
        k = bisect.bisect_right(self._busy_starts, t_ns) - 1
        if k >= 0 and t_ns < self._busy_ends[k]:
            return None
        keyframes = self.state_manager.time_array
        i = bisect.bisect_right(keyframes, t_ns)
        if i >= len(keyframes):
            return None
        target = keyframes[i] - self.IDLE_PAUSE_TICKS * advance_ns
        return target if target > t_ns + advance_ns else None

    def reset(self):
        """Stop playback, return to t = 0, and restore the slider to its default range."""
        self.is_playing = False
        self._timer.stop()
        self.control_panel.set_playing(False)
        self.current_sim_time_ns = 0
        self._busy_starts, self._busy_ends = [], []
        slider = self.control_panel.time_slider
        slider.blockSignals(True)
        slider.setValue(0)
        slider.setMaximum(100)
        slider.blockSignals(False)
        self.control_panel.update_time_label(0.0, 0, 0)

    def start(self):
        """Begin timer-driven playback."""
        self.is_playing = True
        self._timer.start()

    def pause(self):
        """Suspend timer-driven playback."""
        self.is_playing = False
        self._timer.stop()

    def step_forward(self):
        """Advance to the next keyframe and invoke the update callback."""
        if not self.state_manager.time_array:
            return
        ta = self.state_manager.time_array
        idx = bisect.bisect_right(ta, self.current_sim_time_ns)
        if idx < len(ta):
            self.current_sim_time_ns = ta[idx]
        self._sync_slider()
        self._on_update()

    def step_backward(self):
        """Retreat to the previous keyframe and invoke the update callback."""
        if not self.state_manager.time_array:
            return
        ta = self.state_manager.time_array
        idx = bisect.bisect_left(ta, self.current_sim_time_ns) - 1
        self.current_sim_time_ns = ta[idx] if idx >= 0 else 0
        self._sync_slider()
        self._on_update()

    def jump_to_start(self):
        """Jump to t = 0 and invoke the update callback."""
        if not self.state_manager.time_array:
            return
        self.current_sim_time_ns = 0
        self._sync_slider()
        self._on_update()

    def jump_to_end(self):
        """Jump to the last event timestamp and invoke the update callback."""
        if not self.state_manager.time_array:
            return
        self.current_sim_time_ns = self.state_manager.t_max
        self._sync_slider()
        self._on_update()

    def _on_time_changed(self, value: int):
        """Handle time-scrubber drag: snap to the keyframe at the given slider index."""
        if self.state_manager.time_array:
            value = max(0, min(value, len(self.state_manager.time_array) - 1))
            self.current_sim_time_ns = self.state_manager.time_array[value]
        self._on_update()

    def _on_speed_changed(self, value: int):
        """Recompute and display the speed label from the slider position.

        The mapping is logarithmic: slider range [1, 100] maps to playback
        multipliers [1x, ~600x] via ``mult = 10 ** (2.778 * (value - 1) / 99)``.
        At value = 1 the exponent is 0 (1x); at value = 100 it is 2.778 (~600x).
        """
        exp = 2.778 * (value - 1) / 99
        mult = 10**exp
        if mult >= 10:
            label = f"{mult:.0f}\u00d7"
        elif mult >= 2:
            label = f"{mult:.1f}\u00d7"
        else:
            label = f"{mult:.2f}\u00d7"
        self.control_panel.update_speed_label(label)

    def _sync_slider(self):
        """Set the time-scrubber position to reflect ``current_sim_time_ns``.

        Blocks slider signals during the update so that ``time_changed`` is
        not re-emitted and does not cause a recursive update.
        """
        if not self.state_manager.time_array:
            return
        idx = bisect.bisect_right(self.state_manager.time_array, self.current_sim_time_ns) - 1
        idx = max(0, min(idx, len(self.state_manager.time_array) - 1))
        slider = self.control_panel.time_slider
        slider.blockSignals(True)
        slider.setValue(idx)
        slider.blockSignals(False)

    def _tick(self):
        """Advance playback by one wall-clock frame and invoke the update callback.

        Each 16 ms tick advances ``current_sim_time_ns`` by an amount proportional
        to the speed-slider multiplier (same log scale as ``_on_speed_changed``),
        or jumps ahead inside a long stretch with nothing changing (``_idle_jump``).
        Stops or loops at the final event timestamp depending on the loop-button state.
        """
        if not self.is_playing or not self.state_manager.time_array:
            return
        speed = self.control_panel.speed_slider.value()
        exp = 2.778 * (speed - 1) / 99
        target_ticks = 3600 / (10**exp)
        advance_ns = max(1, int(self.state_manager.t_max / target_ticks))
        jump = self._idle_jump(self.current_sim_time_ns, advance_ns)
        target = self.current_sim_time_ns + advance_ns if jump is None else jump
        self.current_sim_time_ns = min(target, self.state_manager.t_max)
        if self.current_sim_time_ns >= self.state_manager.t_max:
            if self.control_panel.loop_btn.isChecked():
                self.current_sim_time_ns = 0
            else:
                self.pause()
                self.control_panel.set_playing(False)
        self._sync_slider()
        self._on_update()


class QuantumVisualizerWindow(QMainWindow):
    """Top-level application window.

    Owns the ``SimulationStateManager``, the ``NetworkCanvas``, the
    ``ControlPanel``, and the ``InfoPanel``.  Coordinates playback via a
    ``PlaybackController`` and propagates time-step changes to all child
    widgets through ``_update_visualization()``.

    The single source of truth for the current simulation time is
    ``playback.current_sim_time_ns``; all other widgets derive their
    displayed state from that value on each ``_update_visualization()`` call.
    @ingroup q2nsviz_app
    """

    def __init__(self):
        super().__init__()
        self.state_manager = SimulationStateManager()
        self._last_filename: str | None = None

        self.setWindowTitle("Q2NSViz - Quantum Network Trace Visualizer")
        self._setup_ui()
        self._fit_to_screen()
        # PlaybackController is created after _setup_ui so that control_panel exists.
        self.playback = PlaybackController(self.state_manager, self.control_panel, self._update_visualization)
        self.playback.connect_signals()
        self.playback._on_speed_changed(self.control_panel.speed_slider.value())
        self.setStyleSheet(f"background-color: {Theme.BG_DARK.name()};")
        self.statusBar().setStyleSheet(f"""
            QStatusBar {{
                background-color: {Theme.BG_MEDIUM.name()};
                color: {Theme.TEXT_SECONDARY.name()};
                border-top: 1px solid {Theme.BORDER.name()};
                padding: 4px 8px;
                font-size: 12px;
            }}
        """)
        self.statusBar().showMessage("Ready. Load a simulation file to begin.")
        self._trace_issues: list[str] = []
        self._issues_button = QPushButton()
        self._issues_button.setFlat(True)
        self._issues_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._issues_button.setToolTip("List the issues found when the trace was loaded")
        self._issues_button.clicked.connect(self._show_trace_issues)
        self._issues_button.hide()
        self._style_issues_button()
        self.statusBar().addPermanentWidget(self._issues_button)
        self._setup_shortcuts()

    DEFAULT_SIZE = (1600, 948)

    def _fit_to_screen(self):
        """Open at the default size, or smaller on a screen that cannot hold it, centered.

        40 px are left for the title bar, which is outside the size of the window.
        """
        width, height = self.DEFAULT_SIZE
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(width, height)
            return
        geo = screen.availableGeometry()
        self.resize(min(width, geo.width()), min(height, geo.height() - 40))
        x = (geo.width() - self.width()) // 2
        y = (geo.height() - self.height()) // 2
        self.move(geo.left() + max(x, 0), geo.top() + max(y, 0))

    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(10)
        top_bar = self._create_top_bar()
        self._top_bar = top_bar
        main_layout.addWidget(top_bar)

        self.divider = _Divider()
        self.canvas = NetworkCanvas(self.state_manager)
        self.info_panel = InfoPanel()
        self.divider.addWidget(self.canvas)
        self.divider.addWidget(self.info_panel)
        self.divider.handle(1).setToolTip("Drag to resize, double-click to restore")
        main_layout.addWidget(self.divider, 1)

        self.control_panel = ControlPanel()
        main_layout.addWidget(self.control_panel)

    def _build_topbar_stylesheet(self) -> str:
        return f"""
            QFrame {{
                background-color: {Theme.BG_TOPBAR.name()};
                border-radius: 12px;
                padding: 12px;
            }}
            QPushButton {{
                background-color: {Theme.PRIMARY.name()};
                color: white;
                border: none;
                padding: 10px 20px;
                border-radius: 6px;
                font-weight: 500;
                font-size: 13px;
            }}
            QPushButton:hover {{
                background-color: {Theme.PRIMARY_HOVER.name()};
            }}
            QPushButton:pressed {{
                background-color: {Theme.PRIMARY_DARK.name()};
            }}
            QPushButton#secondary {{
                background-color: transparent;
                color: {Theme.TEXT_PRIMARY.name()};
                border: 1px solid {Theme.BORDER.name()};
            }}
            QPushButton#secondary:hover {{
                background-color: {Theme.BG_LIGHT.name()};
                border-color: {Theme.PRIMARY_HOVER.name()};
            }}
            QPushButton#secondary:checked {{
                background-color: {Theme.PRIMARY.name()};
                border-color: {Theme.PRIMARY.name()};
                color: white;
            }}
            QLabel {{
                color: {Theme.TEXT_PRIMARY.name()};
                font-size: 18px;
                font-weight: 600;
            }}
        """

    def _create_top_bar(self) -> QWidget:
        bar = QFrame()
        bar.setStyleSheet(self._build_topbar_stylesheet())
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(8, 6, 8, 6)

        # Left side: logo and title
        _assets_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
        logo_path = os.path.join(_assets_dir, "logo-qnattynet.png")
        self._logo_label = QLabel()
        self._logo_label.setStyleSheet("background: transparent; padding: 3px 6px;")
        pix = QPixmap(logo_path)
        self._logo_pixmap = (
            pix.scaled(
                QSize(500, 36),
                aspectRatioMode=Qt.AspectRatioMode.KeepAspectRatio,
                transformMode=Qt.TransformationMode.SmoothTransformation,
            )
            if not pix.isNull()
            else QPixmap()
        )
        self._apply_logo()
        layout.addWidget(self._logo_label, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addSpacing(12)

        self._title_label = _ElidedLabel("Q2NSViz: Quantum Network Trace Visualizer")
        self._title_label.setStyleSheet(
            f"color: {Theme.TEXT_PRIMARY.name()}; font-size: 16px; font-weight: 600; background: transparent;"
        )
        layout.addWidget(self._title_label)
        layout.addSpacing(16)

        layout.addStretch()

        # Right side
        self._dark_btn = QPushButton("Dark")
        self._dark_btn.setObjectName("secondary")
        self._dark_btn.setToolTip("Switch to dark / light mode")
        self._dark_btn.clicked.connect(self._toggle_dark)
        layout.addWidget(self._dark_btn)

        self._legend_btn = QPushButton("Legend")
        self._legend_btn.setObjectName("secondary")
        self._legend_btn.setToolTip("Toggle legend (L)")
        self._legend_btn.setCheckable(True)
        self._legend_btn.setChecked(True)
        self._legend_btn.clicked.connect(self._toggle_legend)
        layout.addWidget(self._legend_btn)

        self._arrange_btn = QPushButton("Arrange")
        self._arrange_btn.setObjectName("secondary")
        self._arrange_btn.setToolTip("Arrange the nodes automatically, or as placed by the trace (A)")
        self._arrange_btn.setCheckable(True)
        self._arrange_btn.clicked.connect(self._toggle_arrangement)
        layout.addWidget(self._arrange_btn)

        help_btn = QPushButton("Shortcuts")
        help_btn.setObjectName("secondary")
        help_btn.setToolTip("Keyboard shortcuts")
        help_btn.clicked.connect(self._show_shortcuts)
        layout.addWidget(help_btn)

        layout.addItem(QSpacerItem(20, 0, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum))

        reload_btn = QPushButton("\u21ba\u00a0Reload")
        reload_btn.setObjectName("secondary")
        reload_btn.setToolTip("Reload the last opened trace file")
        reload_btn.clicked.connect(self._reload_file)
        layout.addWidget(reload_btn)

        reset_btn = QPushButton("\u2715\u00a0Reset")
        reset_btn.setObjectName("secondary")
        reset_btn.setToolTip("Reset simulation to the start")
        reset_btn.clicked.connect(self._reset_simulation)
        layout.addWidget(reset_btn)

        export_btn = QPushButton("Export\u2026")
        export_btn.setObjectName("secondary")
        export_btn.setToolTip("Save the current canvas as an image")
        export_btn.clicked.connect(self._export_canvas)
        layout.addWidget(export_btn)

        layout.addItem(QSpacerItem(20, 0, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum))

        load_btn = QPushButton("Load Simulation")
        load_btn.setToolTip(f"Open a trace file ({_primary_modifier_label()}+O)")
        load_btn.clicked.connect(self._load_file)
        layout.addWidget(load_btn)

        return bar

    def _setup_shortcuts(self):
        QShortcut(QKeySequence("Space"), self).activated.connect(self.control_panel.play_btn.click)
        QShortcut(QKeySequence("Right"), self).activated.connect(self.playback.step_forward)
        QShortcut(QKeySequence("Left"), self).activated.connect(self.playback.step_backward)
        QShortcut(QKeySequence("Ctrl+O"), self).activated.connect(self._load_file)
        QShortcut(QKeySequence("Home"), self).activated.connect(self.playback.jump_to_start)
        QShortcut(QKeySequence("End"), self).activated.connect(self.playback.jump_to_end)
        QShortcut(QKeySequence("L"), self).activated.connect(self._toggle_legend)
        QShortcut(QKeySequence("N"), self).activated.connect(self._toggle_node_labels)
        QShortcut(QKeySequence("A"), self).activated.connect(self._toggle_arrangement)
        QShortcut(QKeySequence("F"), self).activated.connect(self.canvas.fit_view)
        for key in ("+", "="):
            QShortcut(QKeySequence(key), self).activated.connect(lambda: self.canvas.zoom_by(1.25))
        QShortcut(QKeySequence("-"), self).activated.connect(lambda: self.canvas.zoom_by(0.8))

    def _load_file(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Open Simulation File", _example_traces_dir(), "JSON Files (*.json *.ndjson);;All Files (*)"
        )
        if filename:
            self.load_file(filename)

    def load_file(self, filename: str):
        """Load a simulation trace from *filename* and initialize playback.

        Calls ``EventFileParser.load_from_file()``, resets the state manager,
        and repaints all child widgets at simulation time zero.  Parse errors and
        validation issues are written to the log and counted by an indicator in
        the status bar, which lists them on a click until the next load, without
        aborting the load.

        @param filename  Absolute path to the trace file.
        @warning         Displays a ``QMessageBox.critical`` dialog on
                         ``OSError`` or any unexpected exception.
        """
        self._last_filename = filename
        self._set_trace_issues([])
        try:
            events, parse_errors = EventFileParser.load_from_file(filename)
            self.state_manager.load_events(events)
            self.playback.setup_for_file()
            self.canvas.reset()
            self._update_visualization()
            QTimer.singleShot(0, self._prepare_charts)
            self.statusBar().showMessage(f"Loaded: {os.path.basename(filename)} ({len(events)} events)")
            if parse_errors:
                logger.warning("Parse errors in %s: %s", filename, parse_errors)
            self._set_trace_issues([*parse_errors, *self.state_manager.validation_issues])
        except Exception as exc:
            QMessageBox.critical(self, "Load Error", f"Failed to load file:\n{exc}")
            logger.exception("Failed to load file: %s", filename)

    def _prepare_charts(self):
        """Compute the chart series of the loaded trace ahead of their first display."""
        if self.info_panel.chart_canvas is not None:
            self.info_panel.chart_canvas.prepare(self.state_manager)

    def _reset_simulation(self):
        """Stop playback, clear all loaded state, and return the UI to its initial state."""
        self.playback.reset()
        self.state_manager.reset()
        self.canvas.reset()
        if self.info_panel.chart_canvas:
            self.info_panel.chart_canvas.clear()
        self.info_panel.update_log([], 0)
        self.info_panel.entangle_table.setRowCount(0)
        self.info_panel.stats_table.setRowCount(0)
        self._set_trace_issues([])
        self.statusBar().showMessage("Ready. Load a simulation file to begin.")

    def _set_trace_issues(self, issues: list[str]) -> None:
        """Show the status-bar indicator of the issues found in the loaded trace, or hide it if there are none."""
        self._trace_issues = issues
        count = len(issues)
        self._issues_button.setText(f"⚠ {count} trace issue{'' if count == 1 else 's'}")
        self._issues_button.setVisible(count > 0)

    def _style_issues_button(self) -> None:
        """Color the trace-issue indicator after the active palette."""
        self._issues_button.setStyleSheet(
            f"QPushButton {{ color: {Theme.WARNING.name()}; background: transparent; border: none;"
            f" font-size: 12px; font-weight: 600; padding: 0 6px; }}"
            f" QPushButton:hover {{ text-decoration: underline; }}"
        )

    def _show_trace_issues(self) -> None:
        """List the issues found in the loaded trace, in a dialog that does not block the window."""
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("Trace issues")
        dialog.resize(820, 420)
        dialog.setStyleSheet(
            f"QDialog, QPlainTextEdit {{ background-color: {Theme.BG_MEDIUM.name()};"
            f" color: {Theme.TEXT_PRIMARY.name()}; }}"
            f" QLabel {{ color: {Theme.TEXT_SECONDARY.name()}; background: transparent; }}"
            f" QPushButton {{ background-color: {Theme.PRIMARY.name()}; color: white; border: none;"
            f" border-radius: 4px; padding: 5px 16px; }}"
        )
        intro = QLabel(
            f"Found when {os.path.basename(self._last_filename or 'the trace')} was loaded. The rest of the "
            "trace is replayed: only the events marked as skipped or not replayed are left out of the view. "
            "Lines are those of the file; events are numbered from 0, lines that are not JSON excluded."
        )
        intro.setWordWrap(True)
        listing = QPlainTextEdit("\n".join(self._trace_issues))
        listing.setReadOnly(True)
        listing.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout = QVBoxLayout(dialog)
        layout.addWidget(intro)
        layout.addWidget(listing)
        layout.addWidget(buttons)
        dialog.open()

    def _update_visualization(self):
        """Query the replay engine once and dispatch the state to all child widgets.

        Called after any change to ``current_sim_time_ns``.  Performs the
        single per-frame ``snapshot_at()`` query and pushes the resulting
        ``Snapshot`` to the network canvas and the information panel; derives
        the display step index via binary search for the status bar readout.

        Safe to call on an empty trace: every widget then renders its empty state.
        """
        t_ns = self.playback.current_sim_time_ns
        snap = self.state_manager.snapshot_at(t_ns)
        self.canvas.set_snapshot(snap)
        t_us = t_ns / 1000
        ta = self.state_manager.time_array
        display_step = bisect.bisect_right(ta, t_ns)
        total_steps = len(ta)
        self.control_panel.update_time_label(t_us, display_step, total_steps)
        self.info_panel.update_log(self.state_manager.log_events, self.state_manager.log_count_at(t_ns))
        self.info_panel.update_entanglement(snap.entangled_states)
        live_qubits = len(snap.live_qubit_labels)
        self.info_panel.update_stats(
            len(snap.nodes),
            len(self.state_manager.events),
            self.state_manager.t_max / 1000 if self.state_manager.t_max else 0,
            qubits=live_qubits,
            entangled=len(snap.entangled_states),
            measured=len(snap.measured_qubits),
            lost=len(snap.lost_qubits),
            discarded=len(snap.discarded_qubits),
        )
        self.info_panel.update_charts(self.state_manager, snap)

        self.statusBar().showMessage(
            f"Time: {t_us:.3f}\u202f\u03bcs | Step: {display_step}/{total_steps} | "
            f"Qubits: {live_qubits} | Entangled States: {len(snap.entangled_states)}"
        )

    def _toggle_dark(self):
        """Switch between light and dark color palettes for this session."""
        is_now_dark = _theme.toggle_dark()
        self._dark_btn.setText("Light" if is_now_dark else "Dark")
        self.apply_theme()
        if self.info_panel.chart_canvas and self.state_manager.time_array:
            snap = self.state_manager.snapshot_at(self.playback.current_sim_time_ns)
            self.info_panel.update_charts(self.state_manager, snap)

    def _toggle_legend(self):
        """Show or hide the canvas legend; syncs the toolbar button state."""
        visible = self.canvas.toggle_legend()
        self._legend_btn.setChecked(visible)

    def _toggle_arrangement(self):
        """Arrange the nodes automatically, or place them as the trace does; syncs the toolbar button state."""
        self._arrange_btn.setChecked(self.canvas.toggle_arrangement())

    def _toggle_node_labels(self):
        """Show or hide node labels on the canvas."""
        self.canvas.toggle_node_labels()

    def _export_canvas(self):
        """Save the current canvas view as an image file."""
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Canvas", "canvas.png", "PNG Image (*.png);;JPEG Image (*.jpg);;All Files (*)"
        )
        if path:
            self.canvas.picture().save(path)

    def _reload_file(self):
        """Reload the last opened trace file."""
        if self._last_filename:
            self.load_file(self._last_filename)

    def _show_shortcuts(self):
        """Display a summary of keyboard shortcuts with styled key badges."""
        _kb = (
            "background:#e8eaed; border:1px solid #c0c3c8;"
            " border-bottom:2px solid #a0a3a8; border-radius:4px;"
            " padding:2px 8px; font-family:monospace; font-size:11px;"
        )
        html = (
            f"<table cellpadding='5' cellspacing='0' style='font-size:13px;'>"
            f"<tr><td colspan='2' style='padding-top:0;padding-bottom:4px;'><b>Playback</b></td></tr>"
            f"<tr><td align='right'><span style='{_kb}'>Space</span></td>"
            f"    <td style='padding-left:14px;'>Play / Pause</td></tr>"
            f"<tr><td align='right'>"
            f"    <span style='{_kb}'>&#8592;</span>&nbsp;"
            f"    <span style='{_kb}'>&#8594;</span></td>"
            f"    <td style='padding-left:14px;'>Step backward / forward</td></tr>"
            f"<tr><td align='right'>"
            f"    <span style='{_kb}'>Home</span>&nbsp;"
            f"    <span style='{_kb}'>End</span></td>"
            f"    <td style='padding-left:14px;'>Jump to start / end</td></tr>"
            f"<tr><td colspan='2' style='padding-top:10px;padding-bottom:4px;'><b>File</b></td></tr>"
            f"<tr><td align='right'>"
            f"    <span style='{_kb}'>{_primary_modifier_label()}</span>&nbsp;+&nbsp;"
            f"    <span style='{_kb}'>O</span></td>"
            f"    <td style='padding-left:14px;'>Open trace file</td></tr>"
            f"<tr><td colspan='2' style='padding-top:10px;padding-bottom:4px;'><b>Display</b></td></tr>"
            f"<tr><td align='right'><span style='{_kb}'>L</span></td>"
            f"    <td style='padding-left:14px;'>Toggle legend</td></tr>"
            f"<tr><td align='right'><span style='{_kb}'>N</span></td>"
            f"    <td style='padding-left:14px;'>Toggle node labels</td></tr>"
            f"<tr><td colspan='2' style='padding-top:10px;padding-bottom:4px;'><b>Network view</b></td></tr>"
            f"<tr><td align='right'><span style='{_kb}'>A</span></td>"
            f"    <td style='padding-left:14px;'>Arrange the nodes automatically / as in the trace</td></tr>"
            f"<tr><td align='right'>"
            f"    <span style='{_kb}'>+</span>&nbsp;"
            f"    <span style='{_kb}'>&#8722;</span></td>"
            f"    <td style='padding-left:14px;'>Zoom in / out (or scroll on the canvas)</td></tr>"
            f"<tr><td align='right'><span style='{_kb}'>F</span></td>"
            f"    <td style='padding-left:14px;'>Fit to the canvas (or double-click)</td></tr>"
            f"<tr><td align='right'><span style='{_kb}'>Drag</span></td>"
            f"    <td style='padding-left:14px;'>Move the network</td></tr>"
            f"</table>"
        )
        QMessageBox.information(self, "Keyboard Shortcuts", html)

    def _apply_logo(self):
        """Set the top-bar logo, tinted to a light tone in dark mode for legibility."""
        if self._logo_pixmap.isNull():
            return
        if _theme.is_dark():
            self._logo_label.setPixmap(_tinted_pixmap(self._logo_pixmap, QColor(Theme.TEXT_PRIMARY)))
        else:
            self._logo_label.setPixmap(self._logo_pixmap)

    def apply_theme(self):
        """Re-apply the active color palette to the window and all child widgets.

        Call after ``toggle_dark()`` to propagate palette changes throughout
        the application.  Updates stylesheets and triggers a canvas repaint.
        """
        self.setStyleSheet(f"background-color: {Theme.BG_DARK.name()};")
        self.statusBar().setStyleSheet(f"""
            QStatusBar {{
                background-color: {Theme.BG_MEDIUM.name()};
                color: {Theme.TEXT_SECONDARY.name()};
                border-top: 1px solid {Theme.BORDER.name()};
                padding: 4px 8px;
                font-size: 12px;
            }}
        """)
        if hasattr(self, "_top_bar"):
            self._top_bar.setStyleSheet(self._build_topbar_stylesheet())
            for _btn in self._top_bar.findChildren(QPushButton):
                self._top_bar.style().unpolish(_btn)
                self._top_bar.style().polish(_btn)
                _btn.update()
        if hasattr(self, "_title_label"):
            self._title_label.setStyleSheet(
                f"color: {Theme.TEXT_PRIMARY.name()}; font-size: 16px; font-weight: 600; background: transparent;"
            )
        if hasattr(self, "_logo_label"):
            self._apply_logo()
        self._style_issues_button()
        self.control_panel.apply_theme()
        self.info_panel.apply_theme()
        self.canvas.apply_theme()


def main(initial_file: str | None = None):
    """Launch the Quantum Network Visualizer application."""
    app = QApplication(sys.argv)
    app.setApplicationName("Q2NSViz")
    app.setApplicationDisplayName("Q2NSViz: Quantum Network Trace Visualizer")
    app.setStyle("Fusion")
    app.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont))

    _icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "logo-qnattynet.png")
    if os.path.isfile(_icon_path):
        app.setWindowIcon(QIcon(_icon_path))

    window = QuantumVisualizerWindow()
    window.show()

    def report_error(exc_type, exc, tb):
        logger.error("Unexpected error", exc_info=(exc_type, exc, tb))
        window.statusBar().showMessage(f"Error: {exc} (details in the log)")

    sys.excepthook = report_error

    if initial_file:
        window.load_file(initial_file)

    return app.exec()


__all__ = ["PlaybackController", "QuantumVisualizerWindow", "main"]
