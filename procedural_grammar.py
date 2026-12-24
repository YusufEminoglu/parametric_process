# -*- coding: utf-8 -*-
"""Procedural Shape Grammar & Sub-Parcel Lot Splitting Engine for Parametric Process.

Implements CGA-like shape rules for block-to-lot subdivision, setback terracing,
courtyard allocation, and perimeter block morphology generation.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple


def open_ring(ring: List[Dict[str, float]]) -> List[Dict[str, float]]:
    """The ring without a closing point: GIS layers repeat the first corner at the end."""
    end = len(ring)
    while end > 1 and ring[end - 1]["x"] == ring[0]["x"] and ring[end - 1]["y"] == ring[0]["y"]:
        end -= 1
    return ring[:end]


def clean_ring(ring: List[Dict[str, float]]) -> List[Dict[str, float]]:
    """The ring without a closing point, repeated corners and points on a straight side.

    Within 1 cm, less on tiny rings.
    """
    if len(ring) < 3:
        return open_ring(ring)
    xs, ys = [p["x"] for p in ring], [p["y"] for p in ring]
    near = min(0.01, 1e-4 * math.hypot(max(xs) - min(xs), max(ys) - min(ys)))
    out = []
    for p in ring:
        if not out or math.hypot(p["x"] - out[-1]["x"], p["y"] - out[-1]["y"]) > near:
            out.append(p)
    while len(out) > 1 and math.hypot(out[0]["x"] - out[-1]["x"], out[0]["y"] - out[-1]["y"]) <= near:
        out.pop()
    if len(out) < 3:
        return open_ring(ring)
    return [p for p, _ in _drop_straight([(p, [p]) for p in out], near)]


def calculate_ring_centroid(ring: List[Dict[str, float]]) -> Tuple[float, float]:
    """Mean of the corners of a ring; a closing point does not count twice."""
    ring = open_ring(ring)
    if not ring:
        return 0.0, 0.0
    cx = sum(pt["x"] for pt in ring) / len(ring)
    cy = sum(pt["y"] for pt in ring) / len(ring)
    return cx, cy


def calculate_polygon_area(ring: List[Dict[str, float]]) -> float:
    """Calculates area of 2D polygon using Shoelace formula."""
    n = len(ring)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += ring[i]["x"] * ring[j]["y"]
        area -= ring[j]["x"] * ring[i]["y"]
    return abs(area) / 2.0


def offset_ring_inward(ring: List[Dict[str, float]], distance: float) -> List[Dict[str, float]]:
    """Offsets a 2D polygon ring inward towards its centroid by distance."""
    n = len(ring)
    if n < 3 or distance <= 0:
        return [dict(pt) for pt in ring]

    cx, cy = calculate_ring_centroid(ring)
    inset_ring = []

    for pt in ring:
        dx = cx - pt["x"]
        dy = cy - pt["y"]
        length = math.hypot(dx, dy)
        if length <= distance:
            inset_ring.append({"x": cx, "y": cy})
        else:
            scale = (length - distance) / length
            inset_ring.append({"x": pt["x"] + dx * (1.0 - scale), "y": pt["y"] + dy * (1.0 - scale)})

    return inset_ring


def subdivide_parcel_block(
    ring: List[Dict[str, float]],
    target_frontage: float = 18.0,
    min_lot_area: float = 250.0
) -> List[List[Dict[str, float]]]:
    """Subdivides a block into side-by-side lots along its longest edge.

    The longest edge is divided into equal frontages and the block is cut at right
    angles to that edge, so the lots cover the whole block without overlapping (the
    split rule of a shape grammar: the parts sum to the parent). When a cut would
    leave a lot below half of min_lot_area, fewer and wider lots are made.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_lot_area * 2.2 or len(ring) < 3:
        return [ring]

    max_len = -1.0
    best_edge_idx = 0
    n = len(ring)

    for i in range(n):
        p1 = ring[i]
        p2 = ring[(i + 1) % n]
        length = math.hypot(p2["x"] - p1["x"], p2["y"] - p1["y"])
        if length > max_len:
            max_len = length
            best_edge_idx = i

    num_splits = max(1, min(6, int(max_len / target_frontage)))
    if num_splits <= 1:
        return [ring]

    p1 = ring[best_edge_idx]
    p2 = ring[(best_edge_idx + 1) % n]
    ux = (p2["x"] - p1["x"]) / max_len
    uy = (p2["y"] - p1["y"]) / max_len
    # Distance of every corner along the longest edge, measured from p1
    along = [(pt["x"] - p1["x"]) * ux + (pt["y"] - p1["y"]) * uy for pt in ring]

    return _split_equal(ring, along, 0.0, max_len, num_splits, min_lot_area * 0.5)


