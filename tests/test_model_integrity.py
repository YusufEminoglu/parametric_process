"""Property tests for the 3.3.0 model and solver corrections.

Each test pins the property a defect violated, so it fails on the code that
had the defect: the documented direction of a model term, the continuity of
a score at a zoning limit, the unit-independence of a distance, the validity
of an exported file format, and the origin check of the local server.
"""
import json
import math
import random
import unittest
import urllib.error
import urllib.request

from parametric_process.district_engine import evaluate_building_coupling
from parametric_process.nsga2_engine import (
    ProcessIndividual,
    TYPOLOGIES,
    _LCG,
    _rng,
    create_random_genotype,
    environmental_selection_spea2,
    evaluate_phenotype,
    export_to_cityjson,
    mutate_genotype,
    repair_genotype,
    run_moead_optimization,
    run_spea2_optimization,
)
from parametric_process.ppud_pipeline import PpudPipeline, run_ppud_pipeline
from parametric_process.procedural_grammar import (
    calculate_polygon_area, subdivide_parcel_block, subdivide_parcel_block_strategy)
from parametric_process.server import ParametricProcessServer


def _ind(name, fitness):
    ind = ProcessIndividual(name, {})
    ind.fitness_vector = list(fitness)
    ind.metrics = {"constraint_penalty": 0.0}
    return ind


class RandomGeneratorTests(unittest.TestCase):
    def test_random_never_reaches_one(self):
        # Put the generator one step before its largest state; random() used
        # to return exactly 1.0 there and choice() indexed past the end.
        a, c, m = 1103515245, 12345, 2 ** 31
        rng = _LCG(1)
        rng._state = ((0x7FFFFFFF - c) * pow(a, -1, m)) % m
        value = rng.random()
        self.assertLess(value, 1.0)
        rng._state = ((0x7FFFFFFF - c) * pow(a, -1, m)) % m
        self.assertIn(rng.choice(["a", "b", "c"]), ["a", "b", "c"])


def _ring(*points):
    return [{"x": float(x), "y": float(y)} for x, y in points]


class FrontageSubdivisionTests(unittest.TestCase):
    def test_lots_cover_the_block(self):
        # 50 x 20 m: two frontages of 25 m, two lots of 500 m2 (the lots used to cover 400 of 1,000 m2)
        lots = subdivide_parcel_block(_ring((0, 0), (50, 0), (50, 20), (0, 20)))
        self.assertEqual([round(calculate_polygon_area(lot), 6) for lot in lots], [500.0, 500.0])

    def test_lots_cover_oblique_and_concave_blocks(self):
        trapezoid = _ring((0, 0), (90, 30), (70, 70), (5, 45))
        l_block = _ring((0, 0), (120, 0), (120, 40), (40, 40), (40, 120), (0, 120), (0, 0))
        for ring in (trapezoid, list(reversed(trapezoid)), l_block):
            lots = subdivide_parcel_block(ring)
            self.assertGreater(len(lots), 1)
            self.assertAlmostEqual(sum(map(calculate_polygon_area, lots)), calculate_polygon_area(ring), places=6)

    def test_narrow_ends_give_fewer_lots_instead_of_lost_land(self):
        # a triangle: six strips would leave an end of 1/36 of the area
        ring = _ring((0, 0), (120, 0), (0, 30))
        lots = subdivide_parcel_block(ring)
        self.assertGreaterEqual(min(map(calculate_polygon_area, lots)), 125.0)
        self.assertAlmostEqual(sum(map(calculate_polygon_area, lots)), 1800.0, places=6)


def _turned(ring, degrees, x0=500000.0, y0=4250000.0):
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return [{"x": x0 + p["x"] * c - p["y"] * s, "y": y0 + p["x"] * s + p["y"] * c} for p in ring]


