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

    inset = _perimeter_inset(ring, inset_distance)
    if inset is None or calculate_polygon_area(inset) < min_lot_area * 0.5:
        # Fallback: use frontage strategy if inset would consume too much
        return subdivide_parcel_block(ring, target_frontage=18.0, min_lot_area=min_lot_area)

    n = len(ring)
    plots = []  # (corners on the street, corners on the courtyard), both in ring order

    def between(a, b, t):
        return {"x": a["x"] + t * (b["x"] - a["x"]), "y": a["y"] + t * (b["y"] - a["y"])}

    for i in range(n):
        p1, p2 = ring[i], ring[(i + 1) % n]
        q1, q2 = inset[i], inset[(i + 1) % n]
        num_splits = max(1, int(math.hypot(p2["x"] - p1["x"], p2["y"] - p1["y"]) / 18.0))
        for s in range(num_splits):
            t0, t1 = s / num_splits, (s + 1) / num_splits
            plots.append(([between(p1, p2, t0), between(p1, p2, t1)],
                          [between(q1, q2, t0), between(q1, q2, t1)]))

    def area(plot):
        return calculate_polygon_area(plot[0] + plot[1][::-1])

    # Join slivers to the smaller neighbour, so that no land is lost
    while len(plots) > 2:
        k = min(range(len(plots)), key=lambda i: area(plots[i]))
        if area(plots[k]) >= min_lot_area * 0.3:
            break
        after = (k + 1) % len(plots)
        first = k if area(plots[after]) <= area(plots[k - 1]) else (k - 1) % len(plots)
        second = (first + 1) % len(plots)
        joined = (plots[first][0] + plots[second][0][1:], plots[first][1] + plots[second][1][1:])
        plots[first] = joined
        del plots[second]

    return [_without_spikes(street + courtyard[::-1]) for street, courtyard in plots]


def _perimeter_inset(ring: List[Dict[str, float]], distance: float) -> List[Dict[str, float]] | None:
    """Inner boundary of the perimeter plots, one corner per block corner.

    The corners move towards the block centre. On a concave block (an L or U shape)
    that can leave the block, so the edges are moved inwards in parallel instead. The
    depth is reduced until the plots between both rings do not overlap; None if there
    is no such depth.
    """
    if _inset_is_sound(ring, inset := offset_ring_inward(ring, distance)):
        return inset
    for _ in range(8):
        inset = _parallel_inset(ring, distance)
        if inset is not None and _inset_is_sound(ring, inset):
            return inset
        distance *= 0.75
    return None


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
    circle (the corners of the block) are not returned as plots.
    """
    total_area = calculate_polygon_area(ring)
    if total_area < min_lot_area * 3.0 or len(ring) < 3:
        return [ring]

    cx, cy = calculate_ring_centroid(ring)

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

    return sublots if sublots else [ring]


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
    inset = _perimeter_inset(ring, perimeter_depth_ratio * side_est * 0.45) or []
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
    ring = open_ring(ring)

    # Filter params to only those accepted by the strategy function
    import inspect
    try:
        sig = inspect.signature(strategy_fn)
        valid_params = {k: v for k, v in params.items() if k in sig.parameters}
    except (ValueError, TypeError):
        valid_params = params

    return strategy_fn(ring, **valid_params)