def _split_equal(
    ring: List[Dict[str, float]],
    along: List[float],
    start: float,
    length: float,
    count: int,
    min_area: float,
) -> List[List[Dict[str, float]]]:
    """Cuts a ring into ``count`` strips of equal width between start and start + length.

    ``along`` holds the position of each corner across the cuts. The strips cover the
    ring without overlapping; while one would be smaller than min_area, fewer and
    wider strips are made.
    """
    while count > 1:
        strips = []
        rest, rest_along = [dict(pt) for pt in ring], along
        for i in range(1, count):
            at = start + length * i / count
            strip, _ = _clip_ring(rest, rest_along, at, keep_below=True)
            rest, rest_along = _clip_ring(rest, rest_along, at, keep_below=False)
            strips.append(strip)
        strips.append(rest)
        if min(calculate_polygon_area(strip) for strip in strips) >= min_area:
            return [_without_spikes(strip) for strip in strips]
        count -= 1

    return [ring]


def _without_spikes(ring: List[Dict[str, float]]) -> List[Dict[str, float]]:
    """Drops corners that enclose no area (within a micrometre).

    A cut along an edge of a concave block leaves such corners behind. They do not
    change the area, but they would pull the centre of the lot out of it.
    """
    out = list(ring)
    i = 0
    while len(out) > 3 and i < len(out):
        a, b, c = out[i - 1], out[i], out[(i + 1) % len(out)]
        abx, aby = b["x"] - a["x"], b["y"] - a["y"]
        bcx, bcy = c["x"] - b["x"], c["y"] - b["y"]
        reach = max(math.hypot(abx, aby), math.hypot(bcx, bcy))
        if abs(abx * bcy - aby * bcx) <= 1e-6 * reach:
            del out[i]
            i = max(0, i - 2)
        else:
            i += 1
    return out


def _clip_ring(
    ring: List[Dict[str, float]],
    along: List[float],
    cut: float,
    keep_below: bool,
) -> Tuple[List[Dict[str, float]], List[float]]:
    """Part of a ring on one side of a cut line (Sutherland-Hodgman, one half-plane).

    ``along`` holds the position of each corner across the cut line. Returns the
    clipped ring and the positions of its corners.
    """
    sign = 1.0 if keep_below else -1.0
    out, out_along = [], []
    n = len(ring)
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        da, db = along[i], along[(i + 1) % n]
        if sign * (cut - da) >= 0:
            out.append(a)
            out_along.append(da)
        if (da - cut) * (db - cut) < 0:
            t = (cut - da) / (db - da)
            out.append({"x": a["x"] + t * (b["x"] - a["x"]), "y": a["y"] + t * (b["y"] - a["y"])})
            out_along.append(cut)
    return out, out_along