class OrganicSubdivisionTests(unittest.TestCase):
    def test_plots_cover_the_block_without_overlap(self):
        # The plots covered 14 % of this block, and with a closed ring they overlapped
        blocks = {
            "rectangle": _ring((0, 0), (120, 0), (120, 80), (0, 80)),
            "closed rectangle": _ring((0, 0), (120, 0), (120, 80), (0, 80), (0, 0)),
            "trapezoid": _ring((0, 0), (90, 30), (70, 70), (5, 45)),
            "l-block": _ring((0, 0), (120, 0), (120, 40), (40, 40), (40, 120), (0, 120)),
        }
        for name, block in blocks.items():
            for angle in range(0, 180, 15):
                ring = _turned(block, angle)
                plots = subdivide_parcel_block_strategy(ring, "organic")
                self.assertGreater(len(plots), 3, name)
                area = calculate_polygon_area(_turned(block, angle, 0, 0))
                self.assertAlmostEqual(sum(map(calculate_polygon_area, plots)) / area, 1.0, places=4, msg=f"{name} {angle}")
                self.assertGreater(min(map(calculate_polygon_area, plots)), 180 * 0.35 - 0.1, name)

    def test_no_point_lies_in_two_plots(self):
        block = _ring((0, 0), (120, 0), (120, 80), (0, 80), (0, 0))
        plots = subdivide_parcel_block_strategy(block, "organic")

        def inside(ring, x, y):
            hit = False
            for a, b in zip(ring, ring[1:] + ring[:1]):
                if (a["y"] > y) != (b["y"] > y) and x < a["x"] + (y - a["y"]) * (b["x"] - a["x"]) / (b["y"] - a["y"]):
                    hit = not hit
            return hit

        counts = {sum(inside(p, i * 2 + 1.013, j * 2 + 1.017) for p in plots) for i in range(60) for j in range(40)}
        self.assertEqual(counts, {1})


def _inside(ring, x, y):
    hit = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        if (a["y"] > y) != (b["y"] > y) and x < a["x"] + (y - a["y"]) * (b["x"] - a["x"]) / (b["y"] - a["y"]):
            hit = not hit
    return hit


class GridAndHybridSubdivisionTests(unittest.TestCase):
    BLOCKS = {
        "rectangle": _ring((0, 0), (120, 0), (120, 80), (0, 80)),
        "l-block": _ring((0, 0), (120, 0), (120, 40), (40, 40), (40, 120), (0, 120)),
    }

    def _assert_covered_once(self, block, plots, angle, courtyard=False):
        """Every sample point inside the block lies in one plot, every point outside in none."""
        c, s = math.cos(math.radians(-angle)), math.sin(math.radians(-angle))
        # back to the unturned block, where the sample points are
        plots = [[{"x": (p["x"] - 5e5) * c - (p["y"] - 4.25e6) * s,
                   "y": (p["x"] - 5e5) * s + (p["y"] - 4.25e6) * c} for p in plot] for plot in plots]
        for i in range(-10, 46):
            for j in range(-10, 46):
                x, y = i * 4 + 1.013, j * 4 + 1.517
                hits = sum(_inside(plot, x, y) for plot in plots)
                if courtyard:
                    self.assertLessEqual(hits, int(_inside(block, x, y)), (x, y))
                else:
                    self.assertEqual(hits, int(_inside(block, x, y)), (x, y))

    def test_plots_cover_turned_blocks_once(self):
        for name, block in self.BLOCKS.items():
            for strategy in ("grid", "hybrid"):
                for angle in (0, 17, 30, 45, 60, 90, 133):
                    with self.subTest(block=name, strategy=strategy, angle=angle):
                        plots = subdivide_parcel_block_strategy(_turned(block, angle), strategy)
                        self.assertGreater(len(plots), 6)
                        total = sum(map(calculate_polygon_area, plots))
                        self.assertAlmostEqual(total / calculate_polygon_area(block), 1.0, places=4)
                        self._assert_covered_once(block, plots, angle)
                        self.assertGreater(min(map(calculate_polygon_area, plots)), 59.9)

    def test_perimeter_plots_stay_inside_a_concave_block(self):
        block = self.BLOCKS["l-block"]
        for angle in (0, 30, 133):
            plots = subdivide_parcel_block_strategy(_turned(block, angle), "perimeter")
            self._assert_covered_once(block, plots, angle, courtyard=True)

    def test_blocks_parallel_to_the_map_keep_their_grid(self):
        # six columns of 20 m in two rows of 40 m; four columns in four rows of 30 m
        for width, height, columns, rows in ((120, 80, 6, 2), (80, 120, 4, 4)):
            block = _ring((0, 0), (width, 0), (width, height), (0, height))
            w, h = width / columns, height / rows
            expected = {frozenset((x, y) for x in (c * w, c * w + w) for y in (r * h, r * h + h))
                        for c in range(columns) for r in range(rows)}
            plots = subdivide_parcel_block_strategy(block, "grid")
            self.assertEqual({frozenset((round(p["x"], 6), round(p["y"], 6)) for p in plot) for plot in plots}, expected)

    def test_pipeline_plot_area_does_not_exceed_a_turned_block(self):
        # 2,000 m2: at 60 degrees the plots added up to 3,775 m2 (grid) and 3,261 m2 (hybrid)
        for strategy in ("grid", "hybrid"):
            for angle in (0, 30, 60):
                block = _turned(_ring((0, 0), (50, 0), (50, 40), (0, 40)), angle)
                plots = PpudPipeline(seed=1).stage1_plot_layout(block, strategy=strategy)
                self.assertAlmostEqual(sum(p["area_m2"] for p in plots), 2000.0, delta=1.0, msg=f"{strategy} {angle}")


