"""Golden file test: the Burgsteinfurt example as XWaermeplan, offline.

Runs the real pipeline on ``tests/fixtures/xwp/burgsteinfurt_auszug.gpkg``
(LANUV buildings and streets, ALKIS parcels around the example planning
area): NRW building processing, analysis, Dijkstra network from the example
heat source, then the export. The key figures are compared with
``golden_burgsteinfurt.json`` so a change of the mapping shows up in review.
After an intended change regenerate the file with

    FHEAT_UPDATE_GOLDEN=1 python -m pytest tests/test_xwp_golden.py

and check the diff.
"""
from __future__ import annotations

import datetime
import json
import os
from collections import Counter, defaultdict
from pathlib import Path

import geopandas as gpd
import pytest
from shapely.geometry import Point, Polygon

etree = pytest.importorskip("lxml.etree")

from fheat_core.export.xwp import NetworkResult, XWPExportConfig, export_xwaermeplan, mapping  # noqa: E402
from fheat_core.selection import in_planning_area  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "xwp"
EXCERPT = FIXTURES / "burgsteinfurt_auszug.gpkg"
GOLDEN = FIXTURES / "golden_burgsteinfurt.json"
XSD = FIXTURES / "xsd-1.0"
GML = "{http://www.opengis.net/gml/3.2}"
SOURCE_LONLAT = (7.3268, 52.1592)  # heat source of examples/burgsteinfurt.py


def burgsteinfurt_state(tmp_path):
    from fheat_core.adapters.base import DataAdapter
    from fheat_core.config import FHeatConfig
    from fheat_core.orchestrator import FHeatOrchestrator
    from fheat_core.state import Phase
    from fheat_nrw.adapter.data_adapter import NRWDataAdapter
    from fheat_nrw.processing import process_buildings, process_streets

    raw = gpd.read_file(EXCERPT, layer="gebaeude")
    parcels = gpd.read_file(EXCERPT, layer="flurstuecke")
    streets = gpd.read_file(EXCERPT, layer="strassen").explode(index_parts=False).reset_index(drop=True)
    streets = process_streets(streets)
    functions, age_classes = NRWDataAdapter(city_name="Burgsteinfurt")._load_building_info()
    buildings = process_buildings(raw, parcels, functions, age_classes, "RW_WW")

    class Offline(DataAdapter):
        def fetch_buildings(self):
            return buildings

        def fetch_streets(self):
            return streets

        def fetch_parcels(self):
            return parcels

    orch = FHeatOrchestrator(config=FHeatConfig(output_dir=str(tmp_path), year=2022), adapter=Offline())
    orch.run_until(Phase.STATUS)
    crs = orch.state.buildings_gdf.crs
    orch.state.planning_area_gdf = gpd.read_file(EXCERPT, layer="planungsgebiet").to_crs(crs)
    orch.state.source_gdf = gpd.GeoDataFrame(geometry=[Point(*SOURCE_LONLAT)], crs="EPSG:4326").to_crs(crs)
    orch.run_until(Phase.RESULTS)
    return orch.state


@pytest.fixture(scope="module")
def export(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("burgsteinfurt")
    state = burgsteinfurt_state(tmp)
    config = XWPExportConfig(
        plan_name="Wärmeplan Burgsteinfurt (Test)", municipality_name="Steinfurt",
        municipality_key="05566084", base_year=2022,
        plan_status="5000", reporting="9000", decision_date=datetime.date(2026, 6, 30),
    )
    report = export_xwaermeplan(state, config, tmp / "plan.gml",
                                networks=[NetworkResult(state, name="Netz Zentrum")], schema_dir=XSD)
    return state, report


def key_figures(report) -> dict:
    """What a change of the mapping should make visible: counts, sums, the network, the building blocks,
    findings and notes."""
    ns = f"{{{mapping.NAMESPACE}}}"
    root = etree.parse(str(report.file)).getroot()
    sums = defaultdict(float)
    for feature in root.iterfind("./*/*"):
        for prop in ("waermeMenge", "laenge", "nutzflaeche"):
            value = feature.findtext(f"{ns}{prop}")
            if value is not None:
                sums[f"{etree.QName(feature).localname}.{prop}"] += float(value)
    [netz] = root.iter(f"{ns}WP_Waermenetz")

    def ring_area(ring):
        numbers = [float(v) for v in ring.findtext(f"{GML}LinearRing/{GML}posList").split()]
        return Polygon(list(zip(numbers[::2], numbers[1::2]))).area

    area = (sum(map(ring_area, netz.iter(f"{GML}exterior"))) - sum(map(ring_area, netz.iter(f"{GML}interior"))))

    def codes(class_name, prop):
        return dict(sorted(Counter(e.text for e in root.iterfind(f"./*/{ns}{class_name}/{ns}{prop}")).items()))

    return {
        "counts": dict(sorted(report.counts.items())),
        "sums": {k: round(v, 1) for k, v in sorted(sums.items())},
        "network": {"anzahlGebaeudeAnschluss": int(netz.findtext(f"{ns}anzahlGebaeudeAnschluss")),
                    "temperatur": float(netz.findtext(f"{ns}temperatur")), "flaeche_ha": round(area / 10_000, 1)},
        "eignungWaermenetz": codes("WP_WaermeversorgungsgebietZieljahr", "eignungWaermenetz"),
        "baublock": {prop: codes("WP_GebaeudeBaublock", prop) for prop in ("gebaeudetyp", "ueberwiegendBaujahrJZ")},
        "issues": sorted(f"{i.level}: {i.feature or ''} {i.message}".strip() for i in report.issues),
        "notes": report.notes,
    }


def test_key_figures_match_the_golden_file(export):
    _, report = export
    figures = json.loads(json.dumps(key_figures(report), ensure_ascii=False))
    if os.environ.get("FHEAT_UPDATE_GOLDEN"):
        GOLDEN.write_text(json.dumps(figures, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    assert figures == json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_example_is_schema_valid(export):
    _, report = export
    assert report.schema_checked
    assert [i for i in report.issues if i.level != "consistency"] == []


def test_example_agrees_with_the_pipeline(export):
    state, report = export
    figures = key_figures(report)
    summary = state.result_summary
    assert figures["sums"]["WP_Waermenetz.laenge"] == round(summary["total_network_length_m"], 1)
    assert figures["network"]["anzahlGebaeudeAnschluss"] == summary["total_buildings"]
    buildings = state.buildings_gdf
    assert figures["counts"]["WP_WaermeversorgungsgebietZieljahr"] == 1  # the planning area
    assert figures["sums"]["WP_WaermeversorgungsgebietZieljahr.waermeMenge"] == pytest.approx(
        buildings.loc[in_planning_area(buildings, state.planning_area_gdf), "heat_demand"].sum() / 1000, abs=0.1)
    # every heated building lies inside the plan boundary, the parcels
    assert buildings.representative_point().within(state.parcels_gdf.union_all()).all()
    assert figures["counts"]["WP_GebaeudeBaublock"] == buildings["block_id"].nunique() + buildings["block_id"].isna().sum()
    assert figures["sums"]["WP_GebaeudeBaublock.nutzflaeche"] == pytest.approx(
        buildings["floor_area"].sum() / 10_000, abs=0.1)
