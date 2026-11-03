# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

import bisect
import logging
import math

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap, QTransform
from PyQt6.QtWidgets import QToolTip, QWidget

from ..logic import SimulationStateManager, Snapshot
from .layout import arrange, fit_scale
from .theme import Theme, is_dark, ui_font_family

logger = logging.getLogger(__name__)


def _diamond_path(x: float, y: float, size: float) -> QPainterPath:
    """Return the diamond marker used for classical packets and in-flight cbits."""
    path = QPainterPath()
    path.moveTo(x, y - size)
    path.lineTo(x + size, y)
    path.lineTo(x, y + size)
    path.lineTo(x - size, y)
    path.closeSubpath()
    return path


class NetworkCanvas(QWidget):
    """Custom widget that renders the network topology and quantum state.

    Paint order (back to front)
    ---------------------------
    1. Background fill
    2. Channel lines
    3. Node boxes (each with its resident qubits and classical bits)
    4. Lost-qubit crosses
    5. Measured-qubit markers
    6. In-flight qubits (colored circles on the channel lane)
    7. In-flight classical packets (``sendPacket``)
    8. In-flight classical bits (``sendCbit``)
    9. Entanglement links (colored lines between qubit circles)
    10. Legend overlay (optional)
    11. Current-time ``traceText`` overlay

    The network is drawn through a view.  The fitted view shows the whole
    network and scales the node cards down until no two of them overlap; on
    top of it the user zooms with the wheel (or a pinch), moves the network
    by dragging it, and returns to the fitted view with a double click.  The
    legend and the ``traceText`` overlay do not follow the view.

    ``NODE_GAP`` is the free space that the fitted view keeps between two
    cards and ``FIT_MIN`` its smallest scale.  The zoom ranges from
    ``ZOOM_MIN`` times the fitted view to cards ``ZOOM_MAX`` times their
    natural size, by a factor ``ZOOM_STEP`` per unit of wheel rotation, and
    a drag leaves at least ``PAN_KEEP`` pixels of the network area inside
    the widget.  ``MARKER_CAP`` is the number of measured or lost markers
    drawn in a row under a node; beyond it, the count is written.

    A qubit inside an operation window wears a ring whose style names the
    operation: dashed single for ``entangle``, solid single for ``measure``,
    solid double for ``graphMeasure``.

    The widget owns no state of its own beyond the ``Snapshot`` pushed by
    the ``QuantumVisualizerWindow`` controller via ``set_snapshot()`` and
    the qubit sets derived from it.  The shared ``state_manager`` is read
    only for the static topology and the raw event list (in-flight
    animation geometry and ``traceText`` overlays).  The widget is **not**
    thread-safe; call only from the Qt main thread.
    @ingroup q2nsviz_canvas
    """

    # -- Layout constants (pixels) -------------------------------------------
    NODE_WIDTH: int = 120  # pixel width of each node box
    NODE_HEIGHT: int = 70  # pixel height of each node box
    QUBIT_RADIUS: int = 8  # radius of qubit circles
    CHANNEL_WIDTH: int = 6  # stroke width for channel lines
    LAYOUT_MARGIN_X: int = 100  # left/right canvas margin for the node layout area
    LAYOUT_MARGIN_Y: int = 75  # top/bottom canvas margin for the node layout area
    LEGEND_RESERVE: int = 210  # left gutter reserved for the legend panel so it never overlaps nodes
    MARKER_CAP: int = 15
    NODE_GAP: int = 20
    FIT_MIN: float = 0.02
    ZOOM_MIN: float = 0.5
    ZOOM_MAX: float = 4.0
    ZOOM_STEP: float = 1.0012
    PAN_KEEP: int = 80

    def __init__(self, state_manager: SimulationStateManager):
        super().__init__()
        self.state_manager = state_manager
        self._snap: Snapshot | None = None
        self.current_time = 0
        self.inflight_qubits: set[str] = set()
        self.removed_qubits: set[str] = set()
        self.gate_qubits: set[str] = set()
        self.measuring_qubits: set[str] = set()
        self.graph_measuring_qubits: set[str] = set()
        self.lost_qubits: set[str] = set()
        self.entangled_qubits: set[str] = set()
        self.inflight_cbits: set[str] = set()
        self.removed_cbits: set[str] = set()
        self._legend_visible: bool = True
        self._show_node_labels: bool = True
        self.setMinimumSize(480, 300)
        self.setMouseTracking(True)
        self._qubit_positions_cache: dict[str, QPointF] = {}
        self._node_positions_cache: dict[str, QPointF] = {}
        self._static_pixmap: QPixmap | None = None
        self._static_key: tuple | None = None
        self._transit_index: dict[str, tuple] = {}
        self._marker_sprites: dict[tuple, QPixmap] = {}
        self._zoom: float = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._drag_from: QPointF | None = None
        self._fit: tuple | None = None
        self._view = QTransform()
        self._hint_visible: bool = True
        self._arranged: bool = False
        self._arrangement: tuple | None = None

    def _events_of(self, event_type: str) -> list[dict]:
        """Return the loaded events of one type, from the manager's load-time index."""
        return self.state_manager.events_by_type.get(event_type, [])

    def set_snapshot(self, snap: Snapshot):
        """Display the state carried by *snap* and repaint.

        Called by the ``QuantumVisualizerWindow`` controller, which performs
        the per-frame ``snapshot_at()`` query and pushes the resulting
        ``Snapshot`` here.  Unpacks the inflight, removed, and
        in-progress-operation qubit sets, then triggers a full repaint.
        Must be called from the Qt main thread.

        The removed and lost sets, which grow with the length of the trace, are
        kept as the read-only views of the snapshot instead of being copied.

        @param snap  ``Snapshot`` of the network state to render.
        """
        self._snap = snap
        self.current_time = snap.t_ns
        self.inflight_qubits = set(snap.inflight_qubits)
        self.gate_qubits = set(snap.gate_qubits)
        self.measuring_qubits = set(snap.measuring_qubits)
        self.graph_measuring_qubits = set(snap.graph_measuring_qubits)
        self.inflight_cbits = set(snap.inflight_cbits)
        self.removed_qubits = snap.removed_qubits
        self.removed_cbits = snap.removed_cbits
        self.lost_qubits = snap.lost_qubits
        self.entangled_qubits = set().union(*snap.entangled_states.values())
        self.update()

    def reset(self):
        """Clear all transient qubit sets and repaint an empty canvas.

        Called when the user loads a new file or the application starts.
        """
        self._snap = None
        self.current_time = 0
        self.inflight_qubits.clear()
        self.removed_qubits = set()
        self.gate_qubits.clear()
        self.measuring_qubits.clear()
        self.graph_measuring_qubits.clear()
        self.lost_qubits = set()
        self.entangled_qubits.clear()
        self.inflight_cbits.clear()
        self.removed_cbits = set()
        self._static_pixmap = None
        self._transit_index.clear()
        self._marker_sprites.clear()
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._fit = None
        # An empty canvas short-circuits paintEvent before the hit-test caches are
        # rebuilt, so clear them here or hover would still report the old topology.
        self._qubit_positions_cache.clear()
        self._node_positions_cache.clear()
        self.update()

    def mouseMoveEvent(self, event):
        """Hit-test nodes and in-flight qubits on hover and update the tooltip.

        Tests each node bounding box first; on a miss, scans in-flight qubits.
        Updates the Qt tooltip text so the OS displays it near the cursor.
        While the left button is held, the network follows the cursor instead.

        @param event  Qt mouse-move event providing the current cursor position.
        """
        if self._drag_from is not None:
            self._set_view(self._zoom, self._pan + event.position() - self._drag_from)
            self._drag_from = event.position()
            return
        tip = self._tip_at(event.position())
        if tip is None:
            QToolTip.hideText()
            super().mouseMoveEvent(event)
        else:
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)

    def _tip_at(self, point: QPointF) -> str | None:
        """Return the tooltip of the node or qubit drawn at *point* (widget coordinates), if any."""
        inverse, invertible = self._view.inverted()
        if not invertible:
            return None
        pos = inverse.map(point)
        for node_label, npos in self._node_positions_cache.items():
            if abs(pos.x() - npos.x()) <= self.NODE_WIDTH / 2 and abs(pos.y() - npos.y()) <= self.NODE_HEIGHT / 2:
                snap = self._snap
                qubit_count = cbit_count = 0
                if snap is not None:
                    qubit_count = snap.qubits_per_node.get(node_label, 0)
                    cbit_count = sum(1 for c in snap.live_cbits if snap.cbits[c].node == node_label)
                return f"{node_label}  |  qubits: {qubit_count}  cbits: {cbit_count}"
        hit_radius = self.QUBIT_RADIUS + 4
        for label, qpos in self._qubit_positions_cache.items():
            dx = pos.x() - qpos.x()
            dy = pos.y() - qpos.y()
            if math.sqrt(dx * dx + dy * dy) <= hit_radius:
                return label
        return None

    def mousePressEvent(self, event):
        """Start moving the network with the left button."""
        if event.button() == Qt.MouseButton.LeftButton and self.state_manager.nodes:
            self._drag_from = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            QToolTip.hideText()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        """Stop moving the network."""
        if event.button() == Qt.MouseButton.LeftButton and self._drag_from is not None:
            self._drag_from = None
            self.unsetCursor()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        """Return to the fitted view."""
        self.fit_view()

    def wheelEvent(self, event):
        """Zoom around the cursor."""
        if self.state_manager.nodes and event.phase() != Qt.ScrollPhase.ScrollMomentum:
            self.zoom_by(self.ZOOM_STEP ** event.angleDelta().y(), event.position())
        event.accept()

    def event(self, event):
        """Zoom around the cursor on a pinch of the trackpad; other events are handled as usual."""
        if (
            event.type() == QEvent.Type.NativeGesture
            and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture
            and self.state_manager.nodes
        ):
            self.zoom_by(1.0 + event.value(), event.position())
            return True
        return super().event(event)

    def picture(self) -> QPixmap:
        """Return the canvas as it is shown, without the hint on the view: the image to export."""
        self._hint_visible = False
        try:
            return self.grab()
        finally:
            self._hint_visible = True

    def fit_view(self) -> None:
        """Show the whole network again, undoing any zoom and move."""
        self._set_view(1.0, QPointF(0.0, 0.0))

    def zoom_by(self, factor: float, around: QPointF | None = None) -> None:
        """Zoom the view by *factor*, keeping the point *around* (default: the center) where it is.

        @param factor  Above 1 to zoom in, below 1 to zoom out.
        @param around  Fixed point of the zoom, in widget coordinates.
        """
        if around is None:
            around = QPointF(self.width() / 2, self.height() / 2)
        zoom = min(max(self._zoom * factor, self.ZOOM_MIN), self.ZOOM_MAX / self._fit_scale())
        self._set_view(zoom, around - (around - self._pan) * (zoom / self._zoom))

    def _set_view(self, zoom: float, pan: QPointF) -> None:
        """Set the zoom and the move applied on top of the fitted view, keeping the network within reach."""
        keep = self.PAN_KEEP
        if abs(zoom - 1.0) < 1e-9 and abs(pan.x()) < 0.5 and abs(pan.y()) < 0.5:
            zoom, pan = 1.0, QPointF(0.0, 0.0)
        self._zoom = zoom
        self._pan = QPointF(
            min(max(pan.x(), keep - zoom * self.width()), self.width() - keep),
            min(max(pan.y(), keep - zoom * self.height()), self.height() - keep),
        )
        self.update()

    def _view_moved(self) -> bool:
        """Tell whether the user zoomed or moved the fitted view."""
        return self._zoom != 1.0 or not self._pan.isNull()

    def toggle_arrangement(self) -> bool:
        """Switch between the node positions of the trace and an automatic arrangement.

        The arrangement keeps the links between the nodes and replaces their
        positions (see ``layout.arrange``).  Returns the new state.
        """
        self._arranged = not self._arranged
        self.fit_view()
        return self._arranged

    def _layout_frame(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
        """Return what the fitted view works with: room available, room per card, margins."""
        left = self.LEGEND_RESERVE if self._legend_visible else 0
        return (
            (self.width() - left, self.height()),
            (self.NODE_WIDTH + self.NODE_GAP, self.NODE_HEIGHT + self.NODE_GAP),
            (self.LAYOUT_MARGIN_X, self.LAYOUT_MARGIN_Y),
        )

    def _arranged_fractions(self) -> list[tuple[float, float]]:
        """Return the automatic arrangement of the nodes, computed again when the network or the canvas changes.

        The links are the channels of the trace or, in a trace without
        channels, the pairs of nodes that exchange something.
        """
        manager = self.state_manager
        frame = self._layout_frame()
        key = (frame, tuple(manager.nodes), tuple((c.from_node, c.to_node) for c in manager.channels))
        cached = self._arrangement
        if cached is None or cached[0] != key or cached[1] is not manager.events:
            links = {(c.from_node, c.to_node) for c in manager.channels}
            if not links:
                for kind in ("sendQubit", "sendCbit", "sendPacket"):
                    links.update((e.get("from"), e.get("to")) for e in self._events_of(kind))
            cached = (key, manager.events, arrange(list(manager.nodes), links, *frame))
            self._arrangement = cached
        return cached[2]

    def _layout_fractions(self) -> list[tuple[float, float]]:
        """Return the position of every node as a fraction of the layout area."""
        if self._arranged:
            return self._arranged_fractions()
        nodes = self.state_manager.nodes
        fractions = []
        for idx, node in enumerate(nodes.values()):
            if node.has_explicit_position:
                fractions.append((node.x_pct / 100, node.y_pct / 100))
            else:
                angle = (2 * math.pi * idx / len(nodes)) - math.pi / 2
                fractions.append((0.5 + 0.4 * math.cos(angle), 0.5 + 0.4 * math.sin(angle)))
        return fractions

    def _fit_scale(self) -> float:
        """Return the scale of the fitted view: the largest one, at most 1, at which no two node cards overlap.

        The nodes keep their place in the layout area, and the cards are
        drawn smaller until every pair is ``NODE_GAP`` apart, horizontally or
        vertically.  The margins of the layout area shrink with the cards,
        so the room they free is used as well.  The scale is 1 whenever the
        cards are already apart at their natural size: the view is then the
        plain layout.  Nodes at the same position cannot be told apart at
        any scale and are left out; the scale is bounded below by ``FIT_MIN``.
        """
        frame = self._layout_frame()
        fractions = self._layout_fractions()
        key = (frame, tuple(fractions))
        if self._fit is None or self._fit[0] != key:
            self._fit = (key, max(fit_scale(fractions, *frame), self.FIT_MIN))
        return self._fit[1]

    def _view_transform(self) -> QTransform:
        """Return the transform from the coordinates of the network to those of the widget.

        The fitted view scales the network around the left edge of the
        layout area; the zoom and the move set by the user come on top.
        """
        fit = self._fit_scale()
        left = self.LEGEND_RESERVE if self._legend_visible else 0
        scale = fit * self._zoom
        return QTransform(scale, 0, 0, scale, self._zoom * left * (1 - fit) + self._pan.x(), self._pan.y())

    def paintEvent(self, event):
        """Render one frame of the network visualization.

        The content that does not depend on the current time (background,
        channels, node cards, legend) comes from a cached pixmap; the rest --
        the qubits and classical bits at the nodes, the markers, whatever is
        in flight, the entanglement edges -- is drawn on top of it, in the
        layered passes listed in the class docstring.  The work done here
        depends on what is live at the current time, not on the length of
        the trace.  The network is drawn through the view transform, the
        legend and the overlays in widget coordinates.  Caches qubit
        positions in ``_qubit_positions_cache`` for use by the tooltip
        hit-test in ``mouseMoveEvent``.
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.state_manager.nodes:
            painter.fillRect(self.rect(), Theme.BG_DARK)
            self._draw_empty_state(painter)
            return
        node_positions = self._calculate_positions()
        view = self._view_transform()
        painter.drawPixmap(0, 0, self._static_layer(node_positions, view))
        painter.setWorldTransform(view)
        qubits_by_node, cbits_by_node = self._live_by_node()
        qubit_positions = self._get_qubit_positions(node_positions, qubits_by_node)
        for node_label, center in node_positions.items():
            self._draw_node_qubits(painter, center, qubits_by_node.get(node_label, ()))
            self._draw_node_cbits(painter, center, cbits_by_node.get(node_label, ()))
        self._draw_lost_qubits(painter, node_positions)
        self._draw_measured_qubits(painter, node_positions)
        self._draw_inflight_qubits(painter, qubit_positions)
        self._draw_inflight_packets(painter, node_positions)
        self._draw_inflight_cbits(painter, node_positions)
        self._draw_entanglement(painter, qubit_positions)
        painter.resetTransform()
        if self._legend_visible and self._view_moved():
            self._draw_legend(painter)
        self._draw_event_overlay(painter)
        self._draw_view_hint(painter, view.m11())
        self._qubit_positions_cache = qubit_positions
        self._node_positions_cache = node_positions
        self._view = view

    def _static_layer(self, positions: dict[str, QPointF], view: QTransform) -> QPixmap:
        """Return the pixmap of everything that does not change during playback.

        It is painted again only when its inputs change: the size of the
        widget, the color theme, the topology, the legend / label toggles,
        or the view.  The legend is part of it as long as the view is the
        fitted one, in which no node comes under the legend; once the user
        zooms or moves the view, ``paintEvent`` draws the legend last.
        """
        ratio = self.devicePixelRatioF()
        key = (
            self.width(),
            self.height(),
            ratio,
            is_dark(),
            self._legend_visible,
            self._show_node_labels,
            self._zoom,
            self._pan.x(),
            self._pan.y(),
            tuple((label, pos.x(), pos.y()) for label, pos in positions.items()),
            tuple((c.from_node, c.to_node, c.kind) for c in self.state_manager.channels),
        )
        if self._static_pixmap is None or key != self._static_key:
            pixmap = QPixmap(round(self.width() * ratio), round(self.height() * ratio))
            pixmap.setDevicePixelRatio(ratio)
            pixmap.fill(Theme.BG_DARK)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setWorldTransform(view)
            self._draw_channels(painter, positions)
            self._draw_nodes(painter, positions)
            painter.resetTransform()
            if self._legend_visible and not self._view_moved():
                self._draw_legend(painter)
            painter.end()
            self._static_pixmap, self._static_key = pixmap, key
        return self._static_pixmap

    def _live_by_node(self) -> tuple[dict[str | None, list[str]], dict[str | None, list[str]]]:
        """Group the live qubits and classical bits at rest by host node, in creation order."""
        qubits: dict[str | None, list[str]] = {}
        cbits: dict[str | None, list[str]] = {}
        snap = self._snap
        if snap is None:
            return qubits, cbits
        records, inflight = snap.qubits, self.inflight_qubits
        for label in snap.live_qubits:
            if label not in inflight:
                qubits.setdefault(records[label].node, []).append(label)
        records, inflight = snap.cbits, self.inflight_cbits
        for label in snap.live_cbits:
            if label not in inflight:
                cbits.setdefault(records[label].node, []).append(label)
        return qubits, cbits

    def _in_flight(self, event_type: str) -> list[dict]:
        """Return the transfers of *event_type* whose window contains the current time.

        The transfers are sorted by departure once per trace; the ones in
        flight are then found by binary search, instead of testing every
        transfer of the trace at every frame.  File order is preserved.
        """
        events = self._events_of(event_type)
        index = self._transit_index.get(event_type)
        if index is None or index[0] is not events:
            order = sorted(range(len(events)), key=lambda i: events[i].get("t0_ns", 0))
            starts = [events[i].get("t0_ns", 0) for i in order]
            longest = max((events[i].get("t1_ns", 0) - events[i].get("t0_ns", 0) for i in order), default=0)
            index = (events, order, starts, longest)
            self._transit_index[event_type] = index
        _, order, starts, longest = index
        t = self.current_time
        lo = bisect.bisect_left(starts, t - longest)
        hi = bisect.bisect_right(starts, t)
        active = [i for i in order[lo:hi] if events[i].get("t0_ns", 0) <= t < events[i].get("t1_ns", 0)]
        active.sort()
        return [events[i] for i in active]

    def _draw_empty_state(self, painter: QPainter):
        painter.setPen(QPen(Theme.TEXT_MUTED))
        painter.setFont(QFont(ui_font_family(), 14))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Load a simulation file to begin")

    def _calculate_positions(self) -> dict[str, QPointF]:
        """Compute the center coordinates of each node, in the coordinates of the network.

        Nodes with explicit (x, y) percentages from ``createNode`` events
        are placed using those percentages relative to the layout area.
        All other nodes are arranged on a circle centered on the widget.

        When the legend is visible, the layout area is inset from the left by
        ``LEGEND_RESERVE`` so that nodes never render underneath the legend panel.

        The layout is computed for a canvas as large as the widget divided
        by the scale of the fitted view, which the view transform brings
        back to the size of the widget.  At scale 1 the two coincide.

        @returns  ``{node_label: QPointF}`` for every node in
                  ``state_manager.nodes``.
        """
        positions: dict[str, QPointF] = {}
        nodes = list(self.state_manager.nodes.items())
        if not nodes:
            return positions
        left_reserve = self.LEGEND_RESERVE if self._legend_visible else 0
        scale = self._fit_scale()
        canvas_width = left_reserve + (self.width() - left_reserve) / scale
        canvas_height = self.height() / scale
        width = canvas_width - 2 * self.LAYOUT_MARGIN_X - left_reserve
        height = canvas_height - 2 * self.LAYOUT_MARGIN_Y
        num_nodes = len(nodes)
        arranged = self._arranged_fractions() if self._arranged else None
        for idx, (label, node) in enumerate(nodes):
            if arranged is not None:
                x = self.LAYOUT_MARGIN_X + left_reserve + width * arranged[idx][0]
                y = self.LAYOUT_MARGIN_Y + height * arranged[idx][1]
            elif node.has_explicit_position:
                x = self.LAYOUT_MARGIN_X + left_reserve + width * (node.x_pct / 100)
                y = self.LAYOUT_MARGIN_Y + height * (node.y_pct / 100)
            else:
                angle = (2 * math.pi * idx / num_nodes) - math.pi / 2
                x = canvas_width / 2 + left_reserve / 2 + (width / 2.5) * math.cos(angle)
                y = canvas_height / 2 + (height / 2.5) * math.sin(angle)
            positions[label] = QPointF(x, y)
        return positions

    def _draw_channels(self, painter: QPainter, positions: dict[str, QPointF]):
        """Render quantum and classical channel lines with perpendicular lane offset.

        Node pairs that share both a quantum and a classical channel receive
        parallel lanes offset perpendicularly so neither line obscures the other.
        Duplicate channel definitions are de-duplicated at load time, so any that
        slip through here are silently discarded.

        @param painter    Active ``QPainter`` for the canvas widget.
        @param positions  Mapping of node label to widget-space center point.
        """
        channel_pairs: dict[tuple, dict] = {}
        for channel in self.state_manager.channels:
            if channel.from_node not in positions or channel.to_node not in positions:
                continue
            pair = tuple(sorted([channel.from_node, channel.to_node]))
            if pair not in channel_pairs:
                channel_pairs[pair] = {"quantum": None, "classical": None}
            if channel_pairs[pair].get(channel.kind) is not None:
                continue  # already de-duplicated at load time
            channel_pairs[pair][channel.kind] = channel

        for (node1, node2), channels in channel_pairs.items():
            start = positions[node1]
            end = positions[node2]
            dx = end.x() - start.x()
            dy = end.y() - start.y()
            length = math.sqrt(dx * dx + dy * dy) or 1
            perp_x = -dy / length
            perp_y = dx / length

            if channels["quantum"]:
                q_start = QPointF(
                    start.x() + perp_x * self.CHANNEL_WIDTH / 2, start.y() + perp_y * self.CHANNEL_WIDTH / 2
                )
                q_end = QPointF(
                    end.x() + perp_x * self.CHANNEL_WIDTH / 2, end.y() + perp_y * self.CHANNEL_WIDTH / 2
                )
                pen = QPen(Theme.QUANTUM_CHANNEL, self.CHANNEL_WIDTH)
                pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                painter.setPen(pen)
                painter.drawLine(q_start, q_end)

            if channels["classical"]:
                c_start = QPointF(
                    start.x() - perp_x * self.CHANNEL_WIDTH / 2, start.y() - perp_y * self.CHANNEL_WIDTH / 2
                )
                c_end = QPointF(
                    end.x() - perp_x * self.CHANNEL_WIDTH / 2, end.y() - perp_y * self.CHANNEL_WIDTH / 2
                )
                pen = QPen(Theme.CLASSICAL_CHANNEL, self.CHANNEL_WIDTH)
                pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                painter.setPen(pen)
                painter.drawLine(c_start, c_end)

    def _draw_entanglement(self, painter: QPainter, qubit_positions: dict[str, QPointF]):
        """Draw entanglement edges between qubit circles.

        Each edge of the snapshot's ``ent_graph`` that connects two qubits
        with known screen positions is rendered as a colored line.  Qubits
        in ``removed_qubits`` are excluded to avoid artifacts from stale
        edges that have not yet been cleaned up by a ``removeQubit`` event.

        @param painter         Active ``QPainter`` in the correct state.
        @param qubit_positions Screen positions returned by
                               ``_get_qubit_positions()``.
        """
        pen = QPen(Theme.ENTANGLEMENT, 2.5)
        pen.setStyle(Qt.PenStyle.SolidLine)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setOpacity(0.85)

        drawn = set()
        ent_graph = self._snap.ent_graph if self._snap else {}
        for qubit1, neighbors in ent_graph.items():
            if qubit1 in self.removed_qubits or qubit1 not in qubit_positions:
                continue

            for qubit2 in neighbors:
                if qubit2 in self.removed_qubits or qubit2 not in qubit_positions:
                    continue

                pair = tuple(sorted([qubit1, qubit2]))
                if pair in drawn:
                    continue
                drawn.add(pair)
                painter.drawLine(qubit_positions[qubit1], qubit_positions[qubit2])
        painter.setOpacity(1.0)

    def _marker_positions(self, center_x: float, y: float, num: int) -> list[QPointF]:
        spacing = min(18, (self.NODE_WIDTH - 30) / max(num, 1))
        start_x = center_x - (num - 1) * spacing / 2
        return [QPointF(start_x + i * spacing, y) for i in range(num)]

    def _paint_markers(self, painter: QPainter, kind: int, points: list[QPointF]) -> None:
        """Paint one marker per point: crossed circles (kind 0, lost) or ticked circles (kind 1, measured)."""
        color = Theme.QUBIT_MEASURED if kind else Theme.QUBIT_LOST
        fill = QColor(color)
        fill.setAlpha(200)
        mark_pen = QPen(QColor(color).darker(120 if kind else 140), 1.5)
        r = self.QUBIT_RADIUS - 2
        d = r * 0.55
        for pos in points:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(fill))
            painter.drawEllipse(pos, r, r)
            painter.setPen(mark_pen)
            if kind:
                painter.drawLine(
                    QPointF(pos.x() - r * 0.45, pos.y()), QPointF(pos.x() - r * 0.1, pos.y() + r * 0.45)
                )
                painter.drawLine(
                    QPointF(pos.x() - r * 0.1, pos.y() + r * 0.45), QPointF(pos.x() + r * 0.5, pos.y() - r * 0.4)
                )
            else:
                painter.drawLine(QPointF(pos.x() - d, pos.y() - d), QPointF(pos.x() + d, pos.y() + d))
                painter.drawLine(QPointF(pos.x() + d, pos.y() - d), QPointF(pos.x() - d, pos.y() + d))

    def _full_marker_row(self, kind: int, scale: float) -> QPixmap:
        """Return the picture of a full row of ``MARKER_CAP`` markers, painted once per kind, theme and scale."""
        ratio = self.devicePixelRatioF()
        key = (kind, is_dark(), ratio, scale)
        sprite = self._marker_sprites.get(key)
        if sprite is None:
            if len(self._marker_sprites) >= 8:
                self._marker_sprites.clear()
            height = 2 * (self.QUBIT_RADIUS - 2) + 4
            sprite = QPixmap(max(1, round(self.NODE_WIDTH * scale * ratio)), max(1, round(height * scale * ratio)))
            sprite.setDevicePixelRatio(ratio)
            sprite.fill(Qt.GlobalColor.transparent)
            painter = QPainter(sprite)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.scale(scale, scale)
            self._paint_markers(
                painter, kind, self._marker_positions(self.NODE_WIDTH / 2, height / 2, self.MARKER_CAP)
            )
            painter.end()
            self._marker_sprites[key] = sprite
        return sprite

    def _draw_markers(self, painter: QPainter, positions: dict[str, QPointF], counts, kind: int) -> None:
        """Render the markers of one kind below every node that has some.

        A node shows one marker per qubit up to ``MARKER_CAP``, as many as
        the row can show apart.  Beyond that the row is full: it is drawn
        from a picture painted once, and the number is written next to it.
        A long trace therefore does not pile up thousands of overlapping
        markers under a node, nor spend the frame drawing them.

        @param counts  Number of qubits per node (node -> count).
        @param kind    0 for the lost qubits, 1 for the measured ones, one row below.
        """
        if not counts:
            return
        r = self.QUBIT_RADIUS - 2
        row_height = r * 2 + 4
        for node_label, count in counts.items():
            center = positions.get(node_label)
            if center is None:
                continue
            y = center.y() + self.NODE_HEIGHT / 2 + r + 6 + kind * row_height
            if count < self.MARKER_CAP:
                self._paint_markers(painter, kind, self._marker_positions(center.x(), y, count))
                continue
            view = painter.worldTransform()
            corner = view.map(QPointF(center.x() - self.NODE_WIDTH / 2, y - row_height / 2))
            painter.setWorldMatrixEnabled(False)
            painter.drawPixmap(
                QPointF(round(corner.x()), round(corner.y())), self._full_marker_row(kind, view.m11())
            )
            painter.setWorldMatrixEnabled(True)
            if count > self.MARKER_CAP:
                painter.setPen(QPen(Theme.TEXT_SECONDARY))
                painter.setFont(QFont(ui_font_family(), 8))
                painter.drawText(QPointF(center.x() + self.NODE_WIDTH / 2 - 8, y + 4), f"\u00d7{count}")

    def _draw_lost_qubits(self, painter: QPainter, positions: dict[str, QPointF]):
        """Render the lost qubits as crossed circles below the node that last hosted them."""
        self._draw_markers(painter, positions, self._snap.lost_per_node if self._snap else {}, 0)

    def _draw_measured_qubits(self, painter: QPainter, positions: dict[str, QPointF]):
        """Render the measured qubits as gray circles below their node.

        Drawn whether or not a ``removeQubit`` event also fired, so a measurement
        always leaves a marker distinct from the lost-qubit cross.

        @param painter    Active ``QPainter``.
        @param positions  Node screen positions from ``_calculate_positions()``.
        """
        self._draw_markers(painter, positions, self._snap.measured_per_node if self._snap else {}, 1)

    @staticmethod
    def _draw_soft_shadow(painter: QPainter, rect: QRectF, radius: float):
        """Draw a soft drop shadow beneath a rounded-rect card."""
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        layers = 8
        for i in range(layers):
            frac = (i + 1) / layers
            spread = 7.0 * (1.0 - frac)
            painter.setBrush(QColor(15, 23, 42, int(9 * frac)))
            shadow = QRectF(
                rect.left() - spread,
                rect.top() - spread + 2.5,
                rect.width() + 2 * spread,
                rect.height() + 2 * spread,
            )
            painter.drawRoundedRect(shadow, radius + spread, radius + spread)
        painter.restore()

    def _draw_nodes(self, painter: QPainter, positions: dict[str, QPointF]):
        """Render each network node as a rounded card.

        Part of the static layer: the qubits and classical bits of the node
        are drawn on top of it at every frame, by ``_draw_node_qubits`` and
        ``_draw_node_cbits``.  Node labels are elided to fit the node width
        when ``_show_node_labels`` is set.

        @param painter    Active ``QPainter`` for the canvas widget.
        @param positions  Mapping of node label to widget-space center point.
        """
        radius = 12
        for label, pos in positions.items():
            rect = QRectF(
                pos.x() - self.NODE_WIDTH / 2, pos.y() - self.NODE_HEIGHT / 2, self.NODE_WIDTH, self.NODE_HEIGHT
            )
            self._draw_soft_shadow(painter, rect, radius)
            painter.setPen(QPen(Theme.BORDER, 1.0))
            painter.setBrush(QBrush(Theme.BG_MEDIUM))
            painter.drawRoundedRect(rect, radius, radius)
            if self._show_node_labels:
                painter.setPen(QPen(QColor(Theme.NODE_TEXT)))
                painter.setFont(QFont(ui_font_family(), 11, QFont.Weight.Medium))
                fm = QFontMetrics(painter.font())
                elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, int(self.NODE_WIDTH - 12))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, elided)

    def _get_node_qubit_positions(self, center: QPointF, qubits: list[str]) -> dict[str, QPointF]:
        """Return screen positions for the live qubits at rest at a node, given in creation order."""
        if not qubits:
            return {}
        num_qubits = len(qubits)
        spacing = min(18, (self.NODE_WIDTH - 30) / max(num_qubits, 1))
        start_x = center.x() - (num_qubits - 1) * spacing / 2
        y = center.y() + self.NODE_HEIGHT / 2 - 16
        return {qubit_label: QPointF(start_x + index * spacing, y) for index, qubit_label in enumerate(qubits)}

    def _get_node_cbit_positions(self, center: QPointF, cbits: list[str]) -> dict[str, QPointF]:
        """Return screen positions for the classical bits at rest at a node, given in creation order."""
        if not cbits:
            return {}
        num_cbits = len(cbits)
        spacing = min(16, (self.NODE_WIDTH - 30) / max(num_cbits, 1))
        start_x = center.x() - (num_cbits - 1) * spacing / 2
        # Classical bits appear one row below the qubit row
        y = center.y() + self.NODE_HEIGHT / 2 - 4
        return {cbit_label: QPointF(start_x + index * spacing, y) for index, cbit_label in enumerate(cbits)}

    def _draw_node_cbits(self, painter: QPainter, center: QPointF, cbits: list[str]):
        """Render the classical bits stored at the node centered on *center* as small squares."""
        cbit_positions = self._get_node_cbit_positions(center, cbits)
        if not cbit_positions:
            return
        half = 5  # half-side of the classical-bit square
        color = QColor(Theme.CBIT)
        for pos in cbit_positions.values():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(15, 23, 42, 40))
            painter.drawRoundedRect(QRectF(pos.x() - half, pos.y() - half + 1.0, half * 2, half * 2), 2, 2)
            painter.setPen(QPen(color.darker(118), 1.0))
            painter.setBrush(QBrush(color))
            painter.drawRoundedRect(QRectF(pos.x() - half, pos.y() - half, half * 2, half * 2), 2, 2)

    def _draw_node_qubits(self, painter: QPainter, center: QPointF, qubits: list[str]):
        """Render the qubits stored at the node centered on *center* as small circles."""
        qubit_positions = self._get_node_qubit_positions(center, qubits)
        if not qubit_positions:
            return
        for qubit_label, pos in qubit_positions.items():
            color = Theme.QUBIT_ENTANGLED if qubit_label in self.entangled_qubits else Theme.QUBIT_PRODUCT
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(15, 23, 42, 45))
            painter.drawEllipse(QPointF(pos.x(), pos.y() + 1.0), self.QUBIT_RADIUS, self.QUBIT_RADIUS)
            painter.setPen(QPen(QColor(color).darker(115), 1.0))
            painter.setBrush(QBrush(color))
            painter.drawEllipse(pos, self.QUBIT_RADIUS, self.QUBIT_RADIUS)
            if qubit_label in self.gate_qubits:
                gate_pen = QPen(QColor(Theme.HALO_GATE), 1.5, Qt.PenStyle.DashLine)
                painter.setPen(gate_pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pos, self.QUBIT_RADIUS + 4, self.QUBIT_RADIUS + 4)
            elif qubit_label in self.measuring_qubits:
                painter.setPen(QPen(QColor(Theme.HALO_MEASURE), 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pos, self.QUBIT_RADIUS + 4, self.QUBIT_RADIUS + 4)
            elif qubit_label in self.graph_measuring_qubits:
                gm_color = QColor(Theme.HALO_GRAPH_MEASURE)
                painter.setPen(QPen(gm_color, 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pos, self.QUBIT_RADIUS + 4, self.QUBIT_RADIUS + 4)
                painter.drawEllipse(pos, self.QUBIT_RADIUS + 8, self.QUBIT_RADIUS + 8)

    def _draw_inflight_cbits(self, painter: QPainter, positions: dict[str, QPointF]):
        """Animate in-flight cbits as classical packet diamonds."""
        for event in self._in_flight("sendCbit"):
            t0 = event.get("t0_ns", 0)
            t1 = event.get("t1_ns", 0)
            from_node = event.get("from")
            to_node = event.get("to")
            if from_node not in positions or to_node not in positions:
                continue
            progress = (self.current_time - t0) / (t1 - t0) if t1 > t0 else 0
            start = positions[from_node]
            end = positions[to_node]
            dx = end.x() - start.x()
            dy = end.y() - start.y()
            length = math.sqrt(dx * dx + dy * dy) or 1
            perp_x = -dy / length
            perp_y = dx / length
            # Travel on the classical channel lane (same side as sendPacket)
            if sorted([from_node, to_node])[0] == from_node:
                lane_x, lane_y = -perp_x * 3, -perp_y * 3
            else:
                lane_x, lane_y = perp_x * 3, perp_y * 3
            x = start.x() + dx * progress + lane_x
            y = start.y() + dy * progress + lane_y
            painter.setPen(QPen(QColor(Theme.BG_MEDIUM), 1.5))
            painter.setBrush(QBrush(QColor(Theme.PACKET_CLASSICAL)))
            painter.drawPath(_diamond_path(x, y, 7))

    def _get_qubit_positions(
        self, positions: dict[str, QPointF], qubits_by_node: dict[str | None, list[str]]
    ) -> dict[str, QPointF]:
        """Return screen positions for all live qubits, including in-flight ones."""
        qubit_positions = {}
        for node_label, center in positions.items():
            qubit_positions.update(self._get_node_qubit_positions(center, qubits_by_node.get(node_label, ())))

        for event in self._in_flight("sendQubit"):
            t0 = event.get("t0_ns", 0)
            t1 = event.get("t1_ns", 0)
            qubit_label = event.get("bit")
            from_node = event.get("from")
            to_node = event.get("to")
            if from_node not in positions or to_node not in positions:
                continue
            progress = (self.current_time - t0) / (t1 - t0) if t1 > t0 else 0
            start = positions[from_node]
            end = positions[to_node]
            dx = end.x() - start.x()
            dy = end.y() - start.y()
            length = math.sqrt(dx * dx + dy * dy) or 1
            perp_x = -dy / length
            perp_y = dx / length
            # Alphabetical node order determines which lane (side of the channel
            # line) the qubit occupies, ensuring stable positioning each frame.
            if sorted([from_node, to_node])[0] == from_node:
                lane_x, lane_y = perp_x * 3, perp_y * 3
            else:
                lane_x, lane_y = -perp_x * 3, -perp_y * 3
            qubit_positions[qubit_label] = QPointF(
                start.x() + dx * progress + lane_x, start.y() + dy * progress + lane_y
            )
        return qubit_positions

    def _draw_inflight_qubits(self, painter: QPainter, qubit_positions: dict[str, QPointF]):
        """Render in-flight qubits as filled circles on the channel lane.

        Only qubits currently in ``inflight_qubits`` are drawn.  Their
        color is determined by the qubit's semantic state (product vs.
        entangled) as defined by the active color palette.

        The qubits are drawn in label order, so that overlapping ones are
        stacked the same way at every run.

        @param painter         Active ``QPainter``.
        @param qubit_positions Screen positions returned by
                               ``_get_qubit_positions()``, which places every
                               in-flight qubit on its channel lane.
        """
        for qubit_label in sorted(self.inflight_qubits):
            pos = qubit_positions.get(qubit_label)
            if pos is None:
                continue
            color = Theme.QUBIT_ENTANGLED if qubit_label in self.entangled_qubits else Theme.QUBIT_PRODUCT
            painter.setPen(QPen(QColor(Theme.BG_MEDIUM), 2))
            painter.setBrush(QBrush(color))
            painter.drawEllipse(pos, self.QUBIT_RADIUS, self.QUBIT_RADIUS)

    def _draw_inflight_packets(self, painter: QPainter, positions: dict[str, QPointF]):
        """Render classical network packets in flight between nodes.

        Iterates ``sendPacket`` events and draws a diamond marker at the
        proportional position along the source-to-destination vector for any
        packet whose transit window ``[t0_ns, t1_ns)`` contains the current
        simulation time.

        @param painter    Active ``QPainter`` for the canvas widget.
        @param positions  Mapping of node label to widget-space center point.
        """
        for event in self._in_flight("sendPacket"):
            t0 = event.get("t0_ns", 0)
            t1 = event.get("t1_ns", 0)
            from_node = event.get("from")
            to_node = event.get("to")
            label = event.get("label", "")
            if from_node not in positions or to_node not in positions:
                continue
            progress = (self.current_time - t0) / (t1 - t0) if t1 > t0 else 0
            start = positions[from_node]
            end = positions[to_node]
            dx = end.x() - start.x()
            dy = end.y() - start.y()
            length = math.sqrt(dx * dx + dy * dy) or 1
            perp_x = -dy / length
            perp_y = dx / length
            # Packets travel on the opposite lane from qubits (classical
            # channel side). Alphabetical node order determines which side.
            if sorted([from_node, to_node])[0] == from_node:
                lane_x, lane_y = -perp_x * 3, -perp_y * 3
            else:
                lane_x, lane_y = perp_x * 3, perp_y * 3
            x = start.x() + dx * progress + lane_x
            y = start.y() + dy * progress + lane_y
            color = {"tcp": Theme.PACKET_TCP, "udp": Theme.PACKET_UDP}.get(
                event.get("protocol", "").lower(), Theme.PACKET_CLASSICAL
            )
            size = 7
            painter.setPen(QPen(QColor(Theme.BG_MEDIUM), 1.5))
            painter.setBrush(QBrush(color))
            painter.drawPath(_diamond_path(x, y, size))
            if label:
                short_label = label[:18] + ("…" if len(label) > 18 else "")
                painter.setPen(QPen(Theme.TEXT_SECONDARY))
                painter.setFont(QFont(ui_font_family(), 8))
                painter.drawText(QPointF(x + size + 4, y + 4), short_label)

    def toggle_legend(self) -> bool:
        """Toggle legend visibility and repaint.  Returns the new visible state."""
        self._legend_visible = not self._legend_visible
        self.update()
        return self._legend_visible

    def toggle_node_labels(self) -> bool:
        """Toggle node label visibility and repaint.  Returns the new visible state."""
        self._show_node_labels = not self._show_node_labels
        self.update()
        return self._show_node_labels

    def _draw_legend(self, painter: QPainter):
        """Render a grouped color-legend card in the bottom-left corner.

        Entries are organized into categories separated by hairline spacing.
        Each row pairs a graphical icon with a text label; the icon style
        matches what is rendered on the canvas so the legend stays consistent.
        """
        ROW_H = 22
        GROUP_GAP = 9
        ICON_R = 6.5
        HALO_R = 10.0
        ICON_CX = 17
        TEXT_X = ICON_CX + HALO_R + 9
        FONT_SIZE = 10

        groups = [
            [
                ("channel", Theme.QUANTUM_CHANNEL, self.CHANNEL_WIDTH, "Quantum channel"),
                ("channel", Theme.CLASSICAL_CHANNEL, self.CHANNEL_WIDTH, "Classical channel"),
                ("link", Theme.ENTANGLEMENT, 2.5, "Entanglement link"),
            ],
            [
                ("qubit", Theme.QUBIT_PRODUCT, 0, "Qubit (product state)"),
                ("qubit", Theme.QUBIT_ENTANGLED, 0, "Qubit (entangled)"),
                ("cbit", Theme.CBIT, 0, "Classical bit"),
                ("lost", Theme.QUBIT_LOST, 0, "Lost qubit"),
                ("measured", Theme.QUBIT_MEASURED, 0, "Measured qubit"),
            ],
            [
                ("halo_gate", Theme.HALO_GATE, 0, "Gate (processing)"),
                ("halo_measure", Theme.HALO_MEASURE, 0, "Measuring"),
                ("halo_graph", Theme.HALO_GRAPH_MEASURE, 0, "Graph-measuring"),
            ],
            [
                ("packet", Theme.PACKET_CLASSICAL, 0, "Classical packet"),
                ("packet", Theme.PACKET_TCP, 0, "TCP packet"),
                ("packet", Theme.PACKET_UDP, 0, "UDP packet"),
            ],
        ]
        entries = [entry for group in groups for entry in group]

        HEADER_H = 30
        pad = 10
        _fm = QFontMetrics(QFont(ui_font_family(), FONT_SIZE))
        hdr_font = QFont(ui_font_family(), FONT_SIZE - 1)
        hdr_font.setWeight(QFont.Weight.DemiBold)
        hdr_font.setCapitalization(QFont.Capitalization.AllUppercase)
        hdr_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.2)
        _fm_hdr = QFontMetrics(hdr_font)
        panel_w = max(
            TEXT_X + max(_fm.horizontalAdvance(text) for *_, text in entries) + 16,
            _fm_hdr.horizontalAdvance("LEGEND") + pad * 2 + 4,
        )
        panel_h = HEADER_H + len(entries) * ROW_H + (len(groups) - 1) * GROUP_GAP + pad
        if panel_h + 18 > self.height() or panel_w + 18 > self.width():
            return
        panel_x = 10
        panel_y = self.height() - panel_h - 10
        card = QRectF(panel_x, panel_y, panel_w, panel_h)
        self._draw_soft_shadow(painter, card, 12)
        bg = QColor(Theme.BG_MEDIUM)
        bg.setAlpha(245)
        painter.setPen(QPen(QColor(Theme.BORDER), 1))
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(card, 12, 12)

        painter.setFont(hdr_font)
        painter.setPen(QPen(QColor(Theme.TEXT_MUTED)))
        hdr_y = panel_y + (HEADER_H - _fm_hdr.height()) / 2 + _fm_hdr.ascent()
        painter.drawText(QPointF(panel_x + pad + 2, hdr_y), "Legend")

        painter.setFont(QFont(ui_font_family(), FONT_SIZE))
        cy = panel_y + HEADER_H + ROW_H * 0.5
        for gi, group in enumerate(groups):
            if gi > 0:
                cy += GROUP_GAP
            for kind, color, line_w, text in group:
                c = QColor(color)
                cx_ = panel_x + ICON_CX
                if kind in ("channel", "link"):
                    pen = QPen(c, min(line_w, 3.0))
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawLine(QPointF(panel_x + 6, cy), QPointF(panel_x + TEXT_X - 9, cy))
                elif kind == "qubit":
                    painter.setPen(QPen(QColor(c).darker(115), 1.0))
                    painter.setBrush(QBrush(c))
                    painter.drawEllipse(QPointF(cx_, cy), ICON_R, ICON_R)
                elif kind == "cbit":
                    half = ICON_R * 0.85
                    painter.setPen(QPen(QColor(c).darker(118), 1.0))
                    painter.setBrush(QBrush(c))
                    painter.drawRoundedRect(QRectF(cx_ - half, cy - half, half * 2, half * 2), 2, 2)
                elif kind == "lost":
                    fill = QColor(c)
                    fill.setAlpha(200)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(fill))
                    painter.drawEllipse(QPointF(cx_, cy), ICON_R, ICON_R)
                    d = ICON_R * 0.55
                    painter.setPen(QPen(QColor(c).darker(140), 2.0))
                    painter.drawLine(QPointF(cx_ - d, cy - d), QPointF(cx_ + d, cy + d))
                    painter.drawLine(QPointF(cx_ + d, cy - d), QPointF(cx_ - d, cy + d))
                elif kind == "measured":
                    fill = QColor(c)
                    fill.setAlpha(200)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(fill))
                    painter.drawEllipse(QPointF(cx_, cy), ICON_R, ICON_R)
                    r = ICON_R
                    painter.setPen(QPen(QColor(c).darker(120), 2.0))
                    painter.drawLine(QPointF(cx_ - r * 0.45, cy), QPointF(cx_ - r * 0.1, cy + r * 0.45))
                    painter.drawLine(QPointF(cx_ - r * 0.1, cy + r * 0.45), QPointF(cx_ + r * 0.5, cy - r * 0.4))
                elif kind == "halo_gate":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(QColor(Theme.QUBIT_PRODUCT)))
                    painter.drawEllipse(QPointF(cx_, cy), ICON_R, ICON_R)
                    painter.setPen(QPen(QColor(c), 1.5, Qt.PenStyle.DashLine))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawEllipse(QPointF(cx_, cy), HALO_R, HALO_R)
                elif kind == "halo_measure":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(QColor(Theme.QUBIT_PRODUCT)))
                    painter.drawEllipse(QPointF(cx_, cy), ICON_R, ICON_R)
                    painter.setPen(QPen(QColor(c), 1.5))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawEllipse(QPointF(cx_, cy), HALO_R, HALO_R)
                elif kind == "halo_graph":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QBrush(QColor(Theme.QUBIT_PRODUCT)))
                    painter.drawEllipse(QPointF(cx_, cy), ICON_R, ICON_R)
                    painter.setPen(QPen(QColor(c), 1.5))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawEllipse(QPointF(cx_, cy), HALO_R - 2, HALO_R - 2)
                    painter.drawEllipse(QPointF(cx_, cy), HALO_R + 1, HALO_R + 1)
                elif kind == "packet":
                    s = ICON_R
                    diamond = QPainterPath()
                    diamond.moveTo(cx_, cy - s)
                    diamond.lineTo(cx_ + s, cy)
                    diamond.lineTo(cx_, cy + s)
                    diamond.lineTo(cx_ - s, cy)
                    diamond.closeSubpath()
                    painter.setPen(QPen(QColor(c).darker(118), 1.0))
                    painter.setBrush(QBrush(c))
                    painter.drawPath(diamond)
                painter.setPen(QPen(Theme.TEXT_SECONDARY))
                painter.drawText(
                    QRectF(panel_x + TEXT_X, cy - ROW_H / 2, panel_w - TEXT_X - 6, ROW_H),
                    Qt.AlignmentFlag.AlignVCenter,
                    text,
                )
                cy += ROW_H

    def _draw_event_overlay(self, painter: QPainter):
        """Draw traceText events for the current timestamp in the bottom-right corner.

        Renders a semi-transparent panel listing every ``traceText`` event
        whose timestamp exactly matches the current slider position.  At most
        five events are shown; a "… +N more" line is appended when there are
        additional events.
        """
        log = self.state_manager.log_events
        hi = self.state_manager.log_count_at(self.current_time)
        lo = self.state_manager.log_count_at(self.current_time - 1)
        current_events = log[lo:hi]
        if not current_events:
            return

        MAX_BODY = 5
        font_hdr = QFont(ui_font_family(), 11)
        font_hdr.setWeight(QFont.Weight.Bold)
        font_body = QFont("Courier New", 11)
        fm_h = QFontMetrics(font_hdr)
        fm_b = QFontMetrics(font_body)
        line_h = fm_b.height() + 3

        t_us = self.current_time / 1000
        header = f"@ {t_us:.3f} \u03bcs"

        body_lines: list[str] = []
        for ev in current_events[:MAX_BODY]:
            node = ev.get("node", "")
            text = ev.get("text", "")
            body_lines.append(f"[{node}] {text}" if node else text)
        extra = len(current_events) - MAX_BODY
        if extra > 0:
            body_lines.append(f"\u2026 +{extra} more")

        PAD_X, PAD_Y = 12, 8
        all_widths = [fm_h.horizontalAdvance(header)] + [fm_b.horizontalAdvance(ln) for ln in body_lines]
        panel_w = max(all_widths) + PAD_X * 2
        panel_h = PAD_Y + fm_h.height() + len(body_lines) * line_h + PAD_Y

        margin = 12
        px = self.width() - panel_w - margin
        py = self.height() - panel_h - margin

        painter.save()
        bg = QColor(Theme.BG_MEDIUM)
        bg.setAlpha(220)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(QColor(Theme.BORDER), 1))
        painter.drawRoundedRect(px, py, panel_w, panel_h, 6, 6)

        painter.setFont(font_hdr)
        painter.setPen(QPen(QColor(Theme.PRIMARY)))
        painter.drawText(px + PAD_X, py + PAD_Y + fm_h.ascent(), header)

        painter.setFont(font_body)
        painter.setPen(QPen(QColor(Theme.TEXT_PRIMARY)))
        y0 = py + PAD_Y + fm_h.height() + 2
        for i, line in enumerate(body_lines):
            painter.drawText(px + PAD_X, y0 + i * line_h + fm_b.ascent(), line)

        painter.restore()

    def _draw_view_hint(self, painter: QPainter, scale: float):
        """Write the scale of the network and how to change it, in the top-right corner.

        Nothing is written while the network is shown at its natural size
        in the fitted view.
        """
        if not self._hint_visible or (scale == 1.0 and not self._view_moved()):
            return
        text = f"{round(scale * 100)}%   scroll: zoom   drag: move   double-click: fit"
        font = QFont(ui_font_family(), 9)
        metrics = QFontMetrics(font)
        panel = QRectF(0, 8, metrics.horizontalAdvance(text) + 16, metrics.height() + 6)
        panel.moveRight(self.width() - 10)
        bg = QColor(Theme.BG_MEDIUM)
        bg.setAlpha(220)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(panel, 6, 6)
        painter.setPen(QPen(Theme.TEXT_MUTED))
        painter.setFont(font)
        painter.drawText(panel, Qt.AlignmentFlag.AlignCenter, text)

    def apply_theme(self):
        """Repaint the canvas with the currently active color palette.

        Call after ``toggle_dark()`` to reflect palette changes.
        """
        self._static_pixmap = None
        self._marker_sprites.clear()
        self.update()


__all__ = ["NetworkCanvas"]