class StrategyDefaultsTests(unittest.TestCase):
    def test_a_small_block_does_not_change_the_next_one(self):
        # A 25 x 20 m block falls back to frontage lots of its own width; that width stayed as the default
        block = _ring((0, 0), (80, 0), (80, 60), (0, 60))
        before = [p["ring"] for p in PpudPipeline(seed=1).stage1_plot_layout(block, strategy="frontage")]
        PpudPipeline(seed=1).stage1_plot_layout(_ring((0, 0), (25, 0), (25, 20), (0, 20)), strategy="grid")
        after = [p["ring"] for p in PpudPipeline(seed=1).stage1_plot_layout(block, strategy="frontage")]
        self.assertEqual(before, after)


U_BLOCK = _ring((0, 0), (120, 0), (120, 90), (80, 90), (80, 35), (40, 35), (40, 90), (0, 90))


def _cut_corners(ring, radius, steps):
    """The ring with every corner rounded in ``steps`` pieces, or chamfered with one."""
    out = []
    for before, p, after in zip(ring[-1:] + ring[:-1], ring, ring[1:] + ring[:1]):
        la = math.hypot(before["x"] - p["x"], before["y"] - p["y"])
        lb = math.hypot(after["x"] - p["x"], after["y"] - p["y"])
        r = min(radius, 0.4 * la, 0.4 * lb)
        for k in range(steps + 1):  # a quadratic curve between the two tangent points
            t = k / steps
            wa, wb = (1 - t) ** 2 * r / la, t ** 2 * r / lb
            out.append({axis: p[axis] + wa * (before[axis] - p[axis]) + wb * (after[axis] - p[axis]) for axis in "xy"})
    return out


