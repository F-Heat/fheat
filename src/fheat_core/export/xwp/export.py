"""Entry point of the XWaermeplan export: F|Heat state -> GML.

A one-way adapter: reads finished pipeline states, never changes them.
"""
from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Union

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from fheat_core import columns as cols
from fheat_core.export.xwp import builder, mapping, writer
from fheat_core.export.xwp.config import XWPExportConfig
from fheat_core.export.xwp.mappers import (
    MIN_SEGMENT_LENGTH,
    NetworkResult,
    block_ids,
    is_undescribed,
    map_baubloecke,
    map_plan,
    map_versorgungsgebiete,
    map_waermelinien,
    map_waermenetze,
    named,
    polygonal,
    to_crs,
)
from fheat_core.export.xwp.report import ExportReport, Issue
from fheat_core.state import PipelineState

PathLike = Union[str, Path]
BOUNDARY_TOLERANCE = 0.5   # m a feature may reach beyond the plan boundary (rounding, buffers)
SUM_TOLERANCE = 1e-6       # relative, for the heat demand totals


def export_xwaermeplan(
    state: PipelineState,
    config: XWPExportConfig,
    path: PathLike,
    *,
    schema_dir: PathLike,
    networks: Optional[Sequence[Union[NetworkResult, PipelineState]]] = None,
    boundary=None,
) -> ExportReport:
    """Write the F|Heat results as XWaermeplan and report every finding.

    ``state`` is the analysis (``buildings_gdf``, ``wld_gdf``,
    ``parcels_gdf``, phase STATUS or later); each polygon of its ``planning_area_gdf``
    becomes a supply area. ``networks`` are the calculated
    networks; None takes ``state`` itself when it holds a network. ``path`` is
    the ``.gml`` file; JSON-FG is not offered (see :mod:`writer`). ``boundary`` (geometry or
    GeoDataFrame in the CRS of ``state``, e.g. ``adapter.provide_boundary()``)
    is the plan area; None = the union of the parcels. Areas and heat lines
    are cut to it; a map feature wholly outside is left out and named in the
    notes, and so are the heated buildings outside, which belong to no
    building block. ``schema_dir`` holds the XSD of the schema version, against
    which the GML is checked (see :func:`writer.validate_gml`).

    Only verifiably conformant data leave the export: the file is written
    only when no level (consistency, conformity, schema) has a finding;
    otherwise the report holds the findings and no file is written. Needs
    the extra ``[xwp]`` (lxml).
    """
    path = writer.gml_path(path)
    crs = _crs(state)
    srid = crs.to_epsg()
    nets = named(_networks(state, networks))
    area = _boundary(state, boundary, crs)

    planning_areas = state.planning_area_gdf
    if planning_areas is not None:
        planning_areas = to_crs(planning_areas, crs)

    heat_lines = _heat_lines(state.wld_gdf, area)
    buildings = _buildings(state.buildings_gdf, area)
    supply = _supply_areas(planning_areas, state.buildings_gdf, area)
    features, left_out = _clip([
        *map_waermelinien(state.wld_gdf, area),
        *map_waermenetze(nets, config, crs),
        *map_versorgungsgebiete(planning_areas, state.buildings_gdf, config, area),
        *map_baubloecke(state.buildings_gdf, area),
    ], area)
    records = [*map_plan(config, area), *features]
    report = ExportReport(counts=dict(Counter(r["featuretype"] for r in records)),
                          notes=_notes(config, boundary, heat_lines, buildings, supply, left_out))
    report.issues = (_consistency(records, nets, area, config, heat_lines, buildings, supply)
                     + _conformity(records, config))
    if report.issues:
        return report

    staged = writer.write(builder.build_features(records, config), srid, _staging(path))
    try:
        report.schema_checked = True
        report.issues = [Issue("schema", None, m) for m in writer.validate_gml(staged, schema_dir)]
        if not report.issues:
            os.replace(staged, path)
            report.file = path
    finally:
        staged.unlink(missing_ok=True)
    return report


def _staging(path: Path) -> Path:
    """Where the file is written before the checks: next to its target."""
    return path.with_name(f"{path.stem}.partial{path.suffix}")


@dataclass(frozen=True)
class _HeatLines:
    """Heat demand of the heat lines inside and outside the plan boundary [kWh/a] and how many are cut."""

    inside: float = 0.0
    outside: float = 0.0
    cut: int = 0


