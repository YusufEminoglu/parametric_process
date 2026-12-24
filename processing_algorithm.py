# -*- coding: utf-8 -*-
"""QGIS Processing Algorithms for Parametric Process.

Provides headless evolutionary optimization and multi-domain urban physics evaluation directly in QGIS Processing Toolbox.
"""
from __future__ import annotations

import math
import os

from qgis.core import (
    QgsFeature,
    QgsFeatureSink,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterNumber,
    QgsSpatialIndex,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QIcon

from .academic_processing import polygon_parts
from .nsga2_engine import (
    evaluate_phenotype,
    run_nsga2_optimization,
    run_spea2_optimization,
    run_nsga3_optimization,
    run_moead_optimization,
)

PLUGIN_DIR = os.path.dirname(__file__)


def _icon(filename: str) -> QIcon:
    path = os.path.join(PLUGIN_DIR, "icons", filename)
    return QIcon(path) if os.path.exists(path) else QIcon()


def _ring_to_geometry(ring: list) -> QgsGeometry:
    """Convert a plot ring (list of {"x":..., "y":...} dicts) to a QgsGeometry polygon."""
    if not ring or len(ring) < 3:
        return QgsGeometry()
    pts = [QgsPointXY(pt["x"], pt["y"]) for pt in ring]
    # Close the ring
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    return QgsGeometry.fromPolygonXY([pts])


def _plot_geometry(ring: list, block: QgsGeometry) -> QgsGeometry:
    """A generated plot ring as a multipolygon clipped to its parent block.

    Some subdividers join edge points to the block centroid, which on a
    concave block can reach outside it; clipping keeps every plot inside.
    A straight cut through a concave block can leave parts joined only along
    the cut line; makeValid separates them (GEOS refuses the raw ring).
    """
    geom = _ring_to_geometry(ring)
    if geom.isEmpty():
        return geom
    if not geom.isGeosValid():
        geom = polygon_parts(geom.makeValid())
    if block is not None and not block.isEmpty() and not geom.isEmpty():
        # A plot and its block share edges, so the intersection can hold lines too.
        geom = polygon_parts(geom.intersection(block))
    if not geom.isEmpty():
        geom.convertToMultiType()
    return geom


def _largest_exterior_ring(geom: QgsGeometry) -> list:
    """Exterior ring of the largest part, as [{"x", "y"}] dicts ([] if none).

    Taking part 0 of a multipart feature blindly collapses blocks whose first
    part encloses no area; real cadastral data does contain them.
    """
    candidates = []
    if geom.isMultipart():
        for part in geom.asMultiPolygon():
            if part and len(part[0]) >= 3:
                candidates.append(part[0])
    else:
        parts = geom.asPolygon()
        if parts and len(parts[0]) >= 3:
            candidates.append(parts[0])
    if not candidates:
        return []
    best = max(candidates, key=lambda pts: abs(QgsGeometry.fromPolygonXY([pts]).area()))
    return [{'x': pt.x(), 'y': pt.y()} for pt in best]


def _is_null(value) -> bool:
    if value is None:
        return True
    is_null = getattr(value, 'isNull', None)  # QVariant NULL on QGIS 3
    return bool(is_null()) if callable(is_null) else False


def _attr(feature: QgsFeature, name: str, default, cast=float):
    """Field value cast to ``cast``, or ``default`` when the field is absent,
    NULL, unparsable or non-finite.

    ``feature.attribute(name)`` raises KeyError for a missing field, and the
    previous ``str(v).isdigit()`` test read a floors value of 4.0 as invalid
    and silently replaced it by 4 storeys.
    """
    if feature.fields().indexOf(name) < 0:
        return default
    value = feature.attribute(name)
    if _is_null(value):
        return default
    try:
        if cast is int:
            number = float(value)
            return int(round(number)) if math.isfinite(number) else default
        if cast is float:
            number = float(value)
            return number if math.isfinite(number) else default
        text = str(value).strip()
        return text if text else default
    except (TypeError, ValueError):
        return default


def _genotype_from_feature(feature: QgsFeature) -> dict:
    """Read a design genotype from the fields Algorithm 1 writes."""
    return {
        'setback': max(0.0, _attr(feature, 'setback', 3.0)),
        'floors': max(1, _attr(feature, 'floors', 4, int)),
        'typology': _attr(feature, 'typology', 'Tower', str),
        'usage': _attr(feature, 'usage', 'MixedUse', str),
        'roof_style': _attr(feature, 'roof_style', 'Flat', str),
        'scale_x': _attr(feature, 'scale_x', 1.0),
        'scale_y': _attr(feature, 'scale_y', 1.0),
        'floor_height': max(1.0, _attr(feature, 'floor_h', 3.0)),
    }


class ParametricOptimizationAlgorithm(QgsProcessingAlgorithm):
    ICON = "icon_nsga3.png"

    def name(self):
        return 'parametric_optimization'

    def displayName(self):
        return '1. Parametric Multi-Objective Evolutionary Optimization'

    def group(self):
        return 'Urban Analytics'

    def groupId(self):
        return 'urban_analytics'

    def icon(self):
        return _icon(self.ICON)

    def shortHelpString(self):
        return (
            "<h3>1. Parametric Multi-Objective Evolutionary Optimization</h3>"

            "<p><b>Algorithms & theory.</b> Four canonical multi-objective evolutionary "
            "solvers are implemented in pure Python: <b>NSGA-II</b> (Deb, Pratap, Agarwal "
            "& Meyarivan, 2002 — IEEE Trans. Evol. Comp. 6(2):182-197) uses fast "
            "non-dominated sorting (O(MN<sup>2</sup>) per generation) with crowding-"
            "distance archive truncation; <b>NSGA-III</b> (Deb & Jain, 2014 — IEEE Trans. "
            "Evol. Comp. 18(4):577-601) replaces crowding with Das & Dennis systematic "
            "reference-point niching, critical when optimising 5+ objectives where the "
            "Pareto front occupies a high-dimensional manifold; <b>SPEA-2</b> (Zitzler, "
            "Laumanns & Thiele, 2001 — TIK Report 103) computes raw fitness from dominance "
            "strength plus k-th nearest-neighbour density (k = sqrt(N)), producing a finer-"
            "grained archive than NSGA-II; <b>MOEA/D</b> (Zhang & Li, 2007 — IEEE Trans. "
            "Evol. Comp. 11(6):712-731) decomposes the multi-objective problem into N "
            "scalar subproblems using Tchebycheff aggregation with neighbourhood-based "
            "subproblem updates, yielding uniformly distributed Pareto sets even on "
            "disconnected fronts.</p>"

            "<p><b>Constraint handling.</b> Deb's constrained-dominance principle (2000) "
            "is applied: a feasible solution always dominates an infeasible one; between "
            "two infeasible solutions, the one with smaller total constraint violation "
            "(BCR excess + FAR excess + height excess) dominates. This is stricter than "
            "penalty-function approaches because it guarantees that feasible solutions "
            "survive into later generations regardless of objective values.</p>"

            "<p><b>Genotype space.</b> Each individual encodes 8 decision variables: "
            "setback (0-15 m, continuous), floors (1-30, integer), typology (8 nominal "
            "classes: Tower, Slab, Courtyard, L-Shape, U-Shape, PodiumTower, SteppedTower, "
            "MultiBuildingBlock), usage (Residential, Commercial, MixedUse, Civic, Park), "
            "roof style (Flat, Hipped, Gable, Mansard), scale_x (0.35-1.6, continuous), "
            "scale_y (0.35-1.6, continuous), and floor height (2.8-4.2 m, continuous). "
            "Crossover is uniform with arithmetic blend on continuous variables; mutation "
            "is Gaussian perturbation on continuous, random-walk step on integer, uniform "
            "resample on nominal.</p>"

            "<p><b>Objective functions.</b> Default 5-objective formulation: maximise GFA "
            "(gross floor area, m<sup>2</sup>), maximise PlanX composite urban quality "
            "score (0-100, weighted composite of density efficiency, open-space ratio, "
            "wind ventilation, thermal comfort, and pollution dispersion), maximise wind "
            "ventilation (0-100, porosity × alignment factor), maximise ROI percentage, "
            "minimise total lifecycle carbon (kg CO<sub>2</sub>eq, embodied + 50-year "
            "operational). The hypervolume indicator (Zitzler & Thiele, 1999) tracks "
            "convergence across generations.</p>"

            "<p><b>Parameter guidance.</b> Population 30-100 — larger populations cover "
            "the decision space more thoroughly at higher computational cost (quadratic "
            "in N for non-dominated sort). Generations 15-50 — most runs converge by "
            "gen 30-40; monitor hypervolume plateau in the 3D cockpit analytics panel. "
            "Max BCR 0.30-0.60 (Turkish typical: 0.40), Max FAR 1.5-3.5 (Turkish typical: "
            "2.0-2.5), Max Height 12-60 m. If constraint_penalty > 0 in output, the "
            "solution violated zoning — increase max values or accept the penalty.</p>"

            "<p><b>Output interpretation.</b> Each output feature is one Pareto-rank-1 "
            "solution with the full genotype (setback, floors, typology, usage, roof_style, "
            "scale_x, scale_y, floor_h) plus 30+ physics metrics: planx_score (higher = "
            "better overall), carbon_kg (total LCA), wind_score (0-100), solar_kwh (per m<sup>2</sup>), "
            "utci_score (0-100 thermal comfort), roi_yield (%), svf_ratio (0-1 sky view), "
            "canyon_hw (H/W ratio), mrt_temp (C), pv_kwh (rooftop PV), pop_est, runoff_m3, "
            "pareto_rank, wallacei_id. Sort by planx_score descending for the best-balanced "
            "design. Use pareto_rank to isolate the non-dominated front. In QGIS, apply "
            "graduated symbology on planx_score (green = high, red = low) and overlay on "
            "aerial imagery to compare design alternatives spatially.</p>"
        )

    def createInstance(self):
        return ParametricOptimizationAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                'INPUT', 'Input Polygon Layer', types=[QgsProcessing.SourceType.TypeVectorPolygon]
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'POP_SIZE', 'Population Size', QgsProcessingParameterNumber.Type.Integer, 30,
                minValue=2, maxValue=500
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'GENERATIONS', 'Generations', QgsProcessingParameterNumber.Type.Integer, 15,
                minValue=1, maxValue=500
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                'ALGORITHM', 'Algorithm', options=['NSGA-II', 'SPEA-2', 'NSGA-III', 'MOEA/D'], defaultValue=0
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'MAX_BCR', 'Max BCR (ratio)', QgsProcessingParameterNumber.Type.Double, 0.45,
                minValue=0.01, maxValue=1.0
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'MAX_FAR', 'Max FAR', QgsProcessingParameterNumber.Type.Double, 2.5,
                minValue=0.01
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'MAX_HEIGHT', 'Max Height (m)', QgsProcessingParameterNumber.Type.Double, 18.0,
                minValue=0.1
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'SEED', 'Random seed (reproducibility)',
                QgsProcessingParameterNumber.Type.Integer, 42, minValue=0, maxValue=2147483646
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT', 'Pareto Front Output')
        )

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, 'INPUT', context)
        pop_size = self.parameterAsInt(parameters, 'POP_SIZE', context)
        generations = self.parameterAsInt(parameters, 'GENERATIONS', context)
        algorithm_idx = self.parameterAsEnum(parameters, 'ALGORITHM', context)
        max_bcr = self.parameterAsDouble(parameters, 'MAX_BCR', context)
        max_far = self.parameterAsDouble(parameters, 'MAX_FAR', context)
        max_height = self.parameterAsDouble(parameters, 'MAX_HEIGHT', context)
        seed = self.parameterAsInt(parameters, 'SEED', context)

        if source is None:
            raise QgsProcessingException('A polygon input layer is required')
        if source.sourceCrs().isGeographic():
            raise QgsProcessingException(
                'Input CRS is geographic; area would be measured in degrees. '
                'Reproject parcels to a suitable local projected CRS in metres.'
            )

        features = list(source.getFeatures()) if source else []

        fields = QgsFields()
        fields.append(QgsField('far', QVariant.Double))
        fields.append(QgsField('bcr', QVariant.Double))
        fields.append(QgsField('gfa', QVariant.Double))
        fields.append(QgsField('setback', QVariant.Double))
        fields.append(QgsField('scale_x', QVariant.Double))
        fields.append(QgsField('scale_y', QVariant.Double))
        fields.append(QgsField('floors', QVariant.Int))
        fields.append(QgsField('usage', QVariant.String))
        fields.append(QgsField('floor_h', QVariant.Double))
        fields.append(QgsField('typology', QVariant.String))
        fields.append(QgsField('max_bcr', QVariant.Double))
        fields.append(QgsField('max_far', QVariant.Double))
        fields.append(QgsField('max_height', QVariant.Double))
        fields.append(QgsField('roof_style', QVariant.String))
        fields.append(QgsField('stepback_i', QVariant.Int))
        fields.append(QgsField('stepback_d', QVariant.Double))
        fields.append(QgsField('plan_score', QVariant.Double))
        fields.append(QgsField('const_load', QVariant.Double))
        fields.append(QgsField('height_m', QVariant.Double))
        fields.append(QgsField('z_base', QVariant.Double))
        fields.append(QgsField('z_top', QVariant.Double))
        fields.append(QgsField('pop_est', QVariant.Int))
        fields.append(QgsField('carbon', QVariant.Double))
        fields.append(QgsField('runoff', QVariant.Double))
        fields.append(QgsField('open_space', QVariant.Double))
        fields.append(QgsField('wind_score', QVariant.Double))
        fields.append(QgsField('solar_kwh', QVariant.Double))
        fields.append(QgsField('poll_disp', QVariant.Double))
        fields.append(QgsField('svf_ratio', QVariant.Double))
        fields.append(QgsField('canyon_hw', QVariant.Double))
        fields.append(QgsField('roi_yield', QVariant.Double))
        fields.append(QgsField('mrt_temp', QVariant.Double))
        fields.append(QgsField('utci_score', QVariant.Double))
        fields.append(QgsField('pv_kwh', QVariant.Double))
        fields.append(QgsField('pareto_rank', QVariant.Int))
        fields.append(QgsField('wallacei_id', QVariant.String))
        fields.append(QgsField('source_fid', QVariant.LongLong))
        fields.append(QgsField('seed', QVariant.Int))
        fields.append(QgsField('run_id', QVariant.String))
        fields.append(QgsField('model_ver', QVariant.String))

        (sink, dest_id) = self.parameterAsSink(
            parameters, 'OUTPUT', context, fields, source.wkbType(), source.sourceCrs()
        )

        solver_map = {
            0: run_nsga2_optimization,
            1: run_spea2_optimization,
            2: run_nsga3_optimization,
            3: run_moead_optimization,
        }
        solver_fn = solver_map.get(algorithm_idx, run_nsga2_optimization)

        total_features = len(features)

        for f_idx, feature in enumerate(features):
            if feedback.isCanceled():
                break

            geom = feature.geometry()
            if not geom or geom.isEmpty():
                continue

            parcel_area = geom.area()
            if parcel_area <= 0:
                continue

            try:
                res = solver_fn(
                    parcel_area=parcel_area,
                    pop_size=pop_size,
                    generations=generations,
                    max_bcr=max_bcr,
                    max_far=max_far,
                    max_height=max_height,
                    seed=seed + f_idx,
                )
            except ValueError as exc:
                raise QgsProcessingException(f'Feature {feature.id()}: {exc}') from exc

            pareto_sols = res.get('pareto_solutions', [])
            manifest = res.get('run_manifest', {})

            for idx, sol in enumerate(pareto_sols):
                if feedback.isCanceled():
                    break

                g = sol.get('genotype', {})
                m = sol.get('metrics', {})

                new_f = QgsFeature(fields)
                new_f.setGeometry(geom)

                new_f.setAttribute('far', float(m.get('far', 0)))
                new_f.setAttribute('bcr', float(m.get('bcr', 0)))
                new_f.setAttribute('gfa', float(m.get('gfa', 0)))
                new_f.setAttribute('setback', float(g.get('setback', 0)))
                new_f.setAttribute('scale_x', float(g.get('scale_x', 1)))
                new_f.setAttribute('scale_y', float(g.get('scale_y', 1)))
                new_f.setAttribute('floors', int(g.get('floors', 1)))
                new_f.setAttribute('usage', str(g.get('usage', 'MixedUse')))
                new_f.setAttribute('floor_h', float(g.get('floor_height', 3.0)))
                new_f.setAttribute('typology', str(g.get('typology', 'Tower')))
                new_f.setAttribute('max_bcr', float(max_bcr))
                new_f.setAttribute('max_far', float(max_far))
                new_f.setAttribute('max_height', float(max_height))
                new_f.setAttribute('roof_style', str(g.get('roof_style', 'Flat')))
                new_f.setAttribute('stepback_i', 4)
                new_f.setAttribute('stepback_d', 1.5)
                new_f.setAttribute('plan_score', float(m.get('planx_score', 0)))
                new_f.setAttribute('const_load', float(m.get('constraint_penalty', 0)))
                new_f.setAttribute('height_m', float(m.get('height_m', 0)))
                new_f.setAttribute('z_base', 0.0)
                new_f.setAttribute('z_top', float(m.get('height_m', 0)))
                new_f.setAttribute('pop_est', int(round(m.get('gfa', 0) / 35)))
                new_f.setAttribute('carbon', float(m.get('carbon_kg', 0)))
                new_f.setAttribute('runoff', float(m.get('runoff_m3', 0)))
                new_f.setAttribute('open_space', float(m.get('open_space_m2', 0)))
                new_f.setAttribute('wind_score', float(m.get('wind_ventilation', 0)))
                new_f.setAttribute('solar_kwh', float(m.get('solar_radiation_kwh', 0)))
                new_f.setAttribute('poll_disp', float(m.get('pollution_dispersion', 0)))
                new_f.setAttribute('svf_ratio', float(m.get('sky_view_factor', 0)))
                new_f.setAttribute('canyon_hw', float(m.get('street_canyon_hw', 0)))
                new_f.setAttribute('roi_yield', float(m.get('roi_percentage', 0)))
                new_f.setAttribute('mrt_temp', float(m.get('mrt_temp_celsius', 32.0)))
                new_f.setAttribute('utci_score', float(m.get('utci_score', 0)))
                new_f.setAttribute('pv_kwh', float(m.get('pv_yield_mwh', 0) * 1000.0))
                new_f.setAttribute('pareto_rank', int(sol.get('rank', 1)))
                new_f.setAttribute('wallacei_id', str(sol.get('id', f'sol_{idx+1}')))
                new_f.setAttribute('source_fid', int(feature.id()))
                new_f.setAttribute('seed', int(seed + f_idx))
                new_f.setAttribute('run_id', str(manifest.get('run_id', '')))
                new_f.setAttribute('model_ver', str(manifest.get('model_version', '')))

                sink.addFeature(new_f, QgsFeatureSink.Flag.FastInsert)

                # Per-feature progress
                progress = int(((f_idx * len(pareto_sols)) + idx + 1) / max(1, total_features * len(pareto_sols)) * 100)
                feedback.setProgress(progress)

        return {'OUTPUT': dest_id}