class IrregularBlockTests(unittest.TestCase):
    def _random_blocks(self, rng):
        w, h, a, b = rng.uniform(100, 200), rng.uniform(90, 180), rng.uniform(35, 50), rng.uniform(35, 45)
        yield "rectangle", _ring((0, 0), (w, 0), (w, h), (0, h))
        yield "L", _ring((0, 0), (w, 0), (w, b), (a, b), (a, h), (0, h))
        w += 40
        yield "U", _ring((0, 0), (w, 0), (w, h), (w - a, h), (w - a, b), (a, b), (a, h), (0, h))
        yield "T", _ring((0, h - b), (45, h - b), (45, 0), (45 + a, 0), (45 + a, h - b), (w, h - b), (w, h), (0, h))
        yield "notched", _ring((0, 0), (w, 0), (w, h), (80, h), (80, h - 9), (62, h - 9), (62, h), (0, h))
        yield "star", _ring(*[(rng.uniform(45, 85) * math.cos(k * 0.7), rng.uniform(45, 85) * math.sin(k * 0.7))
                              for k in range(9)])

    def test_plots_stay_inside_and_depth_does_not_depend_on_corner_detail(self):
        rng = random.Random(5)
        for _ in range(8):
            angle = rng.uniform(0, 180)
            for name, block in self._random_blocks(rng):
                sharp = {}
                for detail, ring in (("sharp", block), ("rounded", _cut_corners(block, 5, 6)),
                                     ("chamfered", _cut_corners(block, 0.5, 1)),
                                     ("repeated", [p for p in block for _ in (0, 1)])):
                    area = calculate_polygon_area(ring)
                    for strategy in ("perimeter", "hybrid", "grid", "radial"):
                        with self.subTest(block=name, detail=detail, strategy=strategy, angle=angle):
                            plots = subdivide_parcel_block_strategy(_turned(ring, angle), strategy)
                            local = [_turned([{"x": p["x"] - 5e5, "y": p["y"] - 4.25e6} for p in plot], -angle, 0, 0)
                                     for plot in plots]
                            for i in range(-6, 18):
                                for j in range(-6, 15):
                                    x, y = i * 13 + 1.013, j * 13 + 2.517
                                    self.assertLessEqual(sum(_inside(p, x, y) for p in local), int(_inside(ring, x, y)))
                            cover = sum(map(calculate_polygon_area, plots)) / area
                            if strategy in ("hybrid", "grid"):
                                self.assertAlmostEqual(cover, 1.0, places=3)
                            if strategy == "perimeter":
                                self.assertAlmostEqual(cover, sharp.setdefault(strategy, cover), delta=0.06)

    def test_points_on_straight_sides_and_direction_keep_the_plan(self):
        block = _ring((0, 0), (120, 0), (120, 80), (0, 80))
        for step in (10, 5):
            dense = []
            for a, b in zip(block, block[1:] + block[:1]):
                n = round(math.hypot(b["x"] - a["x"], b["y"] - a["y"]) / step)
                dense += [{axis: a[axis] + (b[axis] - a[axis]) * k / n for axis in "xy"} for k in range(n)]
            for ring in (dense, dense[::-1]):
                for strategy, count in (("perimeter", 20), ("hybrid", 32), ("frontage", 6), ("grid", 12)):
                    plots = subdivide_parcel_block_strategy(_turned(ring, 21), strategy)
                    self.assertEqual(len(plots), count, (strategy, step))
                    if strategy == "perimeter":
                        self.assertAlmostEqual(sum(map(calculate_polygon_area, plots)) / 9600, 0.333, places=3)

    def test_perimeter_cover_changes_gradually_with_a_dent(self):
        # a dent of 1 m gave 48 % instead of 33 %
        covers = []
        for dent in range(0, 21):
            ring = _ring((0, 0), (60, dent), (120, 0), (120, 80), (0, 80))
            both = [sum(map(calculate_polygon_area, subdivide_parcel_block_strategy(r, "perimeter")))
                    / calculate_polygon_area(ring) for r in (ring, ring[::-1])]
            self.assertAlmostEqual(*both, places=6)
            covers.append(both[0])
        self.assertLess(max(abs(a - b) for a, b in zip(covers, covers[1:])), 0.04, covers)

    def test_repeated_corner_keeps_the_plan(self):
        clean = _ring((0, 0), (120, 0), (120, 80), (0, 80))
        double = _ring((0, 0), (120, 0), (120, 80), (120, 80), (0, 80))
        for strategy, count in (("perimeter", 20), ("hybrid", 32), ("grid", 12), ("radial", 8), ("frontage", 6)):
            plots = subdivide_parcel_block_strategy(double, strategy)
            self.assertEqual(len(plots), count, strategy)
            self.assertEqual(plots, subdivide_parcel_block_strategy(clean, strategy))

    def test_radial_uses_frontage_when_the_centre_is_outside(self):
        plots = subdivide_parcel_block_strategy(U_BLOCK, "radial")
        self.assertGreater(len(plots), 1)
        self.assertAlmostEqual(sum(map(calculate_polygon_area, plots)), 8600.0, places=6)

    def test_plot_centre_lies_inside_the_plot(self):
        plots = PpudPipeline(seed=1).stage1_plot_layout(U_BLOCK, strategy="frontage", strategy_params={"target_frontage": 200.0})
        self.assertEqual(len(plots), 1)
        self.assertTrue(_inside(U_BLOCK, plots[0]["centroid_x"], plots[0]["centroid_y"]), plots[0])

    def test_plot_centres_of_split_plots_lie_inside(self):
        # A cut through the arms of a block gives plots of two parts joined by a line;
        # their centre could lie on that line or on the edge of the plot.
        rng = random.Random(5)
        for _ in range(8):
            for name, block in self._random_blocks(rng):
                for strategy in ("frontage", "organic"):
                    pipeline = PpudPipeline(seed=1)
                    for plot in pipeline.stage1_plot_layout(block, strategy):
                        x, y = plot["centroid_x"], plot["centroid_y"]
                        around = [_inside(plot["ring"], x + dx, y + dy) for dx in (-0.04, 0.04) for dy in (-0.04, 0.04)]
                        self.assertTrue(all(around), (name, strategy, x, y))

    def test_pipeline_reports_the_plots_over_the_limit(self):
        # 32 hybrid plots on 9,600 m2; PerimeterBlock keeps the 12 largest
        result = run_ppud_pipeline(_ring((0, 0), (120, 0), (120, 80), (0, 80)), "hybrid", seed=1)
        summary = result["summary"]
        self.assertEqual((summary["plot_count"], summary["dropped_plot_count"]), (12, 20))
        self.assertAlmostEqual(summary["total_area_m2"] + summary["dropped_area_m2"], 9600.0, delta=2.0)
        self.assertAlmostEqual(summary["dropped_area_share"], summary["dropped_area_m2"] / 9600.0, places=3)