def generate_procedural_massing_spec(
    genotype: Dict[str, Any],
    parcel_area: float
) -> Dict[str, Any]:
    """Generates procedural shape grammar specs for 3D building massings."""
    typology = genotype.get("typology", "Tower")
    floors = int(genotype.get("floors", 4))
    floor_h = float(genotype.get("floor_height", 3.0))
    setback = float(genotype.get("setback", 3.0))

    height_m = floors * floor_h
    side = math.sqrt(max(10.0, parcel_area))
    eff_side = max(2.0, side - 2 * setback)

    if typology == "Courtyard":
        courtyard_ratio = 0.40
        footprint_m2 = (eff_side ** 2) * (1.0 - courtyard_ratio)
        courtyard_area_m2 = (eff_side ** 2) * courtyard_ratio
    elif typology == "SteppedTower":
        footprint_m2 = (eff_side ** 2) * 0.75
        courtyard_area_m2 = 0.0
    elif typology == "PodiumTower":
        podium_h = min(height_m, 2 * floor_h)
        footprint_m2 = (eff_side ** 2) * 0.85
        courtyard_area_m2 = 0.0
    else:
        footprint_m2 = (eff_side ** 2) * 0.70
        courtyard_area_m2 = 0.0

    return {
        "typology": typology,
        "height_m": round(height_m, 1),
        "footprint_m2": round(footprint_m2, 1),
        "courtyard_area_m2": round(courtyard_area_m2, 1),
        "stepback_levels": max(1, floors // 4) if typology == "SteppedTower" else 0,
        "is_courtyard": typology == "Courtyard",
    }


# ==========================================
# MULTI-STRATEGY SUBDIVISION ENGINE (PPUD)
# ==========================================


def subdivide_grid(
    ring: List[Dict[str, float]],
    target_width: float = 20.0,
    target_depth: float = 30.0,
    min_lot_area: float = 300.0,
) -> List[List[Dict[str, float]]]:
    """Subdivides a block into a regular grid of plots parallel to its longest edge.

    The block is cut into rows and every row into plots, so the plots cover the whole
    block without overlapping and none reaches outside it. On a rectangular block they
    are equal rectangles; on other blocks the outer plots follow the block boundary,
    and fewer, larger plots are made where a cut would leave a sliver.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_lot_area * 2.0 or len(ring) < 3:
        return [ring]

    return _grid_plots(ring, _grid_axis(ring), target_width, target_depth, min_lot_area)


def _grid_axis(ring: List[Dict[str, float]]) -> Tuple[float, float]:
    """Unit vector of the grid's width: the longest edge or its normal.

    Of the two, the one closer to the x axis is taken, so blocks parallel to the map
    axes keep their columns along x whichever side is longer.
    """
    edges = [(b["x"] - a["x"], b["y"] - a["y"]) for a, b in zip(ring, ring[1:] + ring[:1])]
    # Rounded, so that the first of two equally long edges wins at every angle
    dx, dy = max(edges, key=lambda e: round(math.hypot(*e), 6))
    if abs(dy) > abs(dx):
        dx, dy = dy, -dx
    if dx < 0:
        dx, dy = -dx, -dy
    length = math.hypot(dx, dy)
    return (dx / length, dy / length) if length > 0 else (1.0, 0.0)


def _grid_plots(
    ring: List[Dict[str, float]],
    axis: Tuple[float, float],
    target_width: float,
    target_depth: float,
    min_lot_area: float,
) -> List[List[Dict[str, float]]]:
    """Rows across ``axis``, each cut into plots along it."""
    ux, uy = axis
    origin = ring[0]

    def cut(part, dx, dy, target):
        along = [(pt["x"] - origin["x"]) * dx + (pt["y"] - origin["y"]) * dy for pt in part]
        start, length = min(along), max(along) - min(along)
        # 1e-6: a length of 119.9999999 m on a turned block is still six times 20 m
        count = max(1, int(length / target + 1e-6))
        return _split_equal(part, along, start, length, count, min_lot_area * 0.5)

    return [plot for row in cut(ring, -uy, ux, target_depth) for plot in cut(row, ux, uy, target_width)]


def subdivide_perimeter(
    ring: List[Dict[str, float]],
    depth_ratio: float = 0.30,
    min_lot_area: float = 200.0,
) -> List[List[Dict[str, float]]]:
    """Subdivides a block into perimeter plots wrapping a central courtyard.

    Each edge of the ring produces depth_ratio-depth plots facing outward (a plot
    that would be a sliver is joined to its neighbour along the edge),
    while the interior is left as a shared courtyard (not returned as a plot).
    With the default depth_ratio the plots take about a third of a rectangular block.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_lot_area * 3.0 or len(ring) < 4:
        return [ring]

    # Calculate appropriate inset depth based on block size
    side_est = math.sqrt(total_area)
    inset_distance = depth_ratio * side_est * 0.45

    laid_out = _perimeter_layout(ring, inset_distance, min_lot_area * 0.3)
    if laid_out is None or calculate_polygon_area(laid_out[1]) < min_lot_area * 0.5:
        # Fallback: use frontage strategy if inset would consume too much
        return subdivide_parcel_block(ring, target_frontage=18.0, min_lot_area=min_lot_area)
    return laid_out[0]


def _perimeter_layout(
    ring: List[Dict[str, float]], distance: float, min_area: float
) -> Tuple[List[List[Dict[str, float]]], List[Dict[str, float]]] | None:
    """Plots along the edges of a block and the ring of the interior they leave.

    The depth is laid out on the main corners of the block, so rounded or chamfered
    corners do not change it; the plots themselves end at the real boundary. None if
    no layout keeps the plots inside the block and apart from each other.
    """
    # How far the ring reaches into its convex hull, from a tenth of the depth to all of it
    hull = _convex_hull(ring)
    hollow = max(min(_distance_to_segment(p, a, b) for a, b in zip(hull, hull[1:] + hull[:1])) for p in ring)
    weight = max(0.0, min(1.0, (hollow / distance - 0.1) / 0.9))
    hull = _main_corners(hull, 0.75 * distance, 0.1 * distance)
    convex_share = 1.0 - calculate_polygon_area(offset_ring_inward(hull, distance)) / calculate_polygon_area(hull)

    # Allowed simplification, as shares of the depth: for corners and for steps in a side
    for corner, step in ((0.75, 0.1), (0.75, 0.75), (0.4, 0.1), (0.15, 0.1), (0.0, 0.0)):
        corners = _main_corners(ring, distance * corner, distance * step) if corner else ring
        inset = _perimeter_inset(corners, distance, weight, convex_share)
        plots = _perimeter_plots(ring, corners, inset) if inset is not None else None
        if plots is not None:
            break
    else:
        return None

    def area(plot):
        return calculate_polygon_area(plot[0] + plot[1][::-1])

    # Join slivers to the smaller neighbour, so that no land is lost
    while len(plots) > 2:
        k = min(range(len(plots)), key=lambda i: area(plots[i]))
        if area(plots[k]) >= min_area:
            break
        after = (k + 1) % len(plots)
        first = k if area(plots[after]) <= area(plots[k - 1]) else (k - 1) % len(plots)
        second = (first + 1) % len(plots)
        joined = (plots[first][0] + plots[second][0][1:], plots[first][1] + plots[second][1][1:])
        plots[first] = joined
        del plots[second]

    return [_without_spikes(street + courtyard[::-1]) for street, courtyard in plots], inset


def _between(a: Dict[str, float], b: Dict[str, float], t: float) -> Dict[str, float]:
    return {"x": a["x"] + t * (b["x"] - a["x"]), "y": a["y"] + t * (b["y"] - a["y"])}


def _distance_to_segment(p: Dict[str, float], a: Dict[str, float], b: Dict[str, float]) -> float:
    dx, dy = b["x"] - a["x"], b["y"] - a["y"]
    square = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((p["x"] - a["x"]) * dx + (p["y"] - a["y"]) * dy) / square)) if square else 0.0
    return math.hypot(p["x"] - a["x"] - t * dx, p["y"] - a["y"] - t * dy)


