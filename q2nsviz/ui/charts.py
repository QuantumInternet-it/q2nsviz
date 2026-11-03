# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

import bisect
import logging
import math

from .theme import is_dark

try:
    import matplotlib

    matplotlib.use("QtAgg")
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FixedLocator

    MATPLOTLIB_AVAILABLE = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False
    logging.getLogger(__name__).warning("matplotlib not available, the chart tab is disabled")


if MATPLOTLIB_AVAILABLE:

    def _expand_series(
        times: list[int], values: list[float], operation_windows: set[tuple[int, int]]
    ) -> tuple[list[int], list[float]]:
        """Convert keyframe arrays into a step-function suitable for plotting.

        Interior points that fall inside an operation window are left as-is so
        that the linear ramp inserted by ``_rebuild_series`` is preserved.
        All other value changes produce a duplicate x-point at the next
        timestamp (step function).

        ``reach[k]`` is the furthest end among the windows that start at or
        before the k-th window start.

        @param times             Keyframe timestamps in nanoseconds.
        @param values            Series value at each keyframe.
        @param operation_windows Set of ``(t_start_ns, t_end_ns)`` operation duration
                                 windows (entangle / measure / graphMeasure).
        @returns                 Tuple of ``(xs, ys)`` lists ready for plotting.
        """
        starts = sorted(operation_windows)
        start_times = [t0 for t0, _ in starts]
        reach: list[int] = []
        furthest = -1
        for _, t1 in starts:
            furthest = max(furthest, t1)
            reach.append(furthest)

        xs: list[int] = []
        ys: list[float] = []
        last = len(times) - 1
        for i in range(len(times)):
            xs.append(times[i])
            ys.append(values[i])
            if i < last and values[i] != values[i + 1]:
                k = bisect.bisect_right(start_times, times[i])
                in_window = k > 0 and reach[k - 1] >= times[i + 1]
                if not in_window:
                    xs.append(times[i + 1])
                    ys.append(values[i])
        return xs, ys

    def _thin_out(xs: list[float], ys: list[float], columns: int = 2000) -> tuple[list[float], list[float]]:
        """Reduce a long polyline to what a plot of at most *columns* pixels can show.

        The x range is cut into *columns* equal slices; of the points of a
        slice only the first, the lowest, the highest and the last are kept,
        in their order.  A slice is narrower than a pixel of any plot drawn
        here (on screen or exported), so the picture is the same, while the
        path handed to the renderer no longer grows with the trace.  Short
        series are returned as they are.
        """
        if len(xs) <= 4 * columns:
            return xs, ys
        x0, span = xs[0], (xs[-1] - xs[0]) or 1.0
        out_x: list[float] = []
        out_y: list[float] = []
        start = 0
        n = len(xs)
        while start < n:
            column = int((xs[start] - x0) / span * columns)
            end = start + 1
            while end < n and int((xs[end] - x0) / span * columns) == column:
                end += 1
            lo = min(range(start, end), key=ys.__getitem__)
            hi = max(range(start, end), key=ys.__getitem__)
            for i in sorted({start, lo, hi, end - 1}):
                out_x.append(xs[i])
                out_y.append(ys[i])
            start = end
        return out_x, out_y

    _DENSE_POINTS = 1500
    _BAND_COLUMNS = 300

    def _band(xs: list[float], ys: list[float], columns: int = _BAND_COLUMNS):
        """Summarize a polyline too dense to be read as a line: lowest, highest and mean value per slice of x.

        The x range is cut into *columns* equal slices.  The mean of a slice
        is the area under the polyline over the slice divided by its width,
        so a value counts for as long as it lasts.  The first and the last
        position returned are the ends of the range, the others the middle
        of their slice.

        @returns  ``(positions, lows, highs, means)``, one entry per slice.
        """
        x0, x1 = xs[0], xs[-1]
        width = ((x1 - x0) or 1.0) / columns
        lows = [math.inf] * columns
        highs = [-math.inf] * columns
        areas = [0.0] * columns
        last = columns - 1
        for i in range(len(xs) - 1):
            xa, ya, xb, yb = xs[i], ys[i], xs[i + 1], ys[i + 1]
            first_slice = min(last, int((xa - x0) / width))
            last_slice = min(last, int((xb - x0) / width))
            if first_slice == last_slice:
                pieces = ((first_slice, xa, ya, xb, yb),)
            else:
                slope = (yb - ya) / (xb - xa)
                pieces = []
                for c in range(first_slice, last_slice + 1):
                    left = max(xa, x0 + c * width)
                    right = min(xb, x0 + (c + 1) * width) if c < last else xb
                    if right > left:
                        pieces.append((c, left, ya + slope * (left - xa), right, ya + slope * (right - xa)))
            for c, left, y_left, right, y_right in pieces:
                if y_left < lows[c] or y_right < lows[c]:
                    lows[c] = min(y_left, y_right)
                if y_left > highs[c] or y_right > highs[c]:
                    highs[c] = max(y_left, y_right)
                areas[c] += (y_left + y_right) / 2 * (right - left)
        means = [area / width for area in areas]
        for c in range(columns):
            if lows[c] == math.inf:
                lows[c] = highs[c] = means[c] = means[c - 1] if c else ys[0]
        positions = [x0 + (c + 0.5) * width for c in range(columns)]
        positions[0], positions[-1] = x0, x1
        return positions, lows, highs, means

    def _live_qubit_series(events: list[dict], times: list[int]) -> list[float]:
        """Per-keyframe live-qubit counts from a single pass over the events.

        A qubit is live from its first ``createQubit`` to its first
        ``measure`` / ``graphMeasure`` / ``removeQubit`` event, matching
        ``Snapshot.live_qubit_labels`` without an O(all qubits) registry scan
        per keyframe.

        @param events  Full trace event list.
        @param times   Sorted keyframe timestamps to evaluate.
        @returns       Live-qubit count at each timestamp in *times*.
        """
        birth: dict[str, int] = {}
        death: dict[str, int] = {}
        for event in events:
            event_type = event.get("type")
            if event_type == "createQubit":
                label = event.get("label")
                if label:
                    t = event.get("t_ns", 0)
                    if label not in birth or t < birth[label]:
                        birth[label] = t
            elif event_type in {"measure", "graphMeasure", "removeQubit"}:
                label = event.get("bit")
                if label:
                    # Commit-anchored stamps: the transition lands at t_ns.
                    t = event.get("t_ns", 0)
                    if label not in death or t < death[label]:
                        death[label] = t
        births = sorted(birth.values())
        # A death before the qubit's creation takes effect at creation time.
        deaths = sorted(max(t, birth[label]) for label, t in death.items() if label in birth)
        return [float(bisect.bisect_right(births, t) - bisect.bisect_right(deaths, t)) for t in times]

    def _make_ticks(lo, hi, n_inner=2, integer=False):
        """Return a tick list that always contains lo and hi with ~n_inner interior ticks."""
        if lo == hi:
            return [lo]
        if integer:
            lo, hi = int(lo), int(hi)
            if hi - lo <= n_inner + 1:
                return list(range(lo, hi + 1))
            inner = sorted({round(lo + (hi - lo) * i / (n_inner + 1)) for i in range(1, n_inner + 1)} - {lo, hi})
            return [lo, *inner, hi]
        inner = [lo + (hi - lo) * i / (n_inner + 1) for i in range(1, n_inner + 1)]
        return [lo, *inner, hi]

    _RC_PARAMS = {
        "font.size": 9.5,
        "axes.linewidth": 0.95,
        "xtick.major.width": 0.95,
        "ytick.major.width": 0.95,
        "xtick.major.size": 0,
        "ytick.major.size": 0,
    }

    class ChartCanvas(FigureCanvasQTAgg):
        """Matplotlib canvas for time-series and summary charts.

        The figure is built once per trace (and per color theme).  A playback
        frame then only moves the artists that depend on the current time --
        the three time markers, the four titles and the bars -- and blits them
        over a cached image of everything else, instead of rebuilding and
        redrawing the whole figure.

        @ingroup q2nsviz_charts
        """

        _COLORS = ("#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E8")
        _TITLES = ("Live Qubits", "Entangled States", "Total Measurements", "Live Qubits per Node")
        _BAR_LABELS = 12
        _BAR_ON_SCALE = 10

        def __init__(self):
            self.fig = Figure(figsize=(5.2, 10), facecolor="white")
            super().__init__(self.fig)
            self.setMinimumHeight(480)
            # Cached time series, rebuilt only when a new file is loaded.
            # Cache key is the *identity* of state_manager.time_array (not
            # equality), so any new load() replaces the list object and
            # triggers a rebuild automatically.
            self._cached_time_array: list[int] | None = None
            self._cached_live: list[float] = []
            self._cached_entangled: list[float] = []
            self._cached_measurements: list[float] = []
            self._cached_steps: list[tuple[list[float], list[float]]] = []
            self._cached_bands: list[tuple | None] = []
            self._bar_note = None
            self._bars_crowded: bool = False
            self._figure_time_array: list[int] | None = None
            self._figure_dark: bool | None = None
            self._background = None
            self._axes: list = []
            self._markers: list = []
            self._bars: list = []
            self._bar_names: list[str] = []
            self._bar_top = 0
            self._exporting = False
            self.mpl_connect("draw_event", self._on_draw)

        def clear(self):
            """Clear the figure and redraw an empty canvas."""
            self._forget_figure()
            self.fig.clear()
            self.draw()

        def _forget_figure(self) -> None:
            self._figure_time_array = None
            self._figure_dark = None
            self._background = None
            self._axes, self._markers, self._bars, self._bar_names = [], [], [], []
            self._bar_note = None

        def _rebuild_series(self, state_manager) -> None:
            """Pre-compute time-series arrays for all keyframes.

            The live-qubit and measurement series come from one pass over the
            events each; the entangled-state series from one pass of the
            replay engine along the timeline
            (``SimulationStateManager.entangled_state_counts``), which leaves
            the manager positioned at the last keyframe -- every later query
            positions it again.  Called once per trace, by ``prepare()`` after
            loading or at the first display of the charts.

            @param state_manager  Shared ``SimulationStateManager`` from the window.
            """
            events = state_manager.events
            times = state_manager.time_array
            measurement_times = sorted(
                event.get("t_ns", 0)
                for event in events
                if event.get("type") in {"measure", "graphMeasure"} and event.get("t_ns") is not None
            )
            live_qubits = _live_qubit_series(events, times)
            entangled_states = [float(count) for count in state_manager.entangled_state_counts(times)]
            total_measurements = [float(bisect.bisect_right(measurement_times, t)) for t in times]

            # Operation-window linear interpolation: smooth the step changes across
            # operation durations so the series does not show a hard jump mid-operation.
            time_to_idx = {t: i for i, t in enumerate(times)}
            operation_windows: set[tuple[int, int]] = set()
            for ev in events:
                if ev.get("type") not in {"entangle", "measure", "graphMeasure"}:
                    continue
                dur = ev.get("duration_ns", 0)
                t_end = ev.get("t_ns")
                if not dur or t_end is None:
                    continue
                t_start = max(0, t_end - dur)
                operation_windows.add((t_start, t_end))
                i0 = time_to_idx.get(t_start)
                i1 = time_to_idx.get(t_end)
                if i0 is None or i1 is None or i0 >= i1:
                    continue
                live_start, live_end = live_qubits[i0], live_qubits[i1]
                entangled_start, entangled_end = entangled_states[i0], entangled_states[i1]
                meas_start, meas_end = total_measurements[i0], total_measurements[i1]
                for i in range(i0 + 1, i1):
                    frac = (times[i] - t_start) / (t_end - t_start)
                    live_qubits[i] = live_start + frac * (live_end - live_start)
                    entangled_states[i] = entangled_start + frac * (entangled_end - entangled_start)
                    total_measurements[i] = meas_start + frac * (meas_end - meas_start)

            self._cached_live = live_qubits
            self._cached_entangled = entangled_states
            self._cached_measurements = total_measurements
            self._cached_steps = []
            self._cached_bands = []
            for series in (live_qubits, entangled_states, total_measurements):
                xs, ys = _expand_series(times, series, operation_windows)
                xs_us = [t / 1000 for t in xs]
                self._cached_bands.append(_band(xs_us, ys) if len(xs_us) > _DENSE_POINTS else None)
                self._cached_steps.append(_thin_out(xs_us, ys))
            self._cached_time_array = times

        def prepare(self, state_manager) -> None:
            """Compute the series of a newly loaded trace ahead of the first display.

            The window calls this once the trace is on screen, so that showing
            the Charts tab does not have to wait for it.
            """
            if state_manager.time_array and self._cached_time_array is not state_manager.time_array:
                self._rebuild_series(state_manager)

        @staticmethod
        def _bar_ceiling(top: int, needed: int) -> int:
            """Upper end of the bar-chart axis for a tallest bar of *needed*.

            The axis is kept while the tallest bar fits in it and is not far
            smaller than it, so that bars going up and down do not force a new
            axis, and with it a full redraw, at every frame.  When it has to
            grow, small counts are fitted exactly and larger ones get headroom
            (1-2-5 steps).

            A negative *top* means that no axis has been set yet.
            """
            if 0 <= needed <= top and (top <= 10 or needed * 5 > top):
                return top
            if needed <= 10:
                return needed
            step = 10
            while True:
                for mult in (1, 2, 5):
                    if mult * step >= needed:
                        return mult * step
                step *= 10

        def _build_figure(self, state_manager) -> None:
            """Create the four panels and everything in them that does not depend on the current time.

            The frame of each panel is redrawn with the time marker and the bars,
            so that it stays on top of them as in a full draw.  With more than
            ``_BAR_LABELS`` bars, the labels of the nodes are written at intervals.
            """
            dark = is_dark()
            fig_bg = "#161b22" if dark else "#ffffff"
            ax_bg = "#1c2128" if dark else "#ffffff"
            spine_color = "#8d96a0" if dark else "#24292f"
            grid_color = "#30363d" if dark else "#f0f2f5"
            text_color = "#e6edf3" if dark else "#24292f"
            marker_color = "#8d96a0" if dark else "#555555"

            self.fig.clear()
            self.fig.set_facecolor(fig_bg)
            axes = [self.fig.add_subplot(4, 1, i) for i in (1, 2, 3, 4)]
            ax1, ax2, ax3, ax4 = axes
            times_us = [t / 1000 for t in state_manager.time_array]
            x_ticks = _make_ticks(times_us[0], times_us[-1], n_inner=0)
            current_line = {"color": marker_color, "linestyle": "--", "linewidth": 1.2, "alpha": 0.6}

            def style_ax(ax, show_xlabels=True):
                for spine in ax.spines.values():
                    spine.set_visible(True)
                    spine.set_color(spine_color)
                    spine.set_linewidth(0.95)
                ax.tick_params(
                    axis="x",
                    which="major",
                    bottom=True,
                    labelbottom=show_xlabels,
                    length=0,
                    width=0,
                    color=spine_color,
                    labelcolor=text_color,
                    pad=4,
                )
                ax.tick_params(
                    axis="y", which="major", length=0, width=0, color=spine_color, labelcolor=text_color, pad=4
                )
                ax.yaxis.grid(True, linestyle="-", linewidth=0.6, alpha=1.0, color=grid_color)
                ax.xaxis.grid(False)
                ax.set_axisbelow(True)
                ax.set_facecolor(ax_bg)
                ax.margins(x=0.01)
                ax.title.set_color(text_color)
                ax.xaxis.label.set_color(text_color)
                ax.yaxis.label.set_color(text_color)

            series = (self._cached_live, self._cached_entangled, self._cached_measurements)
            y_labels = ("Num. Qubits", "Num. States", "Num. Measurements")
            self._markers = []
            for ax, (xs_us, ys), band, values, color, y_label in zip(
                (ax1, ax2, ax3),
                self._cached_steps,
                self._cached_bands,
                series,
                self._COLORS[:3],
                y_labels,
                strict=True,
            ):
                if band is None:
                    ax.plot(xs_us, ys, color=color, linewidth=1.6)
                else:
                    positions, lows, highs, means = band
                    ax.fill_between(positions, lows, highs, color=color, alpha=0.3, linewidth=0)
                    ax.plot(positions, means, color=color, linewidth=1.6)
                    widest = max(high - low for low, high in zip(lows, highs, strict=True))
                    if widest > 0.05 * ((max(values) - min(values)) or 1.0):
                        ax.text(
                            0.012,
                            0.93,
                            "line: mean, band: lowest to highest",
                            transform=ax.transAxes,
                            fontsize=6.5,
                            color=text_color,
                            alpha=0.75,
                            va="top",
                        )
                self._markers.append(ax.axvline(times_us[0], animated=True, **current_line))
                ax.set_ylabel(y_label, fontsize=8.5)
                ax.yaxis.set_major_locator(FixedLocator(_make_ticks(min(values), max(values), integer=True)))
                ax.xaxis.set_major_locator(FixedLocator(x_ticks))
                style_ax(ax, show_xlabels=True)
            ax3.set_xlabel("Time (\u03bcs)", fontsize=8.5)

            node_names = list(state_manager.nodes.keys())
            self._bar_names = [*node_names, "In-Flight", "Lost"]
            node_colors = [self._COLORS[i % len(self._COLORS)] for i in range(len(node_names))]
            bar_colors = [*node_colors, "#999999", "#D55E00"]
            self._bars = list(
                ax4.bar(
                    self._bar_names,
                    [0] * len(self._bar_names),
                    color=bar_colors,
                    width=0.52,
                    edgecolor="none",
                    linewidth=0,
                    animated=True,
                )
            )
            ax4.set_ylabel("Num. Qubits", fontsize=8.5)
            ax4.set_xlabel("Node", fontsize=8.5)
            style_ax(ax4, show_xlabels=True)
            if len(self._bar_names) > 5:
                ax4.tick_params(axis="x", rotation=30)
            self._bars_crowded = len(self._bar_names) > self._BAR_LABELS
            if self._bars_crowded:
                every = -(-len(node_names) // (self._BAR_LABELS - 2))
                shown = list(range(0, len(node_names), every))
                ax4.set_xticks(shown, [node_names[i] for i in shown])
            self._bar_note = ax4.text(
                0.99,
                0.93,
                "",
                transform=ax4.transAxes,
                fontsize=7.5,
                color=text_color,
                ha="right",
                va="top",
                animated=True,
                bbox={"facecolor": ax_bg, "edgecolor": "none", "alpha": 0.85, "pad": 1.5},
            )
            self._bar_top = -1

            for ax, name in zip(axes, self._TITLES, strict=True):
                ax.set_title(name, fontsize=9.5, fontweight="normal", pad=5)
                ax.title.set_color(text_color)
                ax.title.set_animated(True)
                for spine in ax.spines.values():
                    spine.set_animated(True)
            self._axes = axes
            self.fig.set_layout_engine("constrained")
            self._figure_time_array = state_manager.time_array
            self._figure_dark = dark
            self._background = None

        def _on_draw(self, event) -> None:
            """Keep the image of the static content after any full draw.

            A full draw is ours, a resize or a theme change; the time-dependent
            artists are then put back on top of the saved image.
            """
            if self._exporting or not self._axes:
                return
            self._background = self.copy_from_bbox(self.fig.bbox)
            self._draw_animated()

        def _dynamic_artists(self) -> list:
            """Return the artists redrawn at every frame, in the order of a full draw:
            content, then the frame of each panel, then the titles.
            """
            frames = (spine for ax in self._axes for spine in ax.spines.values())
            notes = [self._bar_note] if self._bar_note is not None else []
            return [*self._markers, *self._bars, *notes, *frames, *(ax.title for ax in self._axes)]

        def _draw_animated(self) -> None:
            for artist in self._dynamic_artists():
                self.fig.draw_artist(artist)

        def save(self, path: str, **kwargs) -> None:
            """Write the figure to *path* as an ordinary full draw renders it.

            The artists that the screen redraws separately take part in this
            draw like all the others, so the file does not depend on how the
            widget is refreshed.  Arguments are those of ``Figure.savefig``.
            """
            artists = self._dynamic_artists()
            self._exporting = True
            try:
                for artist in artists:
                    artist.set_animated(False)
                self.fig.savefig(path, **kwargs)
            finally:
                for artist in artists:
                    artist.set_animated(True)
                self._exporting = False
            if self._axes:
                self.draw()

        def update_charts(self, state_manager, snap):
            """Render all four chart panels for the given simulation time.

            Chart layout (top to bottom)
            ----------------------------
            1. Live qubit count over time (step function).
            2. Entangled states over time (step function).
            3. Total measurements over time (step function).
            4. Per-node qubit distribution at ``snap.t_ns`` (bar chart).

            Cached series are rebuilt only when a new trace is loaded, detected
            by an identity change on ``state_manager.time_array``; the figure is
            rebuilt then, and when the color theme changes.  Otherwise only the
            time markers, the titles and the bars are redrawn.  The shared
            state manager is not queried per frame: the controller performs
            the per-frame ``snapshot_at()`` call and passes the resulting
            ``Snapshot``, which drives both the bar chart and the current-time
            marker.

            An In-Flight or Lost count above ``_BAR_ON_SCALE`` and above three times
            the tallest bar of a node does not stretch the axis of the bar chart:
            its bar is cut at the top and the count is written in the panel.

            @param state_manager  Shared ``SimulationStateManager`` instance,
                                  read only for its event list and timeline.
            @param snap           ``Snapshot`` at the current simulation time.
            """
            if not state_manager.time_array:
                self._forget_figure()
                self.fig.clear()
                self.fig.set_facecolor("#161b22" if is_dark() else "#ffffff")
                return
            if self._cached_time_array is not state_manager.time_array:
                self._rebuild_series(state_manager)

            with matplotlib.rc_context(_RC_PARAMS):
                full_draw = False
                if self._figure_time_array is not state_manager.time_array or self._figure_dark != is_dark():
                    self._build_figure(state_manager)
                    full_draw = True

                current_us = snap.t_ns / 1000
                for marker in self._markers:
                    marker.set_xdata([current_us, current_us])
                for ax, name in zip(self._axes, self._TITLES, strict=True):
                    ax.title.set_text(f"{name} (t\u2009=\u2009{current_us:.3f}\u202f\u03bcs)")

                counts = dict.fromkeys(self._bar_names, 0)
                inflight = snap.inflight_qubits
                qubits = snap.qubits
                for label in snap.live_qubit_labels:
                    if label in inflight:
                        continue
                    node = qubits[label].node
                    if node in snap.nodes:
                        counts[node] += 1
                counts["In-Flight"] = len(inflight)
                counts["Lost"] = len(snap.lost_qubits)
                heights = [counts[name] for name in self._bar_names]
                for bar, height in zip(self._bars, heights, strict=True):
                    bar.set_height(height)

                tallest_node = max(heights[:-2], default=0)
                on_scale = max(self._BAR_ON_SCALE, 3 * tallest_node)
                noted = [
                    f"{name}: {h}"
                    for name, h in zip(self._bar_names[-2:], heights[-2:], strict=True)
                    if h > on_scale or self._bars_crowded
                ]
                self._bar_note.set_text("   ".join(noted))
                needed = max(tallest_node, *(h for h in heights[-2:] if h <= on_scale), 0)
                top = self._bar_ceiling(self._bar_top, needed)
                if top != self._bar_top:
                    self._bar_top = top
                    ax4 = self._axes[3]
                    ax4.set_ylim(0, top * 1.05 if top else 1)
                    ax4.yaxis.set_major_locator(FixedLocator(_make_ticks(0, top, integer=True)))
                    full_draw = True

                if full_draw or self._background is None:
                    self.draw()
                else:
                    self.restore_region(self._background)
                    self._draw_animated()
                    self.blit(self.fig.bbox)


else:
    ChartCanvas = None


__all__ = ["MATPLOTLIB_AVAILABLE", "ChartCanvas"]