class LotCentreTests(unittest.TestCase):
    def test_a_closed_ring_does_not_count_its_first_corner_twice(self):
        # 80 x 60 m in lots of 20 x 60 m: the first centre is (10, 30), it was (8, 24)
        closed = _ring((0, 0), (80, 0), (80, 60), (0, 60), (0, 0))
        plots = PpudPipeline(seed=1).stage1_plot_layout(closed, strategy="frontage")
        centres = [(p["centroid_x"], p["centroid_y"]) for p in plots]
        self.assertEqual(centres, [(10.0, 30.0), (30.0, 30.0), (50.0, 30.0), (70.0, 30.0)])


class PpudSeedTests(unittest.TestCase):
    def _plan(self, seed):
        result = run_ppud_pipeline(_ring((0, 0), (80, 0), (80, 60), (0, 60)), "grid", seed=seed)
        return [cp["genotype"] for cp in result["stage2_configured"]]

    def test_the_same_seed_gives_the_same_plan(self):
        self.assertEqual(self._plan(42), self._plan(42))

    def test_another_seed_gives_another_plan(self):
        self.assertNotEqual(self._plan(42), self._plan(43))


class PhenotypeDirectionTests(unittest.TestCase):
    def test_wind_along_the_axis_ventilates_better_than_across_it(self):
        genotype = {"setback": 3.0, "floors": 4, "typology": "Slab", "usage": "MixedUse",
                    "roof_style": "Flat", "scale_x": 1.0, "scale_y": 1.0, "floor_height": 3.0}
        aligned = evaluate_phenotype(genotype, 1200.0, sim_params={"wind_deg": 0.0})
        across = evaluate_phenotype(genotype, 1200.0, sim_params={"wind_deg": 90.0})
        self.assertGreater(aligned["wind_ventilation"], across["wind_ventilation"])

    def test_breaking_the_far_never_raises_the_composite_score(self):
        for typology in TYPOLOGIES:
            genotype = {"setback": 2.0, "floors": 6, "typology": typology, "usage": "MixedUse",
                        "roof_style": "Flat", "scale_x": 1.0, "scale_y": 1.0, "floor_height": 3.0}
            far = evaluate_phenotype(genotype, 1000.0, max_bcr=1.0, max_far=100.0,
                                     max_height=100.0)["far"]
            compliant = evaluate_phenotype(genotype, 1000.0, max_bcr=1.0, max_far=far + 0.02,
                                           max_height=100.0)
            violating = evaluate_phenotype(genotype, 1000.0, max_bcr=1.0, max_far=far - 0.02,
                                           max_height=100.0)
            self.assertGreater(violating["constraint_penalty"], 0.0)
            self.assertLessEqual(violating["planx_score"], compliant["planx_score"], typology)