def _drop_straight(nodes: list, tolerance: float) -> list:
    """Drops corners on a straight line, the straightest first, whatever the ring direction.

    ``nodes`` holds (corner, points it stands for). A corner is dropped when the ring
    hardly turns there (under 10 degrees) and it and all the points it stands for stay
    within tolerance of the new edge.
    """
    nodes = list(nodes)

    def cost(i):
        a, p, c = nodes[i - 1][0], nodes[i][0], nodes[(i + 1) % len(nodes)][0]
        ahead = (p["x"] - a["x"]) * (c["x"] - p["x"]) + (p["y"] - a["y"]) * (c["y"] - p["y"])
        if abs(_cross(a, p, c)) > 0.176 * ahead:
            return math.inf
        points = nodes[i - 1][1] + nodes[i][1]
        return max(_distance_to_segment(q, a, c) for q in points)

    costs = [cost(i) for i in range(len(nodes))]
    while len(nodes) > 3:
        i = min(range(len(nodes)), key=costs.__getitem__)
        if costs[i] > tolerance:
            break
        # the edge before a corner carries the points dropped from it
        nodes[i - 1] = (nodes[i - 1][0], nodes[i - 1][1] + nodes[i][1])
        del nodes[i], costs[i]
        for j in (i - 2, i - 1, i):
            costs[j % len(nodes)] = cost(j % len(nodes))
    return nodes


def _main_corners(
    ring: List[Dict[str, float]], tolerance: float, step_tolerance: float
) -> List[Dict[str, float]]:
    """The ring without corner detail: roundings and chamfers become sharp corners again.

    An edge shorter than the plot depth (4/3 of the tolerance) is replaced by the point
    where its neighbours meet, or by its middle when it is a step (step_tolerance); corners on a
    nearly straight line are dropped first, and again at the end. No replaced corner is farther than tolerance from
    the result.
    """
    turn = 1.0 if _signed_area(ring) > 0 else -1.0
    limit = 1.6 * tolerance
    nodes = _drop_straight([(p, [p]) for p in ring], 0.1 * tolerance)

    def fits(before, x, after, points, allowed):
        return all(min(_distance_to_segment(p, before, x), _distance_to_segment(p, x, after)) <= allowed for p in points)

    def replacement(i):
        a, b = nodes[i][0], nodes[(i + 1) % len(nodes)][0]
        before, after = nodes[i - 1][0], nodes[(i + 2) % len(nodes)][0]
        points = nodes[i][1] + nodes[(i + 1) % len(nodes)][1]
        turn_a, turn_b = turn * _cross(before, a, b), turn * _cross(a, b, after)
        if turn_a * turn_b <= 0:
            x = _between(a, b, 0.5)
            allowed = step_tolerance
        else:
            allowed = tolerance
            ux, uy, vx, vy = a["x"] - before["x"], a["y"] - before["y"], after["x"] - b["x"], after["y"] - b["y"]
            det = ux * vy - uy * vx
            if abs(det) < 1e-9:
                return None
            t = ((b["x"] - a["x"]) * vy - (b["y"] - a["y"]) * vx) / det
            s = ((b["x"] - a["x"]) * uy - (b["y"] - a["y"]) * ux) / det
            if t < 0 or s > 0:  # the neighbours do not meet beyond this edge
                return None
            x = {"x": a["x"] + t * ux, "y": a["y"] + t * uy}
            if _distance_to_segment(x, a, b) > tolerance:
                return None
        return (x, points) if fits(before, x, after, points, allowed) else None

    kept = set()  # short edges that cannot be replaced
    while len(nodes) > 4:
        best = None
        for i, (a, _) in enumerate(nodes):
            b = nodes[(i + 1) % len(nodes)][0]
            length = math.hypot(b["x"] - a["x"], b["y"] - a["y"])
            if length < limit and (best is None or length < best[0]) and (id(a), id(b)) not in kept:
                best = (length, i)
        if best is None:
            break
        i = best[1]
        new = replacement(i)
        if new is None:
            kept.add((id(nodes[i][0]), id(nodes[(i + 1) % len(nodes)][0])))
            continue
        kept.clear()
        nodes[i] = new
        del nodes[(i + 1) % len(nodes)]

    return [p for p, _ in _drop_straight(nodes, 0.1 * tolerance)]


