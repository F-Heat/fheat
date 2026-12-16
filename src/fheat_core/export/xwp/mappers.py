"""F|Heat results -> XWaermeplan feature records (plain dicts).

One function per target class picks the F|Heat objects (rows, networks)
and their geometry; :func:`fill` takes every attribute
from the class's table in :mod:`fheat_core.export.xwp.mapping`, the values
F|Heat derives from :data:`RULES`. A record is

    {"featuretype": "WP_Waermelinie", "key": "<stable F|Heat key>",
     "geometry": <shapely geometry or None>, "geometry_property": "position",
     "properties": {...}}

The builder adds ids and references. The attribute choices are documented in ``docs/xwp_mapping.md``.
"""
from __future__ import annotations

import dataclasses
import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

import geopandas as gpd
import pandas as pd
import shapely
from shapely.geometry import MultiLineString, MultiPolygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from fheat_core import columns as cols
from fheat_core.export.xwp import mapping
from fheat_core.export.xwp.config import XWPExportConfig
from fheat_core.state import PipelineState

KEY_PRECISION = 0.1  # m; geometries that differ less get the same key
MIN_SEGMENT_LENGTH = 0.5  # m; a heat line cut to the plan boundary shorter than this is left out


@dataclass
class NetworkResult:
    """One calculated network for the export.

    ``state`` needs ``net_gdf`` and ``result_summary`` (phase RESULTS).
    ``key`` keeps the feature id stable across reruns; default: ``name``,
    else the position in the list. Every network gets
    ``XWPExportConfig.network_status``.
    """

    state: PipelineState
    name: Optional[str] = None
    key: Optional[str] = None
    operator: Optional[str] = None


@dataclass
class Source:
    """What one feature is filled from: the config, an F|Heat row or a network, as far as the class needs them.

    A building block has its ``buildings``, their sums as ``row`` and its ``key``.
    """

    config: Optional[XWPExportConfig] = None
    row: Optional[dict] = None
    network: Optional[NetworkResult] = None
    key: Optional[str] = None
    buildings: Sequence[dict] = ()

    @property
    def summary(self) -> dict:
        return self.network.state.result_summary


def suitability_stage(heat_demand_density, thresholds: Optional[tuple[float, float, float]]) -> Optional[str]:
    """Proposed suitability stage for a heat network from the heat demand density [MWh/(ha·a)]."""
    value = _number(heat_demand_density)
    if value is None or thresholds is None:
        return None
    for stage, bound in zip(mapping.SUITABILITY_STAGES, thresholds):
        if value >= bound:
            return stage
    return mapping.SUITABILITY_STAGES[-1]


def _no_statement(source: Source) -> Optional[str]:
    """Stage "no statement" for a Prüfgebiet, else None."""
    return mapping.NO_STATEMENT if source.config.supply_type in mapping.NO_STATEMENT_SUPPLY_TYPES else None


def _suitability(source: Source) -> Optional[str]:
    """The stage for a heat network: no statement for a Prüfgebiet, else from the thresholds, if set."""
    return _no_statement(source) or suitability_stage(
        source.row.get(cols.HEAT_DEMAND_DENSITY), source.config.suitability_thresholds)


def building_type_code(building: dict) -> str:
    """WP_GebaeudeTyp of one building: from its ALKIS function, else from its building type, else unknown."""
    code = mapping.FUNCTION_TYPES.get(_alkis_function(building.get(cols.FUNCTION)))
    if code is None:
        code = mapping.BUILDING_TYPE_CODES.get(_text(building.get(cols.BUILDING_TYPE)), mapping.UNKNOWN)
    return code


def construction_period_code(building: dict) -> str:
    """WP_BaualtersklasseJZ of one building: from its construction year, else its LANUV age class, else unknown.

    A building the NRW adapter merged from parts of different age classes
    ("1945, 2022") is unknown unless the classes fall into one period.
    """
    year = _number(building.get(cols.CONSTRUCTION_YEAR))
    if year is not None and year > 0:  # 0 is a common placeholder for "unknown"
        return mapping.construction_period(int(year), int(year))
    age = _text(building.get(cols.AGE))
    periods = {mapping.AGE_PERIODS.get(part.strip()) for part in age.split(",")} if age else {None}
    return periods.pop() if len(periods) == 1 and None not in periods else mapping.UNKNOWN


def is_undescribed(building: dict) -> bool:
    """Neither type nor construction period is known: a block of such buildings must not be written
    (WP_GebaeudeBaublock 8)."""
    return building_type_code(building) == construction_period_code(building) == mapping.UNKNOWN