def _heat_lines(wld: Optional[gpd.GeoDataFrame], area: BaseGeometry) -> _HeatLines:
    """The heat lines against the plan boundary, computed apart from the mapper to check it."""
    if wld is None or wld.empty:
        return _HeatLines()
    length = pd.to_numeric(wld[cols.LENGTH], errors="coerce")
    density = pd.to_numeric(wld[cols.HEAT_LINE_DENSITY], errors="coerce")
    if cols.HEAT_DEMAND in wld.columns:
        demand = pd.to_numeric(wld[cols.HEAT_DEMAND], errors="coerce")
        density = density.fillna(demand / length)
    else:
        demand = density * length
    carried = (wld.geometry.notna() & ~wld.geometry.is_empty & length.notna() & (length != 0)
               & demand.notna() & (demand != 0) & (density > 0))
    cut = carried & ~wld.geometry.covered_by(area)
    inside = length.where(~cut, wld.geometry.intersection(area).length)
    inside = inside.where(~cut | (inside >= MIN_SEGMENT_LENGTH), 0.0)
    return _HeatLines(
        inside=float((density * inside)[carried].sum()),
        outside=float((density * (length - inside))[carried].sum()),
        cut=int(cut.sum()),
    )


@dataclass(frozen=True)
class _Buildings:
    """The heated buildings against the plan boundary: the points of those inside, their floor area
    [m²] (None if one has none), how many lie outside, how many inside are left out because
    neither type nor construction period is known in their block, and how many written blocks hold a
    single building."""

    points: np.ndarray
    floor_area: Optional[float] = None
    outside: int = 0
    undescribed: int = 0
    single: int = 0


def _buildings(buildings: Optional[gpd.GeoDataFrame], area: BaseGeometry) -> _Buildings:
    """The heated buildings against the plan boundary, computed apart from the mapper to check it."""
    if buildings is None or buildings.empty:
        return _Buildings(np.array([], dtype=object))
    heated = (pd.to_numeric(buildings[cols.HEAT_DEMAND], errors="coerce") > 0).to_numpy()
    points = buildings.geometry[heated].representative_point().to_numpy()
    inside = shapely.within(points, area)
    rows = buildings[heated].drop(columns=buildings.geometry.name).to_dict("records")
    ids = np.array(block_ids(buildings[heated]), dtype=object)
    described = {block for block, row, within in zip(ids, rows, inside) if within and not is_undescribed(row)}
    written = inside & np.fromiter((block in described for block in ids), dtype=bool, count=len(ids))
    floor_area = None
    if cols.FLOOR_AREA in buildings.columns:
        values = pd.to_numeric(buildings[cols.FLOOR_AREA], errors="coerce").to_numpy()[heated][written]
        floor_area = None if np.isnan(values).any() else float(values.sum())
    return _Buildings(points[written], floor_area, int((~inside).sum()), int((inside & ~written).sum()),
                      sum(n == 1 for n in Counter(ids[written]).values()))


@dataclass
class _SupplyAreas:
    """The planning areas against the plan boundary: how many there are, the heat demand [kWh/a] of the
    heated buildings inside (once per area they lie in), how much the areas overlap [m²] and how many
    heated buildings lie in more than one."""

    count: int = 0
    heat: float = 0.0
    overlap: float = 0.0
    shared: int = 0


def _supply_areas(planning_areas: Optional[gpd.GeoDataFrame], buildings: Optional[gpd.GeoDataFrame],
                  area: BaseGeometry) -> _SupplyAreas:
    """The planning areas against the plan boundary, computed apart from the mapper to check it."""
    if planning_areas is None or planning_areas.empty:
        return _SupplyAreas()
    parts = shapely.intersection(shapely.make_valid(planning_areas.geometry.to_numpy()), area)
    result = _SupplyAreas(len(parts), overlap=float(shapely.area(parts).sum() - unary_union(parts).area))
    if buildings is not None and not buildings.empty:
        demand = pd.to_numeric(buildings[cols.HEAT_DEMAND], errors="coerce").to_numpy()
        points = buildings.geometry[demand > 0].representative_point().to_numpy()
        point, _ = shapely.STRtree(parts).query(points, predicate="within")
        result.heat = float(demand[demand > 0][point].sum())
        result.shared = int((np.bincount(point, minlength=1) > 1).sum())
    return result