def _perimeter_plots(
    ring: List[Dict[str, float]], corners: List[Dict[str, float]], inset: List[Dict[str, float]]
) -> List[Tuple[List[Dict[str, float]], List[Dict[str, float]]]] | None:
    """Plots of about 18 m along each edge between two corners.

    Returns (corners on the street, corners on the courtyard) per plot, in ring order.
    The street side is the real block boundary between two side lines. None if a side
    line does not meet the boundary exactly once or the inset leaves the block; without
    that, plots could overlap or reach outside.
    """
    n = len(corners)
    sides = []  # (point on the edge between corners, point on the inset)
    for i in range(n):
        p1, p2, q1, q2 = corners[i], corners[(i + 1) % n], inset[i], inset[(i + 1) % n]
        count = max(1, int(math.hypot(p2["x"] - p1["x"], p2["y"] - p1["y"]) / 18.0))
        sides += [(_between(p1, p2, s / count), _between(q1, q2, s / count)) for s in range(count)]
    following = sides[1:] + sides[:1]
    if corners is ring:
        return [([p1, p2], [q1, q2]) for (p1, q1), (p2, q2) in zip(sides, following)]

    # Extend the side lines outwards until the real boundary lies between inset and outset
    turn = 1.0 if _signed_area(ring) > 0 else -1.0
    depth = min(turn * _cross(corners[i], corners[(i + 1) % n], inset[i])
                / max(1e-9, math.hypot(corners[(i + 1) % n]["x"] - corners[i]["x"],
                                       corners[(i + 1) % n]["y"] - corners[i]["y"])) for i in range(n))
    if depth <= 0:
        return None
    middles = [_between(a, b, 0.5) for a, b in zip(ring, ring[1:] + ring[:1])]
    away = max(min(_distance_to_segment(p, a, b) for a, b in zip(corners, corners[1:] + corners[:1]))
               for p in ring + middles)
    reach = -(1.1 * away / depth + 0.01)
    outset = [_between(p, q, reach) for p, q in zip(corners, inset)]
    if not _inset_is_sound(outset, inset) or _rings_cross(ring, outset) or _rings_cross(ring, inset):
        return None
    if not _is_inside(inset[0], ring) or not _is_inside(ring[0], outset):
        return None

    m = len(ring)
    hits = []
    for p, q in sides:
        o = _between(p, q, reach)
        across = [_cross(o, q, r) for r in ring]
        found = []
        for j in range(m):
            c1, c2 = across[j], across[(j + 1) % m]
            if (c1 > 0) != (c2 > 0):
                at = c1 / (c1 - c2)
                x = _between(ring[j], ring[(j + 1) % m], at)
                if (x["x"] - o["x"]) * (x["x"] - q["x"]) + (x["y"] - o["y"]) * (x["y"] - q["y"]) <= 0:
                    found.append((j + at, x))
        if len(found) != 1:
            return None
        hits.append(found[0])
    steps = [(b[0] - a[0]) % m for a, b in zip(hits, hits[1:] + hits[:1])]
    if abs(sum(steps) - m) > 1e-6:
        return None

    plots = []
    for (at, start), (_, end), step, (_, q1), (_, q2) in zip(hits, hits[1:] + hits[:1], steps, sides, following):
        street = [start]
        j = math.floor(at) + 1
        while j < at + step:
            street.append(ring[j % m])
            j += 1
        plots.append((street + [end], [q1, q2]))
    return plots


def _segments_cross(a, b, c, d) -> bool:
    return (_cross(a, b, c) > 0) != (_cross(a, b, d) > 0) and (_cross(c, d, a) > 0) != (_cross(c, d, b) > 0)


def _rings_cross(first: List[Dict[str, float]], second: List[Dict[str, float]]) -> bool:
    return any(_segments_cross(a, b, c, d) for a, b in zip(first, first[1:] + first[:1])
               for c, d in zip(second, second[1:] + second[:1]))


def _is_inside(p: Dict[str, float], ring: List[Dict[str, float]]) -> bool:
    inside = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        if (a["y"] > p["y"]) != (b["y"] > p["y"]) and (
                p["x"] < a["x"] + (p["y"] - a["y"]) * (b["x"] - a["x"]) / (b["y"] - a["y"])):
            inside = not inside
    return inside


def point_inside_ring(ring: List[Dict[str, float]]) -> Tuple[float, float]:
    """The mean of the corners, or a point well inside the ring where that is not inside.

    The point is then the middle of a stretch of the interior on a horizontal or
    vertical line; of all such middles the one farthest from the boundary is taken. A
    ring of two parts joined by a line gets a point in one of the parts.
    """
    edges = list(zip(ring, ring[1:] + ring[:1]))

    def clearance(x, y):
        return min(_distance_to_segment({"x": x, "y": y}, a, b) for a, b in edges)

    cx, cy = calculate_ring_centroid(ring)
    # 0.2 m: the centre is written with one decimal and must stay inside
    if len(ring) < 3 or (_is_inside({"x": cx, "y": cy}, ring) and clearance(cx, cy) >= 0.2):
        return cx, cy
    best = (-1.0, cx, cy)
    for along, across in (("x", "y"), ("y", "x")):
        levels = sorted({p[across] for p in ring})
        for low, high in zip(levels, levels[1:]):
            level = (low + high) / 2.0
            meets = sorted(a[along] + (level - a[across]) * (b[along] - a[along]) / (b[across] - a[across])
                           for a, b in edges if (a[across] > level) != (b[across] > level))
            for start, end in zip(meets[::2], meets[1::2]):
                middle = (start + end) / 2.0
                x, y = (middle, level) if along == "x" else (level, middle)
                best = max(best, (clearance(x, y), x, y))
    return best[1], best[2]