def _predominant(code: Callable[[dict], str], buildings: Sequence[dict]) -> str:
    """The code most buildings of a block have, at a tie the one with more floor area; unknown only if all are."""
    count, floor_area = Counter(), Counter()
    for building in buildings:
        value = code(building)
        if value != mapping.UNKNOWN:
            count[value] += 1
            floor_area[value] += _number(building.get(cols.FLOOR_AREA)) or 0.0
    return max(count, key=lambda value: (count[value], floor_area[value], value), default=mapping.UNKNOWN)


#: Values F|Heat derives, by the name the tables give as source "rule"
RULES: dict[str, Callable[[Source], object]] = {
    "suitability": _suitability,
    # decentral and hydrogen supply: F|Heat has no assessment, only the stage of a Prüfgebiet
    "no_statement": _no_statement,
    "interim_year": lambda source: mapping.INTERIM_YEAR_CODE[source.config.supply_year],
    "block_id": lambda source: source.key,
    "building_type": lambda source: _predominant(building_type_code, source.buildings),
    "construction_period": lambda source: _predominant(construction_period_code, source.buildings),
}


def fill(class_name: str, source: Source) -> dict:
    """The attributes of ``class_name`` from its table; missing values, geometry and references left out."""
    properties = {}
    for name, attribute in mapping.CLASSES[class_name].items():
        value = _value(attribute, source)
        if value is not None:
            properties[name] = value
    return properties


def _value(attribute: mapping.Attribute, source: Source):
    if attribute.source in ("geometry", "reference"):
        return None
    if attribute.source == "nested":
        nested = {}
        for name, inner in mapping.CLASSES[attribute.name].items():
            value = _value(inner, source)
            if value is None:
                return None  # a data type is written whole or not at all
            nested[name] = value
        return nested
    if attribute.source == "column":
        raw = source.row.get(attribute.name)
    elif attribute.source == "summary":
        raw = source.summary.get(attribute.name)
    elif attribute.source == "config":
        raw = getattr(source.config, attribute.name)
    elif attribute.source == "network":
        raw = getattr(source.network, attribute.name)
    elif attribute.source == "rule":
        raw = RULES[attribute.name](source)
    else:
        raise ValueError(f"unknown source {attribute.source!r}")
    return attribute.convert(raw)


# ------------------------------------------------------------------
# Plan and area
# ------------------------------------------------------------------

def plan_key(config: XWPExportConfig) -> str:
    """Stable key of the plan: its name (mode plan), the municipality's plan id or "" (fragment)."""
    return config.plan_name if config.mode == "plan" else (config.plan_id or "")


def map_plan(config: XWPExportConfig, boundary: BaseGeometry) -> list[dict]:
    """The plan (mode "plan" only) and its one area.

    The plan boundary goes to the plan; the area carries it only in mode
    "fragment", since the standard wants it there only if it differs.

    The key of the area includes its boundary, so two exports into the same
    plan with different boundaries get different areas.
    """
    area = polygonal(boundary)
    source = Source(config)
    records = []
    if config.mode == "plan":
        records.append(_record(mapping.PLAN, plan_key(config), area, fill(mapping.PLAN, source)))
    key = f"{plan_key(config)}/{config.area_number}/{geometry_key(area)}"
    records.append(_record(mapping.AREA, key, None if config.mode == "plan" else area,
                           fill(mapping.AREA, source)))
    return records


# ------------------------------------------------------------------
# Heat lines (WPG Anlage 2 I.2.2)
# ------------------------------------------------------------------

def map_waermelinien(wld_gdf: Optional[gpd.GeoDataFrame], boundary: Optional[BaseGeometry] = None) -> list[dict]:
    """One heat line per street segment with heat demand and length.

    The WLD schema does not require the heat demand; without the column it
    is density times length. A segment that leaves ``boundary`` is cut to
    it: the length is the part inside, the density stays, the heat demand is
    density times that length. A part shorter than
    :data:`MIN_SEGMENT_LENGTH` is left out.
    """
    if wld_gdf is None or wld_gdf.empty:
        return []
    records = []
    for row in wld_gdf.to_dict("records"):
        length = _number(row.get(cols.LENGTH))
        density = _number(row.get(cols.HEAT_LINE_DENSITY))
        demand = _number(row.get(cols.HEAT_DEMAND)) if cols.HEAT_DEMAND in row else (
            density * length if density is not None and length is not None else None
        )
        line = lineal(row["geometry"])
        if not length or not demand or line is None:
            continue  # segments without heat demand carry no heat line
        if density is None:
            density = demand / length
        if density <= 0:
            continue  # a heat line needs a density above 0 (WP_Waermelinie 17)
        if boundary is not None and not boundary.covers(line):
            line = lineal(line.intersection(boundary))
            if line is None or line.length < MIN_SEGMENT_LENGTH:
                continue
            length, demand = line.length, density * line.length
        values = {cols.LENGTH: length, cols.HEAT_DEMAND: demand, cols.HEAT_LINE_DENSITY: density}
        records.append(_record(mapping.HEAT_LINE, geometry_key(line), line,
                               fill(mapping.HEAT_LINE, Source(row=values))))
    return records