class OperatorTests(unittest.TestCase):
    def test_floor_height_is_mutated(self):
        _rng.seed(7)
        genotype = create_random_genotype()
        seen = {mutate_genotype(genotype, mutation_rate=1.0)["floor_height"] for _ in range(40)}
        self.assertGreater(len(seen), 1)
        self.assertTrue(all(2.8 <= value <= 4.2 for value in seen))

    def test_repair_satisfies_every_zoning_limit(self):
        _rng.seed(11)
        for _ in range(200):
            genotype = create_random_genotype()
            repaired = repair_genotype(genotype, 1500.0, max_bcr=0.4, max_far=1.6, max_height=15.0)
            metrics = evaluate_phenotype(repaired, 1500.0, max_bcr=0.4, max_far=1.6, max_height=15.0)
            self.assertLessEqual(metrics["height_m"], 15.0)
            self.assertLessEqual(metrics["bcr"], 0.4)
            self.assertLessEqual(metrics["far"], 1.6)
            self.assertEqual(metrics["constraint_penalty"], 0.0)

    def test_unknown_objective_is_an_error_not_a_zero(self):
        ind = ProcessIndividual("x", create_random_genotype())
        with self.assertRaises(ValueError):
            ind.evaluate(1000.0, [{"name": "gfaa", "direction": "max"}])


class SolverOutputTests(unittest.TestCase):
    def test_spea2_truncation_does_not_depend_on_units(self):
        # A non-dominated set larger than the archive: truncation must keep the
        # same members whether the second objective is in units or millions.
        xs = [0.0, 10.0, 20.0, 30.0, 60.0, 90.0, 100.0]
        ys = [1.0, 0.9, 0.5, 0.45, 0.4, 0.05, 0.0]

        def kept(scale):
            pop = [_ind(f"p{i}", (x, y * scale)) for i, (x, y) in enumerate(zip(xs, ys))]
            return sorted(ind.id for ind in environmental_selection_spea2(pop, 4))

        self.assertEqual(kept(1.0), kept(1e3))
        self.assertEqual(kept(1.0), kept(1e6))

    def test_spea2_reports_pareto_ranks(self):
        result = run_spea2_optimization(1200.0, pop_size=10, generations=3, seed=5)
        self.assertTrue(result["pareto_solutions"])
        self.assertTrue(all(sol["rank"] >= 1 for sol in result["all_solutions"]))
        self.assertTrue(all(sol["rank"] == 1 for sol in result["pareto_solutions"]))

    def test_moead_reports_each_design_once(self):
        result = run_moead_optimization(1200.0, pop_size=16, generations=6, seed=3)
        ids = [sol["id"] for sol in result["pareto_solutions"]]
        self.assertEqual(len(ids), len(set(ids)))
        all_ids = [sol["id"] for sol in result["all_solutions"]]
        self.assertEqual(len(all_ids), len(set(all_ids)))