def _convex_hull(ring: List[Dict[str, float]]) -> List[Dict[str, float]]:
    points = sorted((p["x"], p["y"]) for p in ring)
    hull = []
    for run in (points, points[::-1]):
        part = []
        for p in run:
            while len(part) > 1 and ((part[-1][0] - part[-2][0]) * (p[1] - part[-2][1])
                                     - (part[-1][1] - part[-2][1]) * (p[0] - part[-2][0])) <= 0:
                part.pop()
            part.append(p)
        hull += part[:-1]
    return [{"x": x, "y": y} for x, y in hull]


def _perimeter_inset(
    ring: List[Dict[str, float]], distance: float, weight: float, convex_share: float
) -> List[Dict[str, float]] | None:
    """Inner boundary of the perimeter plots, one corner per block corner.

    On a convex block (weight 0) the corners move towards the block centre. On a concave
    block (an L or U shape, weight 1) that can leave the block, so the edges are moved
    inwards in parallel by the plot depth. In between, the parallel depth grows from the
    one that gives the plots convex_share of the land, as on the convex block, to the
    full depth, so a slight dent does not change the plan abruptly. At most three
    quarters of the depth at which the plots would meet is used. None if the edges cannot
    be moved at all.
    """
    if weight == 0.0:
        inset = offset_ring_inward(ring, distance)
        if _inset_is_sound(ring, inset):
            return inset

    def moved(by):
        inset = _parallel_inset(ring, by)
        return inset if inset is not None and _inset_is_sound(ring, inset) else None

    def bisect(high, holds):
        """The largest depth up to high for which holds() is true."""
        if holds(high):
            return high
        low = 0.0
        for _ in range(20):
            middle = (low + high) / 2.0
            low, high = (middle, high) if holds(middle) else (low, middle)
        return low

    limit = 0.75 * bisect(distance / 0.75, lambda by: moved(by) is not None)
    if limit <= 1e-3 * distance:
        return None
    if weight < 1.0:
        area = calculate_polygon_area(ring)
        same = bisect(limit, lambda by: 1.0 - calculate_polygon_area(moved(by) or []) / area <= convex_share)
        limit = min(limit, same + (distance - same) * weight)
    return moved(limit)


def _cross(a: Dict[str, float], b: Dict[str, float], c: Dict[str, float]) -> float:
    return (b["x"] - a["x"]) * (c["y"] - a["y"]) - (b["y"] - a["y"]) * (c["x"] - a["x"])


def _signed_area(ring: List[Dict[str, float]]) -> float:
    return sum(_cross(ring[0], a, b) for a, b in zip(ring[1:], ring[2:])) / 2.0


def _parallel_inset(ring: List[Dict[str, float]], distance: float) -> List[Dict[str, float]] | None:
    """The ring with every edge moved inwards by distance."""
    turn = 1.0 if _signed_area(ring) > 0 else -1.0
    inset = []
    for i, p in enumerate(ring):
        before, after = ring[i - 1], ring[(i + 1) % len(ring)]
        l1 = math.hypot(p["x"] - before["x"], p["y"] - before["y"])
        l2 = math.hypot(after["x"] - p["x"], after["y"] - p["y"])
        if l1 == 0 or l2 == 0:
            return None
        n1 = (-turn * (p["y"] - before["y"]) / l1, turn * (p["x"] - before["x"]) / l1)
        n2 = (-turn * (after["y"] - p["y"]) / l2, turn * (after["x"] - p["x"]) / l2)
        spread = 1.0 + n1[0] * n2[0] + n1[1] * n2[1]
        if spread < 0.05:  # nearly a needle: the moved edges meet far away
            return None
        inset.append({"x": p["x"] + distance * (n1[0] + n2[0]) / spread,
                      "y": p["y"] + distance * (n1[1] + n2[1]) / spread})
    return inset


def _inset_is_sound(ring: List[Dict[str, float]], inset: List[Dict[str, float]]) -> bool:
    """True if the plots between ring and inset, and the inset, cover the block once.

    Their winding numbers add up to that of the block. When none of them is negative,
    every point of the block therefore lies in exactly one of them and no point
    outside does.
    """
    turn = 1.0 if _signed_area(ring) > 0 else -1.0
    n = len(ring)
    if turn * _signed_area(inset) <= 0:
        return False
    for i in range(n):
        p1, p2, q1, q2 = ring[i], ring[(i + 1) % n], inset[i], inset[(i + 1) % n]
        # Two triangles, both turning like the block
        if turn * _cross(p1, p2, q2) < 0 or turn * _cross(p1, q2, q1) < 0:
            return False
        for j in range(i + 2, n - (i == 0)):
            r1, r2 = inset[j], inset[(j + 1) % n]
            if (_cross(q1, q2, r1) > 0) != (_cross(q1, q2, r2) > 0) and (
                    _cross(r1, r2, q1) > 0) != (_cross(r1, r2, q2) > 0):
                return False
    return True