def _notes(config: XWPExportConfig, boundary, heat_lines: _HeatLines, buildings: _Buildings, supply: _SupplyAreas,
           left_out: list[str]) -> list[str]:
    """What the user should know about the written plan; no findings."""
    notes = ["plan boundary: the boundary passed to the export" if boundary is not None
             else "plan boundary: the union of the parcels (no boundary passed)"]
    if left_out:
        counts = ", ".join(f"{n} {name}" for name, n in sorted(Counter(left_out).items()))
        notes.append(f"outside the plan boundary, left out: {counts}")
    if not supply.count:
        notes.append("no planning area: the file holds no supply area")
    if supply.overlap > 1.0:  # m²; below it rounding along a common border
        notes.append(f"supply areas overlap by {supply.overlap / 10_000:.2f} ha; "
                     f"heated buildings counted in more than one: {supply.shared}")
    if heat_lines.cut:
        _, attribute = mapping.written_from(mapping.HEAT_LINE, "column", cols.HEAT_DEMAND)
        notes.append(f"heat lines cut at the plan boundary: {heat_lines.cut}; "
                     f"{heat_lines.outside * attribute.factor:.1f} {attribute.uom} of their heat demand "
                     "lies outside and is not exported")
    if buildings.outside:
        notes.append(f"heated buildings outside the plan boundary, in no building block: {buildings.outside}")
    if buildings.undescribed:
        notes.append("heated buildings without building type and construction period, in no building block: "
                     f"{buildings.undescribed}")
    if buildings.single:
        notes.append(f"building blocks of a single building: {buildings.single}; whether to publish them is "
                     "the municipality's decision (data protection)")
    if config.mode == "fragment":
        if not config.plan_id:
            to_plan, _ = mapping.written_from(mapping.AREA, "reference", "plan")
            notes.append(f"no plan_id: {mapping.AREA}.{to_plan} refers to the derived id {builder.plan_id(config)}; "
                         "replace it with the id of the municipality's plan when merging")
        number, _ = mapping.written_from(mapping.AREA, "config", "area_number")
        notes.append(f"{mapping.AREA}.{number} {config.area_number} has to be unique within the municipality's plan")
    return notes


def _crs(state: PipelineState):
    frame = next((f for f in (state.wld_gdf, state.buildings_gdf) if f is not None), None)
    if frame is None or frame.crs is None:
        raise ValueError("The export needs the analysis (wld_gdf / buildings_gdf) with a CRS.")
    crs = frame.crs
    if not crs.is_projected or crs.axis_info[0].unit_name not in ("metre", "meter") or crs.to_epsg() is None:
        raise ValueError(f"XWaermeplan needs a projected CRS in metres with an EPSG code, not {crs.name}.")
    return crs


def _networks(state: PipelineState, networks) -> list[NetworkResult]:
    if networks is None:
        has_net = state.net_gdf is not None and not state.net_gdf.empty
        networks = [state] if has_net else []
    return [n if isinstance(n, NetworkResult) else NetworkResult(n) for n in networks]


def _boundary(state: PipelineState, boundary, crs) -> BaseGeometry:
    if boundary is None:
        if state.parcels_gdf is None or state.parcels_gdf.empty:
            raise ValueError("The export needs a plan boundary: pass boundary= or provide parcels_gdf.")
        boundary = state.parcels_gdf
    if isinstance(boundary, (gpd.GeoDataFrame, gpd.GeoSeries)):
        if boundary.crs is not None and boundary.crs != crs:
            boundary = boundary.to_crs(crs)
        boundary = unary_union(list(boundary.geometry))
    area = polygonal(boundary)
    if area is None:
        raise ValueError("The plan boundary has no area.")
    return area


def _clip(records, area) -> tuple[list[dict], list[str]]:
    """Cut the areas of the map features to the plan boundary; ``(kept, classes left out)``.

    The planning areas are drawn by hand and the network areas are buffers
    around routes, so at the edge of the analysis they reach beyond it; a plan content outside the plan makes no sense, and
    an area wholly outside is left out. Their attributes stay those of the
    F|Heat result. The heat lines are cut by their mapper, which recalculates
    length and heat demand.
    """
    kept, left_out = [], []
    for r in records:
        geom = r["geometry"]
        if geom is None or geom.geom_type != "MultiPolygon" or area.covers(geom):
            kept.append(r)
            continue
        inside = polygonal(geom.intersection(area))
        if inside is None:
            left_out.append(r["featuretype"])
            continue
        kept.append({**r, "geometry": inside})
    return kept, left_out