class UrbanPhysicsEvaluatorAlgorithm(QgsProcessingAlgorithm):
    ICON = "icon.png"

    def name(self):
        return 'urban_physics_evaluator'

    def displayName(self):
        return '2. Urban Physics & Microclimate Multi-Domain Evaluator'

    def group(self):
        return 'Urban Analytics'

    def groupId(self):
        return 'urban_analytics'

    def icon(self):
        return _icon(self.ICON)

    def shortHelpString(self):
        return (
            "<h3>2. Urban Physics & Microclimate Multi-Domain Evaluator</h3>"

            "<p><b>Wind ventilation & pedestrian comfort.</b> Building-level wind "
            "ventilation score (0-100) is computed from three components: (a) open-space "
            "ratio (45% weight) — larger setbacks and unbuilt area allow lateral airflow; "
            "(b) building porosity (35% weight) — typology-dependent: Tower 0.75, "
            "MultiBuildingBlock 0.70, Slab 0.35, Courtyard 0.15, reflecting the degree "
            "to which the massing obstructs prevailing wind; (c) wind alignment factor "
            "(20% weight) — |cos| of the angle between prevailing wind direction "
            "(default 225 deg SW) and the building's long-axis orientation (L-shape and "
            "U-shape forms get a 45 deg rotation): wind along the axis passes, wind across "
            "the long face is blocked (before 3.3.0 the sine rewarded the blocking case). Street canyon H/W penalty subtracts "
            "up to 8 points per unit H/W. Pedestrian wind comfort is related only qualitatively "
            "to the Lawson criteria (Lawson & Penwarden, 1975 — Proceedings of the 4th International Conference on Wind Effects on Buildings and Structures); "
            "no wind speed is computed: 95 - 1.2*H*(1 - porosity), bounded [15, 100], so comfort decreases with building height and increases with porosity; scores "
            "below 40 indicate uncomfortable conditions for standing/ sitting activities.</p>"

            "<p><b>Solar irradiance & rooftop PV.</b> Annual solar irradiance (kWh/m<sup>2</sup>/yr) "
            "is estimated from a latitude-adjusted baseline (1500 kWh/m<sup>2</sup>/yr at "
            "35 deg N, decreasing by 15 kWh per degree of latitude). Rooftop PV potential "
            "(MWh/yr) multiplies roof area (footprint adjusted for roof style — flat 0.85, "
            "hipped 1.10) by 65% usable coverage ratio and 20% panel efficiency, following "
            "Duffie & Beckman (2013 — Solar Engineering of Thermal Processes, 4th ed.). "
            "Sky View Factor (SVF) modulates solar access: SVF = 1.0 - 0.24*canyon_HW + "
            "0.32*open_space_ratio, bounded [0.12, 1.0] after Johnson & Watson (1984).</p>"

            "<p><b>Urban heat island & thermal comfort.</b> Mean Radiant Temperature "
            "(MRT, deg C) starts from a 32 deg C Mediterranean summer baseline and adds: "
            "(1-SVF)*3.5 deg C (reduced night-time radiative cooling in deep canyons), "
            "(1-albedo)*2.0 deg C (roof albedo: flat 0.30, hipped 0.45, gable 0.40, "
            "mansard 0.35), minus open_space_ratio*2.5 deg C (vegetated/permeable surface "
            "cooling). UTCI (Universal Thermal Climate Index, 0-100) follows COST Action "
            "730 (Jendritzky et al., 2012 — Int. J. Biometeorology 56:421-428): optimal "
            "comfort at 24 deg C MRT, decreasing by 4.5 points per degree deviation. "
            "Sol-air facade temperature (T_sol-air) is computed from absorbed solar "
            "radiation minus longwave re-radiation divided by the outdoor heat transfer "
            "coefficient (17 W/m<sup>2</sup>K).</p>"

            "<p><b>Lifecycle carbon (LCA).</b> Embodied carbon: timber-tier (< 3 floors, "
            "220 kgCO<sub>2</sub>e/m<sup>2</sup>), concrete-tier (3-8 floors, 380), "
            "steel-tier (> 8 floors, 450), adapted from the ICE database v2.0 (Hammond "
            "& Jones, 2008 — University of Bath). Operational carbon: usage-dependent "
            "emission factors (Residential 45, Commercial 65, MixedUse 52, Civic 48, "
            "Park 5 kgCO<sub>2</sub>e/m<sup>2</sup>/yr) multiplied by GFA. Total LCA = "
            "embodied + 50-year operational, following EN 15978:2011 system boundary.</p>"

            "<p><b>Stormwater runoff & financials.</b> Runoff (m<sup>3</sup>) uses the "
            "Rational Method Q = CIA with roof-form coefficients (flat 0.85, hipped 0.92) "
            "and 80% imperviousness assumption. ROI (%) = (revenue - construction cost) / "
            "construction cost * 100 with 82% net-sellable-area efficiency. NPV and IRR "
            "use explicit discounted cash flows. These are scenario outputs, not forecasts.</p>"

            "<p><b>Input requirements.</b> Polygon layer with attributes: floors, setback, "
            "typology, usage, roof_style. Ideal input is the output of Algorithm 1 "
            "(Evolutionary Optimization) which already has these columns. Can also be used "
            "standalone for existing building stock evaluation.</p>"

            "<p><b>Visualisation.</b> In QGIS, create graduated symbology: (a) utci_score "
            "diverging blue-white-red ramp centred at 50 (blue = comfortable, red = heat "
            "stress); (b) carbon graduated 5-class natural-breaks to identify carbon "
            "hotspots; (c) wind_score sequential green ramp for ventilation corridors; "
            "(d) mrt_temp red sequential for UHI intensity mapping.</p>"
        )

    def createInstance(self):
        return UrbanPhysicsEvaluatorAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                'INPUT', 'Input Building Footprints', types=[QgsProcessing.SourceType.TypeVectorPolygon]
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT', 'Enriched Evaluated Layers')
        )

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, 'INPUT', context)
        if source is None:
            raise QgsProcessingException('A polygon input layer is required')
        if source.sourceCrs().isGeographic():
            raise QgsProcessingException(
                'Input CRS is geographic; area would be measured in degrees. '
                'Reproject to a projected CRS in metres.'
            )

        fields = QgsFields()
        for field in source.fields():
            fields.append(field)

        physics_fields = [
            ('carbon', QVariant.Double),
            ('wind_score', QVariant.Double),
            ('solar_kwh', QVariant.Double),
            ('utci_score', QVariant.Double),
            ('runoff', QVariant.Double),
            ('poll_disp', QVariant.Double),
            ('mrt_temp', QVariant.Double),
            ('pv_kwh', QVariant.Double),
            ('roi_yield', QVariant.Double),
            ('plan_score', QVariant.Double),
            ('svf_ratio', QVariant.Double),
            ('canyon_hw', QVariant.Double),
            ('const_load', QVariant.Double),
            ('pop_est', QVariant.Int),
            ('open_space', QVariant.Double),
        ]

        for f_name, f_type in physics_fields:
            if fields.indexOf(f_name) == -1:
                fields.append(QgsField(f_name, f_type))

        (sink, dest_id) = self.parameterAsSink(
            parameters, 'OUTPUT', context, fields, source.wkbType(), source.sourceCrs()
        )

        features = list(source.getFeatures())
        total = 100.0 / len(features) if len(features) > 0 else 0

        for current, f in enumerate(features):
            if feedback.isCanceled():
                break

            geom = f.geometry()
            area = geom.area() if geom and not geom.isEmpty() else 0.0
            if area <= 0:
                feedback.pushWarning(f'Feature {f.id()} has no area; skipped.')
                continue

            # Every genotype field Algorithm 1 writes is read back, including
            # floor_h and the scale factors (previously forced to 3.0 / 1.0),
            # and the zoning envelope stored on the feature when present.
            genotype = _genotype_from_feature(f)
            metrics = evaluate_phenotype(
                genotype, parcel_area=area,
                max_bcr=min(1.0, max(0.01, _attr(f, 'max_bcr', 0.45))),
                max_far=max(0.01, _attr(f, 'max_far', 2.5)),
                max_height=max(0.1, _attr(f, 'max_height', 18.0)),
            )

            new_f = QgsFeature(fields)
            new_f.setGeometry(geom)

            for field in source.fields():
                new_f.setAttribute(field.name(), f.attribute(field.name()))

            new_f.setAttribute('carbon', float(metrics.get('carbon_kg', 0)))
            new_f.setAttribute('wind_score', float(metrics.get('wind_ventilation', 0)))
            new_f.setAttribute('solar_kwh', float(metrics.get('solar_radiation_kwh', 0)))
            new_f.setAttribute('utci_score', float(metrics.get('utci_score', 0)))
            new_f.setAttribute('runoff', float(metrics.get('runoff_m3', 0)))
            new_f.setAttribute('poll_disp', float(metrics.get('pollution_dispersion', 0)))
            new_f.setAttribute('mrt_temp', float(metrics.get('mrt_temp_celsius', 32.0)))
            new_f.setAttribute('pv_kwh', float(metrics.get('pv_yield_mwh', 0) * 1000.0))
            new_f.setAttribute('roi_yield', float(metrics.get('roi_percentage', 0)))
            new_f.setAttribute('plan_score', float(metrics.get('planx_score', 0)))
            new_f.setAttribute('svf_ratio', float(metrics.get('sky_view_factor', 0)))
            new_f.setAttribute('canyon_hw', float(metrics.get('street_canyon_hw', 0)))
            new_f.setAttribute('const_load', float(metrics.get('constraint_penalty', 0)))
            new_f.setAttribute('pop_est', int(round(metrics.get('gfa', 0) / 35)))
            new_f.setAttribute('open_space', float(metrics.get('open_space_m2', 0)))

            sink.addFeature(new_f, QgsFeatureSink.Flag.FastInsert)
            feedback.setProgress(int(current * total))

        return {'OUTPUT': dest_id}