def subdivide_organic(
    ring: List[Dict[str, float]],
    min_area: float = 180.0,
    randomness: float = 0.40,
    target_plot_count: int = 8,
) -> List[List[Dict[str, float]]]:
    """Subdivides a block into irregular organic plots using recursive splits
    with randomized split positions and varying frontage widths.

    Produces a medieval-style fabric with varied plot sizes and non-uniform boundaries.
    The plots cover the whole block without overlapping.
    Uses a simplified recursive bisection that splits along varying axes.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_area * 2.0 or len(ring) < 3:
        return [ring]

    # Deterministic LCG seeded from ring geometry (B311 compliant)
    cx, cy = calculate_ring_centroid(ring)
    _state = int(cx * 1000 + cy * 100 + total_area) & 0x7FFFFFFF
    def _lcg_random():
        nonlocal _state
        _state = (_state * 1103515245 + 12345) & 0x7FFFFFFF
        return _state / 0x7FFFFFFF

    def _recursive_split(poly_ring: List[Dict[str, float]], depth: int = 0) -> List[List[Dict[str, float]]]:
        area = calculate_polygon_area(poly_ring)
        if area < min_area * 1.6 or depth > 5:
            return [poly_ring]

        n = len(poly_ring)
        if n < 4:
            return [poly_ring]

        # Find the longest edge
        best_i, best_len = 0, -1.0
        for i in range(n):
            p1 = poly_ring[i]
            p2 = poly_ring[(i + 1) % n]
            d = math.hypot(p2["x"] - p1["x"], p2["y"] - p1["y"])
            if d > best_len:
                best_len = d
                best_i = i

        if best_len < 6.0:
            return [poly_ring]

        # Split position along the longest edge (with randomness)
        split_t = 0.3 + _lcg_random() * randomness  # 0.3–0.7 range
        p_a = poly_ring[best_i]
        p_b = poly_ring[(best_i + 1) % n]
        split_pt = {
            "x": p_a["x"] + split_t * (p_b["x"] - p_a["x"]),
            "y": p_a["y"] + split_t * (p_b["y"] - p_a["y"]),
        }

        # Find the opposite edge (the one closest to the split point's opposite)
        opposite_i = (best_i + n // 2) % n
        p_c = poly_ring[opposite_i]
        p_d = poly_ring[(opposite_i + 1) % n]

        # Target point on opposite edge (with independent randomness)
        opp_t = 0.3 + _lcg_random() * randomness
        opp_pt = {
            "x": p_c["x"] + opp_t * (p_d["x"] - p_c["x"]),
            "y": p_c["y"] + opp_t * (p_d["y"] - p_c["y"]),
        }

        # Cut along the line split_pt -> opp_pt. Both sides come from the same
        # cut, so they never overlap and their areas sum to the parent's.
        dx, dy = opp_pt["x"] - split_pt["x"], opp_pt["y"] - split_pt["y"]
        side = [(pt["x"] - split_pt["x"]) * dy - (pt["y"] - split_pt["y"]) * dx for pt in poly_ring]
        left_ring, _ = _clip_ring(poly_ring, side, 0.0, keep_below=True)
        right_ring, _ = _clip_ring(poly_ring, side, 0.0, keep_below=False)

        # A split that leaves a sliver is not made: its land stays in the plot.
        if min(calculate_polygon_area(left_ring), calculate_polygon_area(right_ring)) < min_area * 0.35:
            return [poly_ring]

        results = []
        results.extend(_recursive_split(left_ring, depth + 1))
        results.extend(_recursive_split(right_ring, depth + 1))
        return results

    return _recursive_split(ring)


def subdivide_radial(
    ring: List[Dict[str, float]],
    num_sectors: int = 8,
    inner_radius_ratio: float = 0.15,
    min_lot_area: float = 200.0,
) -> List[List[Dict[str, float]]]:
    """Subdivides a block into radial (pie-slice) plots emanating from the centroid.

    Creates a small central plaza/courtyard (inner radius) with radiating plots.
    The outer radius is computed as the minimum distance from centroid to ring edges
    so that all plots stay within the block. The plaza and the land outside that
    circle (the corners of the block) are not returned as plots. On a block whose
    centre lies outside it (a U shape), or with no room for the sectors, the block is
    split by frontage instead.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_lot_area * 3.0 or len(ring) < 3:
        return [ring]

    cx, cy = calculate_ring_centroid(ring)
    if not _is_inside({"x": cx, "y": cy}, ring):
        return subdivide_parcel_block(ring, min_lot_area=min_lot_area)

    # Compute outer radius as the minimum distance from centroid to any edge
    # so radial plots stay fully inside the block
    n = len(ring)
    outer_r = float("inf")
    for i in range(n):
        p1 = ring[i]
        p2 = ring[(i + 1) % n]
        # Distance from centroid to edge p1→p2
        edge_dx = p2["x"] - p1["x"]
        edge_dy = p2["y"] - p1["y"]
        edge_len_sq = edge_dx * edge_dx + edge_dy * edge_dy
        if edge_len_sq < 1e-9:
            dist = math.hypot(cx - p1["x"], cy - p1["y"])
        else:
            t = max(0.0, min(1.0, ((cx - p1["x"]) * edge_dx + (cy - p1["y"]) * edge_dy) / edge_len_sq))
            proj_x = p1["x"] + t * edge_dx
            proj_y = p1["y"] + t * edge_dy
            dist = math.hypot(cx - proj_x, cy - proj_y)
        outer_r = min(outer_r, dist)

    if outer_r <= 0 or outer_r == float("inf"):
        return [ring]

    inner_r = max(2.0, outer_r * inner_radius_ratio)

    angle_step = 2.0 * math.pi / num_sectors
    sublots = []
    for i in range(num_sectors):
        a0 = i * angle_step
        a1 = (i + 1) * angle_step

        p1 = {"x": cx + inner_r * math.cos(a0), "y": cy + inner_r * math.sin(a0)}
        p2 = {"x": cx + inner_r * math.cos(a1), "y": cy + inner_r * math.sin(a1)}
        p3 = {"x": cx + outer_r * math.cos(a1), "y": cy + outer_r * math.sin(a1)}
        p4 = {"x": cx + outer_r * math.cos(a0), "y": cy + outer_r * math.sin(a0)}

        lot_ring = [p1, p2, p3, p4]
        if calculate_polygon_area(lot_ring) >= min_lot_area * 0.4:
            sublots.append(lot_ring)

    return sublots if sublots else subdivide_parcel_block(ring, min_lot_area=min_lot_area)