def _consistency(records, nets, area, config, heat_lines: _HeatLines, buildings: _Buildings,
                 supply: _SupplyAreas) -> list[Issue]:
    """The export must agree with the F|Heat result it came from."""
    issues = []
    reach = area.buffer(BOUNDARY_TOLERANCE)
    for r in records:
        label = f"{r['featuretype']} {r['key']}"
        geom = r["geometry"]
        if geom is None and r["featuretype"] == mapping.AREA:
            continue  # mode plan: the boundary is the plan's
        if geom is None or geom.is_empty:
            issues.append(Issue("consistency", label, "geometry is empty"))
        elif not geom.is_valid:
            issues.append(Issue("consistency", label, "geometry is not valid"))
        elif not reach.covers(geom):
            issues.append(Issue("consistency", label, "geometry reaches beyond the plan boundary"))

    heat, attribute = mapping.written_from(mapping.HEAT_LINE, "column", cols.HEAT_DEMAND)
    exported = sum(r["properties"].get(heat, {}).get("value", 0.0) for r in records
                   if r["featuretype"] == mapping.HEAT_LINE)
    expected = heat_lines.inside * attribute.factor
    if abs(exported - expected) > SUM_TOLERANCE * max(abs(expected), 1.0) + 1e-3:
        issues.append(Issue("consistency", None,
                            f"{heat} of the heat lines {exported:.3f} {attribute.uom} != heat demand of the "
                            f"street segments inside the plan boundary {expected:.3f} {attribute.uom}"))

    length, attribute = mapping.written_from(mapping.HEAT_NETWORK, "summary", cols.TOTAL_NETWORK_LENGTH)
    by_key = {net.key: net for net in nets}
    for record in (r for r in records if r["featuretype"] == mapping.HEAT_NETWORK):
        expected = float(by_key[record["key"]].state.result_summary[cols.TOTAL_NETWORK_LENGTH]) * attribute.factor
        exported = record["properties"].get(length, {}).get("value")
        if exported is None or abs(exported - expected) > 1e-6:
            issues.append(Issue("consistency", f"{mapping.HEAT_NETWORK} {record['key']}",
                                f"{length} {exported} {attribute.uom} != network length {expected} {attribute.uom}"))

    heat, attribute = mapping.written_from(config.supply_area_class, "column", cols.HEAT_DEMAND)
    exported = sum(r["properties"].get(heat, {}).get("value", 0.0) for r in records
                   if r["featuretype"] == config.supply_area_class)
    expected = supply.heat * attribute.factor
    if abs(exported - expected) > SUM_TOLERANCE * max(abs(expected), 1.0) + 1e-3:
        issues.append(Issue("consistency", None,
                            f"{heat} of the supply areas {exported:.3f} {attribute.uom} != heat demand of the "
                            f"heated buildings inside them {expected:.3f} {attribute.uom}"))

    blocks = [r for r in records if r["featuretype"] == mapping.BUILDING_BLOCK]
    point, _ = shapely.STRtree([r["geometry"] for r in blocks]).query(buildings.points, predicate="within")
    misplaced = int((np.bincount(point, minlength=len(buildings.points)) != 1).sum())
    if misplaced:
        issues.append(Issue("consistency", None, f"{misplaced} heated buildings inside the plan boundary "
                                                 f"do not lie in exactly one {mapping.BUILDING_BLOCK}"))
    if buildings.floor_area is not None:
        floor, attribute = mapping.written_from(mapping.BUILDING_BLOCK, "column", cols.FLOOR_AREA)
        exported = sum(r["properties"].get(floor, {}).get("value", 0.0) for r in blocks)
        expected = buildings.floor_area * attribute.factor
        rounding = len(blocks) * 10 ** -mapping.DECIMALS  # each block's value is rounded
        if abs(exported - expected) > SUM_TOLERANCE * max(abs(expected), 1.0) + rounding:
            issues.append(Issue("consistency", None,
                                f"{floor} of the building blocks {exported:.6f} {attribute.uom} != floor area of the "
                                f"heated buildings inside the plan boundary {expected:.6f} {attribute.uom}"))
    return issues


def _conformity(records, config: XWPExportConfig) -> list[Issue]:
    """The conformity conditions of the schema documentation (``mapping.CONFORMITY``)."""
    issues = []
    for condition in mapping.CONFORMITY:
        for r in (r for r in records if r["featuretype"] == condition.class_name):
            if not condition.applies(config, r["properties"]):
                continue
            missing = [name for name in condition.attributes if name not in r["properties"]]
            if missing:
                issues.append(Issue("conformity", f"{r['featuretype']} {r['key']}",
                                    f"{', '.join(missing)} missing: {condition.reason}"))
    return issues