class UrbanMorphologyAnalyticsAlgorithm(QgsProcessingAlgorithm):
    ICON = "icon_morphology.png"

    def name(self):
        return 'urban_morphology_analytics'

    def displayName(self):
        return '3. Urban Morphology & Canyon Analytics'

    def group(self):
        return 'Urban Analytics'

    def groupId(self):
        return 'urban_analytics'

    def icon(self):
        return _icon(self.ICON)

    def shortHelpString(self):
        return (
            "<h3>3. Urban Morphology & Canyon Analytics</h3>"

            "<p><b>Street canyon H/W ratio.</b> Following the urban canopy layer (UCL) "
            "parameterisation of Oke (1988 — Energy & Buildings 11:103-113), the canyon "
            "height-to-width ratio H/W = building_height / effective_street_width. "
            "Classification thresholds: H/W < 0.5 = isolated roughness flow (buildings "
            "do not interact aerodynamically), 0.5 < H/W < 1.0 = wake interference flow "
            "(downstream building affected by upstream wake), H/W > 1.0 = skimming flow "
            "(bulk of flow passes over the canyon, trapping pollutants at street level). "
            "Deep canyons (H/W > 1.5) show severely reduced turbulent mixing and are "
            "associated with elevated pedestrian-level pollutant concentrations (Vardoulakis "
            "et al., 2003 — Atmospheric Environment 37:155-182).</p>"

            "<p><b>Street enclosure index.</b> A 0-100 composite: (height / effective_street_width) "
            "* 45, where effective_street_width = setback*2 + 6 m (6 m being the minimum "
            "two-lane street width). Following Jacobs (1993 — Great Streets, MIT Press), "
            "enclosure values of 30-60 represent the 'outdoor room' feeling characteristic "
            "of successful urban spaces; below 20 is an exposed, suburban-scale void; above "
            "80 is an oppressive, canyonised condition associated with reduced sky visibility "
            "and daylight access at street level.</p>"

            "<p><b>Surface-to-volume compactness (SA/V).</b> SA/V = (facade_area + 2*roof_area) / "
            "volume, measured in m<sup>-1</sup>. Following Ratti, Baker & Steemers (2005 — "
            "Energy & Buildings 37:762-776), SA/V is the primary geometric determinant of "
            "a building's heating and cooling energy demand: lower SA/V means less envelope "
            "area per unit of conditioned volume. Compact, cube-like buildings have SA/V ~ "
            "0.15-0.25; slab buildings ~0.30-0.45; highly articulated forms (courtyards, "
            "L-shapes) ~0.50-0.70. Each 0.1 SA/V increase adds roughly 8-12% to annual "
            "space-conditioning energy. The calculation uses the real polygon perimeter "
            "for non-rectangular footprints.</p>"

            "<p><b>Sky View Factor (SVF).</b> SVF = 1.0 - 0.24*canyon_HW + 0.32*open_space_ratio, "
            "clamped [0.12, 1.0]. This is a first-order geometric approximation of the "
            "fisheye-lens method (Johnson & Watson, 1984 — J. Climate & Applied Met. "
            "23:329-335). SVF < 0.5 indicates that more than half the sky hemisphere is "
            "obstructed, resulting in reduced night-time longwave radiative cooling and "
            "elevated nocturnal UHI intensity (Unger, 2004 — Int. J. Climatology 24:1043-"
            "1058). In high-latitude cities SVF is strongly correlated with wintertime "
            "space-heating demand due to lost passive solar gain.</p>"

            "<p><b>Shannon Entropy of typological diversity.</b> H' = -SUM(p_i * ln(p_i)) "
            "across building typology classes within a district, where p_i is the proportion "
            "of typology i. Following the urban morphology adaptation of ecological diversity "
            "metrics (Batty, 2008 — Science 319:769-771): H' = 0 indicates a mono-typological "
            "estate (all towers, all slabs); H' = 1.0-1.5 indicates moderate diversity (2-3 "
            "typologies mixed); H' > 1.5 indicates high typological richness (4+ typologies "
            "with balanced proportions). Higher entropy correlates with greater spatial "
            "resilience to microclimate extremes because different typologies create varied "
            "shade, wind, and thermal micro-niches.</p>"

            "<p><b>Visualisation.</b> canyon_hw: diverging RdBu ramp, threshold at 1.0 — red "
            "for skimming-flow canyons (air quality concern), blue for isolated roughness "
            "(well-ventilated). sav_ratio: sequential warm ramp (yellow-orange-red) — red for "
            "energy-inefficient high-SA/V forms. svf_ratio: sequential grey ramp — dark for "
            "low SVF (UHI-prone), light for high SVF. enclosure: diverging ramp centred at 45 "
            "(Jacobs' ideal 'outdoor room').</p>"
        )

    def createInstance(self):
        return UrbanMorphologyAnalyticsAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                'INPUT', 'Input Polygon Layer', types=[QgsProcessing.SourceType.TypeVectorPolygon]
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT', 'Output Morphology Layer')
        )

    def processAlgorithm(self, parameters, context, feedback):
        from .morphology_engine import calculate_urban_morphology_suite
        source = self.parameterAsSource(parameters, 'INPUT', context)
        if source is None:
            raise QgsProcessingException('A polygon input layer is required')
        if source.sourceCrs().isGeographic():
            raise QgsProcessingException(
                'Input CRS is geographic; area would be measured in degrees. '
                'Reproject to a projected CRS in metres.'
            )

        fields = QgsFields(source.fields())
        fields.append(QgsField('canyon_hw', QVariant.Double))
        fields.append(QgsField('enclosure', QVariant.Double))
        fields.append(QgsField('sav_ratio', QVariant.Double))
        fields.append(QgsField('svf_ratio', QVariant.Double))

        (sink, dest_id) = self.parameterAsSink(
            parameters, 'OUTPUT', context, fields, source.wkbType(), source.sourceCrs()
        )

        features = list(source.getFeatures())
        total = len(features) if features else 1

        for i, f in enumerate(features):
            if feedback.isCanceled():
                break

            geom = f.geometry()
            area = geom.area() if geom and not geom.isEmpty() else 0.0
            if area <= 0:
                feedback.pushWarning(f'Feature {f.id()} has no area; skipped.')
                continue
            genotype = _genotype_from_feature(f)
            m = calculate_urban_morphology_suite(
                {key: genotype[key] for key in ('floors', 'setback', 'typology', 'floor_height')},
                parcel_area=area)

            new_f = QgsFeature(fields)
            new_f.setGeometry(geom)
            for field in source.fields():
                new_f.setAttribute(field.name(), f.attribute(field.name()))

            new_f.setAttribute('canyon_hw', float(m.get('canyon_hw', 0)))
            new_f.setAttribute('enclosure', float(m.get('enclosure_index', 0)))
            new_f.setAttribute('sav_ratio', float(m.get('compactness_sav', 0)))
            new_f.setAttribute('svf_ratio', float(m.get('sky_view_factor', 0)))

            sink.addFeature(new_f, QgsFeatureSink.Flag.FastInsert)
            feedback.setProgress(int(((i + 1) / total) * 100))

        return {'OUTPUT': dest_id}