# ------------------------------------------------------------------
# Heat networks (WPG Anlage 2 I.2.8 a)
# ------------------------------------------------------------------

def named(networks: Sequence[NetworkResult]) -> list[NetworkResult]:
    """The networks with name and key: without a name "Netz <n>", without a key the name, else "N<nn>".

    Raises ValueError when two networks end up with the same key; the export
    looks networks up by key, so one would be checked against the other.
    """
    out = [
        dataclasses.replace(net, name=net.name or f"Netz {i}", key=net.key or net.name or f"N{i:02d}")
        for i, net in enumerate(networks, start=1)
    ]
    keys = [net.key for net in out]
    repeated = sorted({k for k in keys if keys.count(k) > 1})
    if repeated:
        raise ValueError(
            f"Several networks have the key {', '.join(map(repr, repeated))}: give them different names or keys."
        )
    return out


def map_waermenetze(networks: Sequence[NetworkResult], config: XWPExportConfig, crs) -> list[dict]:
    """One heat network per calculated network, keyed as in :func:`named`.

    The area is a buffer of ``config.resolved_network_buffer`` around every
    edge of the network (route, house and source connections), dissolved, as
    in the technical plan.
    """
    records = []
    for net in named(networks):
        state = net.state
        if state.net_gdf is None or state.net_gdf.empty or not state.result_summary:
            raise ValueError(f"network {net.name!r} has no result (net_gdf and result_summary of phase RESULTS).")
        edges = to_crs(state.net_gdf, crs)
        area = polygonal(unary_union(list(edges.geometry)).buffer(config.resolved_network_buffer))
        records.append(_record(mapping.HEAT_NETWORK, net.key, area,
                               fill(mapping.HEAT_NETWORK, Source(config, network=net))))
    return records


# ------------------------------------------------------------------
# Supply areas
# ------------------------------------------------------------------

def map_versorgungsgebiete(planning_area_gdf: Optional[gpd.GeoDataFrame], buildings_gdf: Optional[gpd.GeoDataFrame],
                           config: XWPExportConfig, boundary: BaseGeometry) -> list[dict]:
    """One supply area per planning area drawn by the planner, class after ``config.supply_year``.

    A supply area is a "beplantes Teilgebiet" (WPG § 3, quoted by the XSD):
    parcels or blocks the planning authority groups to examine their heat
    supply. The suitability polygons are a result of the analysis, not such a
    choice, and are not written. The heat demand is that of the heated
    buildings whose representative point lies inside the area and
    ``boundary``; where areas overlap, a building counts in each.

    Every area gets ``config.supply_type``; F|Heat makes no decision per
    area. In the target-year class every suitability stage is "no statement"
    for a Prüfgebiet; otherwise the heat network stage comes from the heat demand density when
    ``config.suitability_thresholds`` is set.
    """
    if planning_area_gdf is None or planning_area_gdf.empty:
        return []
    if buildings_gdf is None:
        points, demand = gpd.GeoSeries(), pd.Series(dtype=float)
    else:
        points = buildings_gdf.representative_point()
        demand = pd.to_numeric(buildings_gdf[cols.HEAT_DEMAND], errors="coerce").clip(lower=0).fillna(0.0)
    class_name = config.supply_area_class
    records = []
    for geometry in planning_area_gdf.geometry:
        area = polygonal(geometry)
        if area is None:
            continue
        inside = area.intersection(boundary)
        heat = float(demand[points.within(inside).to_numpy()].sum())
        row = {cols.HEAT_DEMAND: heat,
               cols.HEAT_DEMAND_DENSITY: heat / 1000 / (inside.area / 10_000) if inside.area else None}
        records.append(_record(class_name, geometry_key(area), area, fill(class_name, Source(config, row=row))))
    return records


# ------------------------------------------------------------------
# Building blocks (WPG Anlage 2 I.2.5, I.2.6)
# ------------------------------------------------------------------