def subdivide_hybrid(
    ring: List[Dict[str, float]],
    perimeter_depth_ratio: float = 0.25,
    interior_strategy: str = "grid",
    interior_grid_width: float = 22.0,
    min_lot_area: float = 200.0,
) -> List[List[Dict[str, float]]]:
    """Subdivides a block using a hybrid approach: perimeter plots along edges
    plus interior plots using a secondary strategy (grid or organic).

    Creates a rich, varied fabric — perimeter for street-facing continuity,
    interior for density or courtyard clusters. The interior grid is parallel to the
    longest edge of the block. The plots cover the block without overlapping; only an
    interior too small for plots stays an open courtyard.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_lot_area * 4.0 or len(ring) < 4:
        return [ring]

    # Step 1: Extract perimeter plots
    side_est = math.sqrt(total_area)
    laid_out = _perimeter_layout(ring, perimeter_depth_ratio * side_est * 0.45, min_lot_area * 0.3)
    inset = laid_out[1] if laid_out else []
    inset_area = calculate_polygon_area(inset)

    perimeter_plots = subdivide_perimeter(ring, perimeter_depth_ratio, min_lot_area)

    # Step 2: Subdivide interior using secondary strategy
    if inset_area >= min_lot_area * 1.5 and len(inset) >= 3:
        if interior_strategy == "grid":
            interior_plots = _grid_plots(inset, _grid_axis(ring), interior_grid_width, interior_grid_width, min_lot_area)
        elif interior_strategy == "organic":
            interior_plots = subdivide_organic(inset, min_lot_area, randomness=0.30)
        else:
            interior_plots = [inset]
    else:
        interior_plots = []

    all_plots = perimeter_plots + interior_plots
    return all_plots if all_plots else [ring]


# ==========================================
# UNIFIED SUBDIVISION DISPATCHER
# ==========================================

SUBDIVISION_STRATEGIES = {
    "frontage": subdivide_parcel_block,
    "grid": subdivide_grid,
    "perimeter": subdivide_perimeter,
    "organic": subdivide_organic,
    "radial": subdivide_radial,
    "hybrid": subdivide_hybrid,
}


def subdivide_parcel_block_strategy(
    ring: List[Dict[str, float]],
    strategy: str = "frontage",
    **params: Any,
) -> List[List[Dict[str, float]]]:
    """Unified entry point for all subdivision strategies.

    Args:
        ring: Polygon ring as list of {"x": float, "y": float} dicts.
        strategy: One of "frontage", "grid", "perimeter", "organic", "radial", "hybrid".
        **params: Strategy-specific parameters (see STRATEGY_PARAM_DEFAULTS in block_typologies.py).

    Returns:
        List of sub-lot polygon rings.
    """
    strategy_fn = SUBDIVISION_STRATEGIES.get(strategy, subdivide_parcel_block)
    ring = clean_ring(ring)

    # Filter params to only those accepted by the strategy function
    import inspect
    try:
        sig = inspect.signature(strategy_fn)
        valid_params = {k: v for k, v in params.items() if k in sig.parameters}
    except (ValueError, TypeError):
        valid_params = params

    return strategy_fn(ring, **valid_params)