class ProceduralShapeGrammarAlgorithm(QgsProcessingAlgorithm):
    ICON = "icon_grammar.png"

    def name(self):
        return 'procedural_shape_grammar'

    def displayName(self):
        return '4. Procedural Shape Grammar Block Subdivider'

    def group(self):
        return 'Urban Analytics'

    def groupId(self):
        return 'urban_analytics'

    def icon(self):
        return _icon(self.ICON)

    def shortHelpString(self):
        return (
            "<h3>4. Procedural Shape Grammar Block Subdivider</h3>"

            "<p><b>Shape grammar theory.</b> Shape grammars were introduced by Stiny & "
            "Gips (1972 — 'Shape Grammars and the Generative Specification of Painting "
            "and Sculpture', IFIP Congress) as a formal system of shape-transformation "
            "rules operating on labelled geometries. Parish & Müller (2001 — Proc."
            "SIGGRAPH, pp.301-308) adapted the formalism to urban-scale procedural "
            "modelling in the CityEngine system, introducing CGA (Computer Generated "
            "Architecture) shape grammars where recursive split rules on polygonal "
            "footprints generate lot subdivisions, building envelopes, and facade "
            "articulation. In CGA, a split rule takes the form: Lot(area) -> {Lot(a1), "
            "Lot(a2), ...} where a1+a2+... sums to the parent area within tolerance.</p>"

            "<p><b>Plot-based urbanism.</b> The tool operationalises the theoretical "
            "framework of plot-based urbanism (Porta & Romice, 2014 — 'Plot-Based "
            "Urbanism: Towards Time-consciousness in Place-making', in Mäckler & Sonne "
            "(eds.), Dortmunder Vorträge zur Stadtbaukunst: New Civic Art, pp. 82–111, "
            "Niggli; Tarbatt, 2012 — 'The Plot: Designing "
            "Diversity in the Built Environment', RIBA Publishing). In this paradigm, "
            "the individual plot — not the master-planned superblock — is the "
            "fundamental morphological unit of urban fabric. The plot is both a legal "
            "property boundary and a design control instrument. Mert Akay's METU MSc "
            "thesis (2019 — 'Algorithmic Design Control for Plot-Based Urbanism: A Model "
            "Proposal in Turkish Spatial Planning Context') formalised this for the "
            "Turkish 1/1000 Implementation Plan system, demonstrating how parametric "
            "subdivision rules can serve as algorithmic development control codes.</p>"

            "<p><b>Subdivision algorithm.</b> The frontage-based strategy finds the "
            "longest edge of the block polygon, computes the number of equal divisions "
            "(max_len / target_frontage, clamped 1-6), and cuts the block at right angles to "
            "that edge at the division points. The lots cover the whole block without gaps "
            "or overlaps, so their areas sum to the block area. If a lot would be smaller than "
            "min_lot_area*0.5, fewer and wider lots are made. "
            "This produces regular row-house-style plots typical of 19th-century planned "
            "extensions (ensanche, gridiron suburbs).</p>"

            "<p><b>Parameter guidance.</b> Target frontage: 12-15 m for dense urban "
            "terraced housing (UK Victorian terrace: 4-5 m; Dutch canal house: 5-6 m; "
            "Istanbul row house: 6-8 m); 18-22 m for standard suburban detached plots; "
            "25-35 m for villa plots. The algorithm respects a minimum lot area of 250 m<sup>2</sup> "
            "(Turkish Imar Kanunu minimum parsel for detached construction). The output "
            "sublot_id is sequential per block; lot_area is in map units (use a projected "
            "CRS in metres).</p>"

            "<p><b>Pipeline integration.</b> Chain this tool with Algorithm 1 (Evolutionary "
            "Optimization) to assign building massing to each subdivided plot. For multi-"
            "strategy subdivision (grid, perimeter, organic, radial, hybrid), use "
            "Algorithm 6 (PPUD Pipeline) which includes all six strategies. The CGA "
            "literature also describes setback, courtyard, and stepped-terracing rules — "
            "these are applied during 3D massing generation in the cockpit.</p>"

            "<p><b>Visualisation.</b> Categorised symbology on sublot_id field with a "
            "qualitative colour palette (e.g., Set3 or Pastel1) distinguishes individual "
            "plots within each block. Graduated symbology on lot_area shows plot-size "
            "distribution. For subdivided urban fabric analysis, overlay the sub-lot "
            "layer on the original block layer at 50% transparency to assess subdivision "
            "coverage and edge effects.</p>"
        )

    def createInstance(self):
        return ProceduralShapeGrammarAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                'INPUT', 'Input Block Layer', types=[QgsProcessing.SourceType.TypeVectorPolygon]
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'FRONTAGE', 'Target Frontage Width (m)', type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=18.0, minValue=1.0
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT', 'Subdivided Sub-Lots Layer')
        )

    def processAlgorithm(self, parameters, context, feedback):
        from .procedural_grammar import subdivide_parcel_block_strategy
        source = self.parameterAsSource(parameters, 'INPUT', context)
        frontage = self.parameterAsDouble(parameters, 'FRONTAGE', context)
        if source is None:
            raise QgsProcessingException('A polygon input layer is required')

        fields = QgsFields(source.fields())
        fields.append(QgsField('sublot_id', QVariant.Int))
        fields.append(QgsField('lot_area', QVariant.Double))

        (sink, dest_id) = self.parameterAsSink(
            parameters, 'OUTPUT', context, fields, QgsWkbTypes.Type.MultiPolygon, source.sourceCrs()
        )

        features = list(source.getFeatures())
        total = len(features) if features else 1

        for i, f in enumerate(features):
            if feedback.isCanceled():
                break

            geom = f.geometry()
            if not geom or geom.isEmpty():
                continue

            ring = _largest_exterior_ring(geom)
            if not ring:
                continue

            sublots = subdivide_parcel_block_strategy(ring, 'frontage', target_frontage=frontage)

            s_idx = 0
            for lot_ring in sublots:
                plot_geom = _plot_geometry(lot_ring, geom)
                if plot_geom.isEmpty() or plot_geom.area() <= 0:
                    continue
                s_idx += 1
                new_f = QgsFeature(fields)
                new_f.setGeometry(plot_geom)
                for field in source.fields():
                    new_f.setAttribute(field.name(), f.attribute(field.name()))

                new_f.setAttribute('sublot_id', s_idx)
                new_f.setAttribute('lot_area', round(plot_geom.area(), 1))
                sink.addFeature(new_f, QgsFeatureSink.Flag.FastInsert)

            feedback.setProgress(int(((i + 1) / total) * 100))

        return {'OUTPUT': dest_id}