def map_baubloecke(buildings_gdf: Optional[gpd.GeoDataFrame], boundary: BaseGeometry) -> list[dict]:
    """One WP_GebaeudeBaublock per building block: the heated buildings with the same ``block_id``.

    A heated building (heat demand > 0) counts when its representative point
    lies inside ``boundary``. The area of a block is the footprints of its
    buildings, cut to ``boundary``; type and construction period are the
    predominant ones (:func:`_predominant`). A building without ``block_id``
    is a block of its own ("ein Gebäude oder mehrere", WPG § 3), keyed by the
    hash of its area. A block of unknown type and construction period is left
    out (:func:`is_undescribed`). WP_EnergieBaublock is not written: its heat
    demand is "Erzeugernutzwärme", F|Heat's is useful heat (LANUV
    "Nutzenergie").
    """
    if buildings_gdf is None or buildings_gdf.empty:
        return []
    demand = pd.to_numeric(buildings_gdf[cols.HEAT_DEMAND], errors="coerce")
    heated = buildings_gdf[(demand > 0).to_numpy()]
    heated = heated[heated.representative_point().within(boundary).to_numpy()]
    blocks: dict[object, list[dict]] = {}
    for block_id, row in zip(block_ids(heated), heated.to_dict("records")):
        blocks.setdefault(block_id, []).append(row)
    records = []
    for block_id, rows in blocks.items():
        if all(map(is_undescribed, rows)):
            continue
        footprints = [shapely.make_valid(row[heated.geometry.name]) for row in rows]
        area = polygonal(unary_union([f if boundary.covers(f) else f.intersection(boundary) for f in footprints]))
        if area is None:
            continue
        floor_areas = [_number(row.get(cols.FLOOR_AREA)) for row in rows]
        source = Source(row={cols.FLOOR_AREA: None if None in floor_areas else sum(floor_areas)}, buildings=rows,
                        key=block_id if isinstance(block_id, str) else geometry_key(area))
        records.append(_record(mapping.BUILDING_BLOCK, source.key, area, fill(mapping.BUILDING_BLOCK, source)))
    return records


def block_ids(buildings: gpd.GeoDataFrame) -> list:
    """The ``block_id`` of every building; for one without, its position (a number) as a block of its own."""
    ids = buildings[cols.BLOCK_ID] if cols.BLOCK_ID in buildings.columns else [None] * len(buildings)
    return [_text(value) or position for position, value in enumerate(ids)]


# ------------------------------------------------------------------
# Geometry helpers
# ------------------------------------------------------------------

def polygonal(geometry) -> Optional[MultiPolygon]:
    """The polygon parts of a geometry as one valid MultiPolygon; None if there are none."""
    if geometry is None or geometry.is_empty:
        return None
    parts = [g for g in shapely.get_parts(shapely.make_valid(geometry)) if g.geom_type in ("Polygon", "MultiPolygon")]
    polys = [p for g in parts for p in shapely.get_parts(g) if not p.is_empty]
    return MultiPolygon(polys) if polys else None


def lineal(geometry) -> Optional[MultiLineString]:
    """The line parts of a geometry as one MultiLineString; None if there are none."""
    if geometry is None or geometry.is_empty:
        return None
    lines = [g for g in shapely.get_parts(geometry) if g.geom_type == "LineString" and not g.is_empty]
    return MultiLineString(lines) if lines else None


def geometry_key(geometry: BaseGeometry) -> str:
    """Stable key of a geometry: hash of its normalised WKT at 0.1 m."""
    rounded = shapely.normalize(shapely.set_precision(geometry, KEY_PRECISION))
    return hashlib.sha1(shapely.to_wkt(rounded, rounding_precision=1).encode()).hexdigest()[:16]


def to_crs(gdf: gpd.GeoDataFrame, crs) -> gpd.GeoDataFrame:
    if crs is None or gdf.crs is None or gdf.crs == crs:
        return gdf
    return gdf.to_crs(crs)


def _record(class_name: str, key: str, geometry, properties: dict) -> dict:
    return {
        "featuretype": class_name,
        "key": str(key),
        "geometry": geometry,
        "geometry_property": mapping.geometry_property(class_name),
        "properties": properties,
    }


def _number(value) -> Optional[float]:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _text(value) -> Optional[str]:
    """A text value stripped; None for a missing one."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    return str(value).strip() or None


def _alkis_function(value) -> Optional[str]:
    """The four digits of an ALKIS Gebäudefunktion, also in the CityGML form "31001_1010"."""
    match = re.fullmatch(r"(?:\d+_)?(\d{4})", _text(value) or "")
    return match.group(1) if match else None
