# -----------------------------------------------------------------------------
# Q2NSViz - Quantum Network Trace Visualizer
# Copyright (c) 2026 QuantumInternet.it
#
# This program is released under the MIT License - see LICENSE for details.
# -----------------------------------------------------------------------------

"""Placement of the network nodes on the canvas.

Positions are fractions of the layout area, (0, 0) at its top-left corner and
(1, 1) at its bottom-right one.  ``fit_scale`` gives the scale at which the
node cards placed at such positions do not overlap; ``arrange`` computes
positions from the links between the nodes alone, for the traces whose own
positions do not give a readable picture.  Neither depends on Qt.
"""

from __future__ import annotations

import functools
import math
import re
from collections import deque
from collections.abc import Iterable, Sequence

Point = tuple[float, float]
Size = tuple[float, float]


def fit_scale(points: Iterable[Point], span: Size, need: Size, margin: Size) -> float:
    """Return the largest scale, at most 1, at which no two node cards overlap.

    A card and the margin of the layout area shrink with the scale, the area
    available to them does not: at scale ``s`` the layout area is *span*
    less ``2 * s * margin``, and two cards are apart when their centers are
    ``s * need`` apart horizontally or vertically.  Points at the same
    position cannot be told apart at any scale and are left out.

    @param points  Positions of the nodes, as fractions of the layout area.
    @param span    Width and height available to the layout area and its margins.
    @param need    Width and height that a card takes, free space included.
    @param margin  Margin on each side of the layout area, at scale 1.
    """
    span_x, span_y = span
    need_x, need_y = need
    margin_x, margin_y = margin
    ordered = sorted(points)
    scale = 1.0
    for i, (xi, yi) in enumerate(ordered):
        for j in range(i + 1, len(ordered)):
            apart_x, apart_y = ordered[j][0] - xi, abs(ordered[j][1] - yi)
            by_x = span_x * apart_x / (need_x + 2 * margin_x * apart_x)
            if by_x >= scale:
                break
            by_y = span_y * apart_y / (need_y + 2 * margin_y * apart_y)
            if apart_x or apart_y:
                scale = min(scale, max(by_x, by_y))
    return scale