class MultiParcelDistrictCouplingAlgorithm(QgsProcessingAlgorithm):
    ICON = "icon_district.png"

    def name(self):
        return 'district_environmental_coupling'

    def displayName(self):
        return '5. Multi-Parcel District Environmental Coupling'

    def group(self):
        return 'Urban Analytics'

    def groupId(self):
        return 'urban_analytics'

    def icon(self):
        return _icon(self.ICON)

    def shortHelpString(self):
        return (
            "<h3>5. Multi-Parcel District Environmental Coupling</h3>"

            "<p><b>Inter-building solar obstruction.</b> The solar envelope concept "
            "(Knowles, 2003 — 'The solar envelope: its meaning for energy and buildings', "
            "Energy and Buildings 35:15-25) defines the maximum 3D volume a building "
            "can occupy without casting shadow on neighbouring parcels during a specified "
            "time window. This tool computes pairwise directional shadow loss between "
            "neighbouring buildings: shadow_length = h_caster / tan(sun_altitude), projected "
            "onto the line from the receiver to the caster (cos of the angle between that "
            "bearing and the sun azimuth; a caster on the side away from the sun casts "
            "nothing). The part of the projected shadow that crosses the edge-to-edge gap "
            "yields an obstruction percentage; obstructions from several casters combine as "
            "1 - prod(1 - s_j), capped at 65%. Following Compagnon (2004 — Energy & Buildings "
            "36:321-328), the model uses a single representative sun position (default "
            "45 deg altitude, 180 deg azimuth = due south at solar noon) suitable for "
            "comparative design evaluation rather than annual irradiation calculation. "
            "Building heights come from height_m, else floors x floor_h, else 12 m.</p>"

            "<p><b>Canyon wind wake & pedestrian comfort.</b> Each building is paired with "
            "its nearest neighbour; wind acceleration is modelled using the canyon H/W "
            "ratio: H/W = avg(h1,h2) / edge-to-edge gap. When H/W > 1.5 (narrow gap relative to height), a Venturi "
            "acceleration factor of 1.0 + 0.35*H/W (max 2.2x ambient wind speed) is "
            "applied; the factor is a screening heuristic, not calibrated against "
            "wind-tunnel or CFD results (Blocken, Stathopoulos & Carmeliet, 2007 — "
            "Atmospheric Environment 41:238-252, review the modelling of such flows). "
            "Otherwise a deceleration factor of 1.0 - 0.2/(H/W) (min 0.6x) models the "
            "wake recovery zone. The comfort score falls linearly from 100 at 3 m/s "
            "(100 - 15*(U - 3)); for orientation, the Lawson bands are sitting "
            "(0-3.0 m/s), standing (3.0-5.5 m/s), uncomfortable (5.5-8.0 m/s) and "
            "dangerous (> 8.0 m/s). nn_gap_m reports the edge-to-edge gap used.</p>"

            "<p><b>District stormwater retention (web studio only).</b> Runoff retention (%) is estimated "
            "from the district-scale BCR: retention = (1 - bcr) * 85%, bounded [20%, 90%]. "
            "This follows the green infrastructure hydrology literature (Berland et al., "
            "2017 — Landscape & Urban Planning 162:167-177) where unbuilt area serves as "
            "a first-order proxy for permeable surface and infiltration capacity. A BCR "
            "of 0.3 yields ~60% retention; BCR > 0.6 drops retention below 35%, implying "
            "the need for engineered SUDS (sustainable urban drainage systems).</p>"

            "<p><b>The emergence of district-scale effects.</b> These three coupling "
            "mechanisms exhibit emergence: they are negligible at the single-building "
            "scale but become dominant at the district scale (> 5 buildings). A tower "
            "that is optimal in isolation may create unacceptable shadow loss on its "
            "neighbours; a slab that maximises its own GFA may create a wind tunnel "
            "between itself and the adjacent building. This tool quantifies those "
            "externalities, enabling multi-parcel design negotiation.</p>"

            "<p><b>Visualisation.</b> shadow_loss: red sequential ramp (light red = 0-10% "
            "minor shadowing, dark red = 40-65% severe overshading — these parcels may "
            "fail solar access regulations). canyon_wind: diverging blue-white-red ramp "
            "centred at 3.5 m/s (blue = calm, white = comfortable breeze, red > 8 m/s = "
            "Lawson dangerous). comfort_score: green sequential (dark green = comfortable "
            "> 80, light green = marginal 50-80, white < 50 = uncomfortable).</p>"
        )

    def createInstance(self):
        return MultiParcelDistrictCouplingAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                'INPUT', 'Input District Layer', types=[QgsProcessing.SourceType.TypeVectorPolygon]
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'SUN_ALTITUDE', 'Sun altitude (deg)', QgsProcessingParameterNumber.Type.Double,
                45.0, minValue=10.0, maxValue=90.0
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'SUN_AZIMUTH', 'Sun azimuth (deg, clockwise from north)',
                QgsProcessingParameterNumber.Type.Double, 180.0, minValue=0.0, maxValue=360.0
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'WIND_SPEED', 'Ambient wind speed (m/s)', QgsProcessingParameterNumber.Type.Double,
                3.5, minValue=0.0, maxValue=60.0
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT', 'Coupled District Layer')
        )

    def processAlgorithm(self, parameters, context, feedback):
        from .district_engine import evaluate_building_coupling
        source = self.parameterAsSource(parameters, 'INPUT', context)
        if source is None:
            raise QgsProcessingException('A polygon input layer is required')
        if source.sourceCrs().isGeographic():
            raise QgsProcessingException(
                'Input CRS is geographic; distances would be measured in degrees. '
                'Reproject to a projected CRS in metres.'
            )
        sun_altitude = self.parameterAsDouble(parameters, 'SUN_ALTITUDE', context)
        sun_azimuth = self.parameterAsDouble(parameters, 'SUN_AZIMUTH', context)
        wind_speed = self.parameterAsDouble(parameters, 'WIND_SPEED', context)

        fields = QgsFields(source.fields())
        for name in ('shadow_loss', 'canyon_wind', 'comfort_score', 'nn_gap_m'):
            if fields.indexOf(name) == -1:
                fields.append(QgsField(name, QVariant.Double))

        (sink, dest_id) = self.parameterAsSink(
            parameters, 'OUTPUT', context, fields, source.wkbType(), source.sourceCrs()
        )

        # Every feature used to receive the same district average, computed
        # from no positions at all (a fixed 5000 m2 site and footprint = gfa/4).
        # Each building now gets its own values from its real neighbours.
        features = [f for f in source.getFeatures() if f.hasGeometry() and not f.geometry().isEmpty()]
        buildings = []
        assumed_height = 0
        for f in features:
            height = _attr(f, 'height_m', None)
            if height is None or height <= 0:
                floors = _attr(f, 'floors', None, int)
                if floors is not None and floors > 0:
                    height = floors * max(1.0, _attr(f, 'floor_h', 3.0))
                else:
                    height = 12.0
                    assumed_height += 1
            centroid = f.geometry().centroid().asPoint()
            buildings.append({'x': centroid.x(), 'y': centroid.y(), 'height_m': float(height)})
        if assumed_height:
            feedback.pushWarning(
                f'{assumed_height} feature(s) have neither height_m nor floors; 12 m assumed.')

        index = QgsSpatialIndex()
        geoms = [f.geometry() for f in features]
        for i, geom in enumerate(geoms):
            index.insertFeature(i, geom.boundingBox())

        max_height = max((b['height_m'] for b in buildings), default=0.0)
        shadow_reach = max_height / math.tan(math.radians(max(10.0, sun_altitude)))
        neighbours = {}
        for i, geom in enumerate(geoms):
            if feedback.isCanceled():
                break
            box = geom.boundingBox()
            box.grow(shadow_reach + 1.0)
            pairs = []
            for j in index.intersects(box):
                if j != i:
                    pairs.append((j, geom.distance(geoms[j])))
            if not pairs:
                # nearest neighbour for the wind pairing, however far away
                for j in index.nearestNeighbor(geom.centroid().asPoint(), 2):
                    if j != i:
                        pairs.append((j, geom.distance(geoms[j])))
            neighbours[i] = pairs
            feedback.setProgress(int((i + 1) / max(1, len(geoms)) * 50))

        coupled = evaluate_building_coupling(
            buildings, neighbours, sun_altitude, sun_azimuth, wind_speed)

        for i, f in enumerate(features):
            if feedback.isCanceled():
                break

            new_f = QgsFeature(fields)
            new_f.setGeometry(f.geometry())
            for field in source.fields():
                new_f.setAttribute(field.name(), f.attribute(field.name()))

            result = coupled[i]
            new_f.setAttribute('shadow_loss', float(result['shadow_loss_pct']))
            new_f.setAttribute('canyon_wind', float(result['canyon_wind_speed_ms']))
            new_f.setAttribute('comfort_score', float(result['pedestrian_comfort_score']))
            new_f.setAttribute('nn_gap_m', result['nearest_gap_m'])

            sink.addFeature(new_f, QgsFeatureSink.Flag.FastInsert)
            feedback.setProgress(50 + int(((i + 1) / max(1, len(features))) * 50))

        return {'OUTPUT': dest_id}