class CityJsonTests(unittest.TestCase):
    def test_export_is_valid_cityjson_1_1(self):
        result = run_spea2_optimization(1200.0, pop_size=6, generations=2, seed=9)
        doc = export_to_cityjson(result["pareto_solutions"])
        self.assertEqual(doc["version"], "1.1")
        self.assertIn("transform", doc)
        self.assertTrue(all(isinstance(c, int) for v in doc["vertices"] for c in v))
        n = len(doc["vertices"])
        for obj in doc["CityObjects"].values():
            geometry = obj["geometry"][0]
            self.assertEqual(geometry["lod"], "1")
            for shell in geometry["boundaries"]:
                for surface in shell:
                    for ring in surface:
                        self.assertTrue(all(0 <= i < n for i in ring))
        # alternatives are laid out side by side, not stacked on one origin
        xs = sorted({v[0] for v in doc["vertices"]})
        if len(doc["CityObjects"]) > 1:
            self.assertGreater(len(xs), 2)


class BuildingCouplingTests(unittest.TestCase):
    def test_shadow_falls_north_of_a_tall_building_at_noon(self):
        buildings = [
            {"x": 0.0, "y": 0.0, "height_m": 6.0},    # low, north
            {"x": 0.0, "y": -20.0, "height_m": 40.0},  # tall, south
        ]
        result = evaluate_building_coupling(buildings, sun_altitude_deg=30.0, sun_azimuth_deg=180.0)
        self.assertGreater(result[0]["shadow_loss_pct"], 0.0)
        self.assertEqual(result[1]["shadow_loss_pct"], 0.0)

    def test_values_are_per_building(self):
        buildings = [
            {"x": 0.0, "y": 0.0, "height_m": 9.0},
            {"x": 8.0, "y": 0.0, "height_m": 30.0},
            {"x": 200.0, "y": 0.0, "height_m": 9.0},
        ]
        result = evaluate_building_coupling(buildings)
        self.assertNotEqual(result[0]["nearest_gap_m"], result[2]["nearest_gap_m"])
        self.assertNotEqual(result[0]["canyon_wind_speed_ms"], result[2]["canyon_wind_speed_ms"])


class ServerOriginTests(unittest.TestCase):
    def setUp(self):
        self.server = ParametricProcessServer(18120, "parametric_process/web")
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()

    def _ppud(self, **extra):
        block = [[0, 0], [80, 0], [80, 60], [0, 60], [0, 0]]
        feature = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [block]}}
        body = json.dumps({"features": [feature, feature], "strategy": "grid", **extra}).encode()
        request = urllib.request.Request(self.base + "/api/ppud/run", data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as response:
            answer = json.loads(response.read())
        self.assertEqual(answer["status"], "ok", answer.get("message"))
        return answer, [[p["genotype"] for p in r["stage2_configured"]] for r in answer["results"]]

    def test_ppud_equal_blocks_get_their_own_plan(self):
        _, (first, second) = self._ppud(seed=42)
        self.assertNotEqual(first, second)

    def test_ppud_seed_repeats_and_no_seed_renews(self):
        self.assertEqual(self._ppud(seed=42)[1], self._ppud(seed=42)[1])
        answer, plans = self._ppud()
        self.assertNotEqual(plans, self._ppud()[1])
        self.assertEqual(plans, self._ppud(seed=answer["seed"])[1])

    def _status(self, path, method="GET", headers=None, body=None):
        request = urllib.request.Request(self.base + path, data=body, headers=headers or {},
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_cross_site_simple_post_is_refused(self):
        # No body: the headers decide, and a body the server never reads can reset the connection
        body = b""
        self.assertEqual(self._status("/sync", "POST", {"Content-Type": "text/plain"}, body), 415)
        self.assertEqual(self._status("/sync", "POST", {
            "Content-Type": "application/json", "Origin": "https://example.com"}, body), 403)

    def test_rebinding_host_is_refused(self):
        self.assertEqual(self._status("/data.geojson", headers={"Host": "attacker.example:80"}), 403)

    def test_own_page_is_served(self):
        self.assertEqual(self._status("/data.geojson"), 200)
        self.assertEqual(self._status("/api/workflow/catalog", headers={
            "Origin": f"http://127.0.0.1:{self.server.port}"}), 200)


if __name__ == "__main__":
    unittest.main()