def arrange(
    labels: Sequence[str], links: Iterable[tuple[str, str]], span: Size, need: Size, margin: Size
) -> list[Point]:
    """Return a position for each node, computed from the links between the nodes.

    The nodes keep their links and lose the positions given by the trace.
    A network made of chains (no node with more than two links) is folded
    row after row, each chain followed from one end to the other, so that
    it fills the canvas instead of a single line (nodes without any link
    simply fill the rows in the order of their labels).  A single ring is drawn
    as a ring while its cards fit about as well as folded, and otherwise
    folded into a closed loop on a grid.  Any other network is drawn by stress
    minimization (linked nodes close, the others apart in proportion to
    their distance in the network); when the node cards would not fit at
    their natural size, its nodes are moved onto a regular grid, row by
    row and column by column in the order of that drawing.

    The result depends only on the arguments, and is the same at every call.

    @param labels  Node labels, in the order of the result.
    @param links   Pairs of linked labels; unknown labels and self-links are ignored.
    @param span    Width and height available to the layout area and its margins.
    @param need    Width and height that a card takes, free space included.
    @param margin  Margin on each side of the layout area, at scale 1.
    @returns       Positions as fractions of the layout area, one per label.
    """
    n = len(labels)
    if n == 0:
        return []
    index = {label: i for i, label in enumerate(labels)}
    pairs = sorted(
        {
            (min(index[a], index[b]), max(index[a], index[b]))
            for a, b in links
            if a in index and b in index and a != b
        }
    )
    neighbors: list[list[int]] = [[] for _ in range(n)]
    for a, b in pairs:
        neighbors[a].append(b)
        neighbors[b].append(a)
    rank = {i: r for r, i in enumerate(sorted(range(n), key=lambda i: _natural(labels[i])))}

    if all(len(linked) <= 2 for linked in neighbors):
        order = _chain_order(neighbors, rank)
        if not (len(pairs) == n and n > 2 and _connected(neighbors)):
            grid = _fold(n, span, need, margin)
            return _place(order, _rows_in_turn(n, grid, centered=False, turning=bool(pairs)), grid, span, margin)
        ring = [(0.0, 0.0)] * n
        for k, i in enumerate(order):
            angle = 2 * math.pi * k / n - math.pi / 2
            ring[i] = (0.5 + 0.5 * math.cos(angle), 0.5 + 0.5 * math.sin(angle))
        grid = _fold(n, span, need, margin, step=2)
        folded = _place(order, _loop(n, grid), grid, span, margin)
        return (
            ring if fit_scale(ring, span, need, margin) >= 0.75 * fit_scale(folded, span, need, margin) else folded
        )

    drawn = _drawing(n, tuple(pairs), min(range(n), key=rank.get))
    natural = fit_scale(drawn, span, need, margin)
    if natural >= 1.0:
        return drawn
    grid = _fold(n, span, need, margin)
    rows = sorted(range(n), key=lambda i: (drawn[i][1], drawn[i][0]))
    order: list[int] = []
    for start in range(0, n, grid[1]):
        row = sorted(rows[start : start + grid[1]], key=lambda i: (drawn[i][0], drawn[i][1]))
        order.extend(row if (start // grid[1]) % 2 == 0 else reversed(row))
    gridded = _place(order, _rows_in_turn(n, grid, centered=True, turning=True), grid, span, margin)
    return gridded if fit_scale(gridded, span, need, margin) > 1.15 * natural else drawn


def _natural(label: str) -> list:
    """Sort key that orders ``N2`` before ``N10``."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", label)]


def _connected(neighbors: list[list[int]]) -> bool:
    seen = {0}
    queue = deque([0])
    while queue:
        for j in neighbors[queue.popleft()]:
            if j not in seen:
                seen.add(j)
                queue.append(j)
    return len(seen) == len(neighbors)


def _chain_order(neighbors: list[list[int]], rank: dict[int, int]) -> list[int]:
    """Order the nodes of a network of chains and rings: each one followed from end to end."""
    order: list[int] = []
    seen: set[int] = set()
    ends_first = sorted(range(len(neighbors)), key=lambda i: (len(neighbors[i]) == 2, rank[i]))
    for start in ends_first:
        node = start
        while node is not None and node not in seen:
            seen.add(node)
            order.append(node)
            node = min((j for j in neighbors[node] if j not in seen), key=rank.get, default=None)
    return order


def _fold(n: int, span: Size, need: Size, margin: Size, step: int = 1) -> tuple[int, int, float]:
    """Choose the grid on which *n* cards are drawn largest: rows, columns, and the scale reached.

    The grid is given more room than cards strictly need, so that the
    links between the cards and the markers under them remain visible.
    The number of rows is a multiple of *step*.
    """
    roomy = (need[0] + 20, need[1] + 30)
    best = (0.0, step, -(-n // step))
    for rows in range(step, n + step, step):
        columns = -(-n // rows)
        if rows > step and -(-n // (rows - step)) == columns:
            continue
        by_x = span[0] / ((columns - 1) * roomy[0] + 2 * margin[0]) if columns > 1 else math.inf
        by_y = span[1] / ((rows - 1) * roomy[1] + 2 * margin[1]) if rows > 1 else math.inf
        scale = min(1.0, by_x, by_y)
        if scale > best[0] * 1.02:
            best = (scale, rows, columns)
    return best[1], best[2], best[0]


def _rows_in_turn(n: int, grid: tuple[int, int, float], centered: bool, turning: bool) -> list[Point]:
    """Cells (row, column) for *n* nodes row after row, rows running alternately rightwards and leftwards.

    With *centered*, a last row that is not full is centered; otherwise it
    continues from the end of the row before it.  Without *turning*, every
    row runs rightwards.
    """
    rows, columns, _ = grid
    cells = []
    for k in range(n):
        row, column = divmod(k, columns)
        if centered and row == rows - 1:
            column += (columns - (n - row * columns)) / 2
        cells.append((row, columns - 1 - column if turning and row % 2 else column))
    return cells


def _loop(n: int, grid: tuple[int, int, float]) -> list[Point]:
    """Cells (row, column) for *n* nodes along a closed loop that visits a grid with an even number of rows.

    The loop runs along the first row, comes back through the other rows
    without entering the first column, and returns along that column, so
    that its two ends meet.  The cells it does not need are the last ones.
    """
    rows, columns, _ = grid
    if columns < 2:
        return [(k, 0) for k in range(n)]
    cells = [(0, column) for column in range(columns)]
    for row in range(1, rows):
        inner = range(columns - 1, 0, -1) if row % 2 else range(1, columns)
        cells.extend((row, column) for column in inner)
    cells.extend((row, 0) for row in range(rows - 1, 0, -1))
    return cells[:n]


def _place(
    order: list[int], cells: list[Point], grid: tuple[int, int, float], span: Size, margin: Size
) -> list[Point]:
    """Put the nodes, taken in *order*, on the given cells of the grid.

    The rows are kept no further apart than one and a half times the
    columns, around the middle of the layout area.
    """
    rows, columns, scale = grid
    width = span[0] - 2 * margin[0] * scale
    height = span[1] - 2 * margin[1] * scale
    across = width / (columns - 1) if columns > 1 else width
    down = min(1 / (rows - 1), 1.5 * across / height) if rows > 1 else 0.0
    points: list[Point] = [(0.5, 0.5)] * len(order)
    for i, (row, column) in zip(order, cells, strict=True):
        points[i] = (column / (columns - 1) if columns > 1 else 0.5, 0.5 + (row - (rows - 1) / 2) * down)
    return points


@functools.lru_cache(maxsize=8)
def _drawing(n: int, pairs: tuple[tuple[int, int], ...], first: int) -> list[Point]:
    """Draw a network by stress minimization and return it turned, mirrored and stretched to the unit square.

    The stress of a drawing is the squared difference between the distance
    of two nodes on the plane and their distance in the network (number of
    links on the shortest route), summed over all pairs with weight one over
    the squared network distance.  It is reduced node by node from a first
    guess built on the distances from three far-apart nodes.  The drawing
    is turned so that it is widest horizontally, and mirrored so that the
    node *first* lies in its top-left half.
    """
    neighbors: list[list[int]] = [[] for _ in range(n)]
    for a, b in pairs:
        neighbors[a].append(b)
        neighbors[b].append(a)

    def distances(source: int) -> list[float]:
        found = [math.inf] * n
        found[source] = 0
        queue = deque([source])
        while queue:
            i = queue.popleft()
            for j in neighbors[i]:
                if found[j] == math.inf:
                    found[j] = found[i] + 1
                    queue.append(j)
        return found

    hops = [distances(i) for i in range(n)]
    farthest = max((d for row in hops for d in row if d != math.inf), default=1)
    hops = [[d if d != math.inf else farthest + 1 for d in row] for row in hops]

    a = max(range(n), key=lambda i: (hops[first][i], -i))
    b = max(range(n), key=lambda i: (hops[a][i], -i))
    c = max(range(n), key=lambda i: (min(hops[a][i], hops[b][i]), -i))
    xs = [hops[a][i] - hops[b][i] + 0.01 * math.cos(2.4 * i) for i in range(n)]
    ys = [hops[c][i] - (hops[a][i] + hops[b][i]) / 2 + 0.01 * math.sin(2.4 * i) for i in range(n)]

    for _ in range(max(15, min(150, 500_000 // (n * n)))):
        moved = 0.0
        for i in range(n):
            xi, yi, row = xs[i], ys[i], hops[i]
            sum_x = sum_y = weights = 0.0
            for j in range(n):
                if j == i:
                    continue
                d = row[j]
                weight = 1.0 / (d * d)
                dx, dy = xi - xs[j], yi - ys[j]
                pull = d / (math.hypot(dx, dy) or 1e-9)
                sum_x += weight * (xs[j] + dx * pull)
                sum_y += weight * (ys[j] + dy * pull)
                weights += weight
            new_x, new_y = sum_x / weights, sum_y / weights
            moved = max(moved, abs(new_x - xi), abs(new_y - yi))
            xs[i], ys[i] = new_x, new_y
        if moved < 1e-3:
            break

    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    xs, ys = [x - mean_x for x in xs], [y - mean_y for y in ys]
    spread_xx = sum(x * x for x in xs)
    spread_yy = sum(y * y for y in ys)
    spread_xy = sum(x * y for x, y in zip(xs, ys, strict=True))
    turn = 0.5 * math.atan2(2 * spread_xy, spread_xx - spread_yy)
    cos_t, sin_t = math.cos(turn), math.sin(turn)
    xs, ys = (
        [x * cos_t + y * sin_t for x, y in zip(xs, ys, strict=True)],
        [y * cos_t - x * sin_t for x, y in zip(xs, ys, strict=True)],
    )
    if xs[first] > 1e-9:
        xs = [-x for x in xs]
    if ys[first] > 1e-9:
        ys = [-y for y in ys]

    def unit(values: list[float]) -> list[float]:
        low, high = min(values), max(values)
        if high - low < 1e-6:
            return [0.5] * n
        return [(v - low) / (high - low) for v in values]

    return list(zip(unit(xs), unit(ys), strict=True))


__all__ = ["arrange", "fit_scale"]