class PpudPipelineAlgorithm(QgsProcessingAlgorithm):
    """PPUD Sequential Pipeline: Plot Layout → Building Config → Incremental Fabric."""
    ICON = "icon_ppud.png"

    def name(self):
        return 'ppud_pipeline'

    def displayName(self):
        return '6. PPUD Sequential Pipeline (Plot→Building→Fabric)'

    def group(self):
        return 'Urban Analytics'

    def groupId(self):
        return 'urban_analytics'

    def icon(self):
        return _icon(self.ICON)

    def shortHelpString(self):
        return (
            "<h3>6. PPUD Sequential Pipeline — Plot Layout → Building Config → Incremental Fabric</h3>"

            "<p><b>Theoretical framework.</b> PPUD (Parametric Plot-based Urban Design) "
            "was introduced by Mert Akay in his METU MSc thesis (2019 — 'Algorithmic "
            "Design Control for Plot-Based Urbanism: A Model Proposal in Turkish Spatial "
            "Planning Context', supervised by Assoc. Prof. Dr. Olgu Çalışkan) and "
            "extended with climate-responsive multi-objective optimisation in Akay & "
            "Çalışkan (2025 — Urban Design International, advance online, 'A Parametric Approach "
            "to Plot-Based Urban Design: A Climate-Responsive Algorithmic Control for the "
            "Generation of Urban Block Fabric'). The core argument: master plans are static "
            "spatial diagrams that cannot handle the complexity of multi-actor, piecemeal "
            "urban development. Instead, a three-stage generative pipeline — operating on "
            "individual plots as the fundamental morphological unit — can produce "
            "morphologically coherent yet diverse urban fabric while respecting zoning "
            "envelopes and responding to cumulative microclimate effects.</p>"

            "<p><b>Stage 1 — Plot Layout Generation.</b> The parent block polygon is "
            "subdivided using one of six strategies: <i>frontage</i> (longest-edge "
            "recursive split, produces regular row-house plots), <i>grid</i> (axis-"
            "aligned rectangular grid, produces regular orthogonal plots), <i>perimeter</i> "
            "(edge plots wrapping a central shared courtyard, produces traditional "
            "perimeter-block fabric), <i>organic</i> (recursive bisection with "
            "controlled randomness, produces medieval-style irregular fabric), "
            "<i>radial</i> (pie-slice sectors from the centroid, produces Beaux-Arts "
            "radial compositions), <i>hybrid</i> (perimeter edge + grid interior, "
            "produces mixed fabric with street-facing continuity and interior density). "
            "<b>Land coverage:</b> frontage, grid, organic and hybrid divide the whole block (in hybrid an "
            "interior too small for plots stays open). "
            "Grid rows are parallel to the longest edge of the block and end at its boundary; where "
            "a cut would leave a sliver, fewer and larger plots are made. Perimeter leaves the courtyard without a plot: with the default depth "
            "the plots take about a third of a rectangular block and more of an L or U shape. Radial plots fill the circle that "
            "fits in the block around a small plaza, about half of a 120 x 80 m block; the corners "
            "stay open. A block whose centre lies outside it (a U shape) is split by frontage instead. "
            "<b>Plot limit:</b> the output does not always cover what the strategy divides. When there are "
            "more plots than the block typology allows, only the largest are kept and the rest of the land "
            "has no plot; the log gives the number and share left out. "
            "Each strategy has independent parameters (target frontage, grid spacing, "
            "depth ratio, randomness, sectors, etc.). Plot count is constrained by the "
            "selected block typology's min/max range.</p>"

            "<p><b>Stage 2 — Building Configuration.</b> Each plot receives a building "
            "genotype (typology, floors, setback, usage, roof_style, scale factors) "
            "selected from the block typology's compatible building types. A lightweight "
            "optimisation loop (configurable rounds, default 3) generates candidate "
            "genotypes per plot and selects the one with the highest planx_score among "
            "zoning-feasible candidates. If all candidates are infeasible, the one with "
            "lowest constraint penalty is selected and flagged. Zoning envelope (max BCR, "
            "FAR, height) is inherited from the block typology defaults with user overrides.</p>"

            "<p><b>Stage 3 — Incremental Block Fabric Formation.</b> The core innovation "
            "of the PPUD framework: plots are not developed simultaneously but in a "
            "randomised sequence of development phases (configurable steps, 3-10). After "
            "each phase, mutual solar shadowing loss (%) and canyon wind wake speed (m/s) "
            "are recomputed across all already-developed plots using pairwise inter-building "
            "distance and height data. If Climate Feedback is enabled, plots developed in "
            "later phases have their genotypes adaptively adjusted: severe shadowing "
            "(> 30% loss) triggers floor reduction and setback increase; strong canyon "
            "wind (> 8 m/s) triggers typology switching (Slab→SteppedTower) and setback "
            "widening. The fabric history tracks: typology diversity (Shannon H'), average "
            "canyon H/W drift, cumulative carbon (kg), and cumulative GFA (m<sup>2</sup>) "
            "at each development step.</p>"

            "<p><b>Block typologies.</b> Five pre-configured typologies encode morphological "
            "rules: PerimeterBlock (closed perimeter, central courtyard, BCR 0.45, suggested "
            "buildings: Courtyard/Slab/UShape), LinearBlock (row along street axis, BCR "
            "0.40, Slab/LShape), PavilionBlock (freestanding towers, BCR 0.25, Tower/"
            "SteppedTower/PodiumTower), OrganicBlock (irregular medieval fabric, BCR 0.50, "
            "MultiBuildingBlock/LShape), HybridBlock (mixed perimeter + towers, BCR 0.40, "
            "Courtyard/Tower/PodiumTower). Each typology also defines street frontage "
            "continuity (build-to-line requirement), typical FAR range, and height envelope.</p>"

            "<p><b>Two output layers.</b> (1) PPUD Subdivided Plots — each plot as its own "
            "polygon (from the subdivided ring geometry), with full genotype + 14 "
            "performance metrics including fabric_step (the development phase this plot "
            "first appears in). (2) Form-Based Code Diagram — regulating plan attributes "
            "per plot: build-to-line (boolean), max floors, max height (m), setback (m), "
            "and block typology name. This second layer serves as a machine-readable zoning "
            "code export suitable for planning document integration.</p>"

            "<p><b>Visualisation & temporal analysis.</b> Colour plots by fabric_step "
            "(temporal sequence: light-to-dark sequential ramp) to reveal the spatial "
            "pattern of development phasing. Colour by typology (qualitative palette) to "
            "assess typological diversity at a glance. The fabric_step field enables "
            "temporal animation via QGIS Temporal Controller — set start/end datetime "
            "and step duration to watch the urban fabric grow incrementally. Overlay the "
            "FBC diagram on the plot layer to verify build-to-line compliance.</p>"
        )

    def createInstance(self):
        return PpudPipelineAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                'INPUT', 'Input Block Polygon Layer', types=[QgsProcessing.SourceType.TypeVectorPolygon]
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                'BLOCK_TYPOLOGY', 'Block Typology',
                options=['PerimeterBlock', 'LinearBlock', 'PavilionBlock', 'OrganicBlock', 'HybridBlock'],
                defaultValue=0
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                'STRATEGY', 'Subdivision Strategy',
                options=['frontage', 'grid', 'perimeter', 'organic', 'radial', 'hybrid'],
                defaultValue=2
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'MAX_BCR', 'Max BCR', QgsProcessingParameterNumber.Type.Double, 0.45,
                minValue=0.01, maxValue=1.0
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'MAX_FAR', 'Max FAR', QgsProcessingParameterNumber.Type.Double, 2.0,
                minValue=0.01
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'MAX_HEIGHT', 'Max Height (m)', QgsProcessingParameterNumber.Type.Double, 18.0,
                minValue=0.1
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'INCREMENTAL_STEPS', 'Incremental Development Steps',
                QgsProcessingParameterNumber.Type.Integer, 5, minValue=1, maxValue=50
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                'CLIMATE_FEEDBACK', 'Climate Feedback',
                options=['Enabled', 'Disabled'], defaultValue=0
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                'SEED', 'Random seed (same seed and inputs give the same plan)',
                QgsProcessingParameterNumber.Type.Integer, 42, minValue=0, maxValue=2147483646
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT_PLOTS', 'PPUD Subdivided Plots Layer')
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink('OUTPUT_FBC', 'Form-Based Code Diagram Layer')
        )

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, 'INPUT', context)
        block_typology_idx = self.parameterAsEnum(parameters, 'BLOCK_TYPOLOGY', context)
        strategy_idx = self.parameterAsEnum(parameters, 'STRATEGY', context)
        max_bcr = self.parameterAsDouble(parameters, 'MAX_BCR', context)
        max_far = self.parameterAsDouble(parameters, 'MAX_FAR', context)
        max_height = self.parameterAsDouble(parameters, 'MAX_HEIGHT', context)
        incremental_steps = self.parameterAsInt(parameters, 'INCREMENTAL_STEPS', context)
        climate_feedback = self.parameterAsEnum(parameters, 'CLIMATE_FEEDBACK', context) == 0
        seed = self.parameterAsInt(parameters, 'SEED', context)

        block_typologies_list = ['PerimeterBlock', 'LinearBlock', 'PavilionBlock', 'OrganicBlock', 'HybridBlock']
        strategies_list = ['frontage', 'grid', 'perimeter', 'organic', 'radial', 'hybrid']
        block_typology_name = block_typologies_list[block_typology_idx]
        strategy = strategies_list[strategy_idx]

        from .ppud_pipeline import PpudPipeline
        from .procedural_grammar import calculate_polygon_area

        features = list(source.getFeatures()) if source else []
        if not features:
            return {'OUTPUT_PLOTS': None, 'OUTPUT_FBC': None}

        plot_fields = QgsFields()
        plot_fields.append(QgsField('plot_id', QVariant.Int))
        plot_fields.append(QgsField('block_id', QVariant.String))
        plot_fields.append(QgsField('area_m2', QVariant.Double))
        plot_fields.append(QgsField('typology', QVariant.String))
        plot_fields.append(QgsField('usage', QVariant.String))
        plot_fields.append(QgsField('floors', QVariant.Int))
        plot_fields.append(QgsField('height_m', QVariant.Double))
        plot_fields.append(QgsField('setback', QVariant.Double))
        plot_fields.append(QgsField('gfa', QVariant.Double))
        plot_fields.append(QgsField('far', QVariant.Double))
        plot_fields.append(QgsField('bcr', QVariant.Double))
        plot_fields.append(QgsField('planx_score', QVariant.Double))
        plot_fields.append(QgsField('carbon_kg', QVariant.Double))
        plot_fields.append(QgsField('fabric_step', QVariant.Int))

        (sink_plots, dest_plots) = self.parameterAsSink(
            parameters, 'OUTPUT_PLOTS', context, plot_fields,
            QgsWkbTypes.Type.MultiPolygon, source.sourceCrs()
        )

        fbc_fields = QgsFields()
        fbc_fields.append(QgsField('plot_id', QVariant.Int))
        fbc_fields.append(QgsField('build_to_line', QVariant.Int))
        fbc_fields.append(QgsField('max_floors', QVariant.Int))
        fbc_fields.append(QgsField('max_height_m', QVariant.Double))
        fbc_fields.append(QgsField('setback_m', QVariant.Double))
        fbc_fields.append(QgsField('block_type', QVariant.String))

        (sink_fbc, dest_fbc) = self.parameterAsSink(
            parameters, 'OUTPUT_FBC', context, fbc_fields,
            QgsWkbTypes.Type.MultiPolygon, source.sourceCrs()
        )

        feedback.pushInfo(f"Random seed: {seed}")
        total_blocks = len(features)
        dropped_count, dropped_area, block_area = 0, 0.0, 0.0

        for b_idx, feature in enumerate(features):
            if feedback.isCanceled():
                break

            geom = feature.geometry()
            if not geom or geom.isEmpty():
                continue

            ring = _largest_exterior_ring(geom)
            if not ring:
                continue

            # One generator per block (seed + position), so blocks do not repeat each other
            pipeline = PpudPipeline(seed=seed + b_idx)
            result = pipeline.run_full_pipeline(ring, {
                "strategy": strategy,
                "block_typology": block_typology_name,
                "max_bcr": max_bcr,
                "max_far": max_far,
                "max_height": max_height,
                "incremental_steps": incremental_steps,
                "climate_feedback": climate_feedback,
                "parent_block_id": str(feature.id()) if feature.id() else f"block_{b_idx+1}",
            })

            dropped_count += result["summary"]["dropped_plot_count"]
            dropped_area += result["summary"]["dropped_area_m2"]
            block_area += calculate_polygon_area(ring)

            configured = result.get("stage2_configured", [])
            fabric_history = result.get("stage3_fabric", {}).get("fabric_history", [])

            plot_dev_step = {}
            for step_data in fabric_history:
                for pid in step_data.get("developed_plot_ids", []):
                    if pid not in plot_dev_step:
                        plot_dev_step[pid] = step_data["step"]

            for cp in configured:
                g = cp.get("genotype", {})
                m = cp.get("metrics", {})

                # Build plot geometry from its subdivided ring
                plot_ring = cp.get("ring", [])
                plot_geom = _plot_geometry(plot_ring, geom) if plot_ring else QgsGeometry()
                if plot_geom.isEmpty():
                    # For example a plot inside a hole of the block. Never write the block instead.
                    feedback.pushWarning(
                        f"Block {b_idx + 1}: plot {cp.get('plot_id', '?')} has no land inside the block and is left out.")
                    continue

                new_f = QgsFeature(plot_fields)
                new_f.setGeometry(plot_geom)

                new_f.setAttribute('plot_id', int(cp.get('plot_id', 0)))
                new_f.setAttribute('block_id', cp.get('parent_block', ''))
                new_f.setAttribute('area_m2', float(cp.get('area_m2', 0)))
                new_f.setAttribute('typology', str(g.get('typology', 'Tower')))
                new_f.setAttribute('usage', str(g.get('usage', 'MixedUse')))
                new_f.setAttribute('floors', int(g.get('floors', 4)))
                new_f.setAttribute('height_m', float(m.get('height_m', 0)))
                new_f.setAttribute('setback', float(g.get('setback', 3.0)))
                new_f.setAttribute('gfa', float(m.get('gfa', 0)))
                new_f.setAttribute('far', float(m.get('far', 0)))
                new_f.setAttribute('bcr', float(m.get('bcr', 0)))
                new_f.setAttribute('planx_score', float(m.get('planx_score', 0)))
                new_f.setAttribute('carbon_kg', float(m.get('carbon_kg', 0)))
                new_f.setAttribute('fabric_step', int(plot_dev_step.get(cp.get('plot_id', 0), 1)))

                sink_plots.addFeature(new_f, QgsFeatureSink.Flag.FastInsert)

                fbc_f = QgsFeature(fbc_fields)
                fbc_f.setGeometry(plot_geom)
                fbc_f.setAttribute('plot_id', int(cp.get('plot_id', 0)))
                fbc_f.setAttribute('build_to_line', 1 if m.get('bcr', 0) > 0.3 else 0)
                fbc_f.setAttribute('max_floors', int(g.get('floors', 4)))
                fbc_f.setAttribute('max_height_m', float(m.get('height_m', 0)))
                fbc_f.setAttribute('setback_m', float(g.get('setback', 3.0)))
                fbc_f.setAttribute('block_type', block_typology_name)
                sink_fbc.addFeature(fbc_f, QgsFeatureSink.Flag.FastInsert)

            feedback.setProgress(int(((b_idx + 1) / total_blocks) * 100))

        if dropped_count:
            feedback.pushInfo(
                f"Plot limit of {block_typology_name}: {dropped_count} smaller plots with "
                f"{dropped_area:.0f} m2 ({dropped_area / max(1.0, block_area):.1%} of the block area) "
                "were left out; this land has no plot in the output."
            )

        return {'OUTPUT_PLOTS': dest_plots, 'OUTPUT_FBC': dest_fbc}
