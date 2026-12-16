"""export_xwaermeplan on the stub pipeline: build, write, check, read back."""
from __future__ import annotations

import dataclasses
import datetime
import shutil
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, Polygon, box
from shapely.ops import unary_union

etree = pytest.importorskip("lxml.etree")

from fheat_core import columns as cols  # noqa: E402
from fheat_core.config import FHeatConfig  # noqa: E402
from fheat_core.export.xwp import NetworkResult, XWPExportConfig, mapping  # noqa: E402
from fheat_core.export.xwp import export_xwaermeplan as export_to  # noqa: E402
from fheat_core.orchestrator import FHeatOrchestrator  # noqa: E402

XSD = Path(__file__).resolve().parent / "fixtures" / "xwp" / "xsd-1.0"
PLAN_ID = "6a2f41a3-c54c-4ce8-92d2-0324e1c32e22"
# the stub street runs beyond the parcels; the plan area covers it
AREA = box(-50, -50, 250, 100)
GML, XLINK = "{http://www.opengis.net/gml/3.2}", "{http://www.w3.org/1999/xlink}"
PRIVACY_NOTE = ("building blocks of a single building: 3; whether to publish them is the "
                "municipality's decision (data protection)")


def planning_areas(state, *geometries):
    return gpd.GeoDataFrame(geometry=list(geometries), crs=state.buildings_gdf.crs)


@pytest.fixture
def state(stub_adapter, tmp_path):
    """The stub pipeline until RESULTS, with one planning area around its three buildings."""
    orch = FHeatOrchestrator(config=FHeatConfig(output_dir=str(tmp_path / "out")),
                             adapter=stub_adapter)
    orch.run_all()
    orch.state.planning_area_gdf = planning_areas(orch.state, box(0, 0, 150, 50))
    orch.state.buildings_gdf[cols.BUILDING_TYPE] = "EFH"  # a building without type and period is no block
    return orch.state


@pytest.fixture
def config():
    return XWPExportConfig(
        plan_name="Wärmeplan Test", municipality_name="Steinfurt", municipality_key="05566084",
        base_year=2022, plan_status="5000", reporting="9000", decision_date=datetime.date(2026, 6, 30),
    )


def export_xwaermeplan(*args, schema_dir=XSD, **kwargs):
    return export_to(*args, schema_dir=schema_dir, **kwargs)


class Element:
    """One object of a written GML, read without the code that wrote it."""

    def __init__(self, element):
        self.element, self.name = element, etree.QName(element).localname
        self.id = element.get(f"{GML}id")

    def _child(self, attribute):
        return self.element.find(f".//{{{mapping.NAMESPACE}}}{attribute}")

    def has(self, attribute) -> bool:
        return self._child(attribute) is not None

    def text(self, attribute) -> str:
        return self._child(attribute).text

    def number(self, attribute) -> float:
        return float(self.text(attribute))

    def uom(self, attribute) -> str:
        return self._child(attribute).get("uom")

    def href(self, attribute) -> str:
        return self._child(attribute).get(f"{XLINK}href")

    def geometry(self, attribute="position"):
        """The union of the parts of a MultiSurface (exteriors less interiors) or MultiCurve."""
        def line(node):
            numbers = [float(v) for v in node.findtext(f".//{GML}posList").split()]
            return list(zip(numbers[::2], numbers[1::2]))

        root = self._child(attribute)
        parts = [LineString(line(n)) for n in root.iter(f"{GML}LineString")]
        parts += [Polygon(line(n.find(f"{GML}exterior")), [line(i) for i in n.iterfind(f"{GML}interior")])
                  for n in root.iter(f"{GML}Polygon")]
        return unary_union(parts)


def read(path) -> dict[str, list[Element]]:
    """``{class: objects}`` of a written GML."""
    objects = defaultdict(list)
    for element in etree.parse(str(path)).getroot().iterfind("./*/*"):
        objects[etree.QName(element).localname].append(Element(element))
    return objects


def ids(path) -> set[str]:
    return {o.id for objects in read(path).values() for o in objects}


def test_plan_is_written_and_schema_valid(state, config, tmp_path):
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", schema_dir=XSD, boundary=AREA)
    assert report.ok, report.issues
    assert report.schema_checked
    assert report.file == tmp_path / "plan.gml" and report.file.is_file()
    assert report.counts == {
        "WP_Plan": 1, "WP_Bereich": 1, "WP_Waermelinie": 1, "WP_Waermenetz": 1,
        "WP_WaermeversorgungsgebietZieljahr": 1,  # the planning area, not the suitability polygons
        "WP_GebaeudeBaublock": 3,  # the stub buildings have no block id: one each
    }
    assert report.notes == ["plan boundary: the boundary passed to the export", PRIVACY_NOTE]


def test_round_trip_keeps_ids_and_values(state, config, tmp_path):
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    gml = read(report.file)
    assert {name: len(objects) for name, objects in gml.items()} == report.counts
    [netz] = gml["WP_Waermenetz"]
    assert netz.number("laenge") == pytest.approx(state.result_summary["total_network_length_m"])
    assert netz.number("laenge") > state.result_summary["total_route_length_m"]  # with the house connections
    assert netz.uom("laenge") == "m"
    assert netz.number("anzahlGebaeudeAnschluss") == state.result_summary["total_buildings"]
    assert netz.text("status") == "3000"
    [plan], [bereich] = gml["WP_Plan"], gml["WP_Bereich"]
    assert plan.text("regionalSchluessel12") == "055660084084"
    assert (plan.text("planstatus"), plan.text("beschlussDatum")) == ("5000", "2026-06-30")
    assert plan.geometry("raeumlicherGeltungsbereich").equals(AREA) and not bereich.has("geltungsbereich")
    assert bereich.href("gehoertZuPlan") == f"#{plan.id}" and plan.href("bereich") == f"#{bereich.id}"
    assert all(o.href("gehoertZuBereich") == f"#{bereich.id}"
               for name, objects in gml.items() if name not in ("WP_Plan", "WP_Bereich") for o in objects)


def test_geometry_keeps_holes_and_several_parts(state, config, tmp_path):
    ring = Polygon(AREA.exterior, [box(-40, 60, -20, 90).exterior])
    boundary = unary_union([ring, box(300, 0, 310, 10)])
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=boundary)
    assert report.ok, report.issues
    [plan] = read(report.file)["WP_Plan"]
    assert plan.geometry("raeumlicherGeltungsbereich").equals(boundary)


def test_same_geometry_twice_gets_two_ids(state, config, tmp_path):
    state.wld_gdf = pd.concat([state.wld_gdf, state.wld_gdf], ignore_index=True)
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.ok, report.issues
    assert len({o.id for o in read(report.file)["WP_Waermelinie"]}) == 2


def test_ids_are_stable_across_runs(state, config, tmp_path):
    first = export_xwaermeplan(state, config, tmp_path / "a.gml", boundary=AREA)
    second = export_xwaermeplan(state, config, tmp_path / "b.gml", boundary=AREA)
    assert ids(first.file) == ids(second.file)


def test_ids_depend_on_the_municipality(state, config, tmp_path):
    other = dataclasses.replace(config, municipality_key="05515000", municipality_name="Münster")
    a = ids(export_xwaermeplan(state, config, tmp_path / "a.gml", boundary=AREA).file)
    b = ids(export_xwaermeplan(state, other, tmp_path / "b.gml", boundary=AREA).file)
    assert not a & b


def test_schema_location_names_the_written_version(state, config, tmp_path):
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert "/-/raw/1.0/xsd/waermeplan.xsd " in report.file.read_text(encoding="utf-8")


def test_fragment_refers_to_the_municipality_plan(state, tmp_path):
    config = XWPExportConfig(mode="fragment", plan_id=PLAN_ID, municipality_key="05566084")
    report = export_xwaermeplan(state, config, tmp_path / "fragment.gml", schema_dir=XSD, boundary=AREA)
    assert report.ok, report.issues
    assert "WP_Plan" not in report.counts
    text = report.file.read_text(encoding="utf-8")
    assert f'gehoertZuPlan xlink:href="#GML_{PLAN_ID}"' in text
    assert report.notes == ["plan boundary: the boundary passed to the export", PRIVACY_NOTE,
                            "WP_Bereich.nummer 0 has to be unique within the municipality's plan"]


def test_fragment_without_plan_id_refers_to_a_derived_id(state, tmp_path):
    from fheat_core.export.xwp.builder import plan_id

    config = XWPExportConfig(mode="fragment", municipality_key="05566084")
    report = export_xwaermeplan(state, config, tmp_path / "fragment.gml", schema_dir=XSD, boundary=AREA)
    assert report.ok, report.issues
    derived = plan_id(config)
    assert derived == plan_id(XWPExportConfig(mode="fragment", regional_key="055660084084"))  # one per municipality
    assert f'gehoertZuPlan xlink:href="#GML_{derived}"' in report.file.read_text(encoding="utf-8")
    assert any(str(derived) in note and "replace it" in note for note in report.notes)


def test_fragment_area_carries_the_boundary(state, tmp_path):
    config = XWPExportConfig(mode="fragment", plan_id=PLAN_ID, municipality_key="05566084")
    report = export_xwaermeplan(state, config, tmp_path / "fragment.gml", boundary=AREA)
    [bereich] = read(report.file)["WP_Bereich"]
    assert bereich.geometry("geltungsbereich").equals(AREA)


def test_interim_year(state, config, tmp_path):
    report = export_xwaermeplan(state, dataclasses.replace(config, supply_year="2030"), tmp_path / "plan.gml",
                                boundary=AREA)
    assert report.ok, report.issues
    areas = read(report.file)["WP_WaermeversorgungsgebietStuetzjahr"]
    assert areas and all(a.text("stuetzjahr") == "1000" for a in areas)


def test_several_networks(state, config, tmp_path):
    nets = [NetworkResult(state, name="Netz A"), NetworkResult(state, name="Netz B")]
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", networks=nets, boundary=AREA)
    assert report.ok, report.issues
    gml = read(report.file)
    assert sorted((n.text("name"), n.text("status")) for n in gml["WP_Waermenetz"]) == [
        ("Netz A", "3000"), ("Netz B", "3000")]
    assert {a.text("versorgungsart") for a in gml["WP_WaermeversorgungsgebietZieljahr"]} == {"40001"}


def test_analysis_only_has_no_network(state, config, tmp_path):
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", networks=[], boundary=AREA)
    assert report.ok, report.issues
    assert "WP_Waermenetz" not in report.counts


def test_features_outside_the_boundary_are_left_out(state, config, tmp_path):
    # a plan boundary beside the analysis: the supply area and the network lie outside it
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=box(170, -50, 250, 100))
    assert report.ok, report.issues
    assert "WP_Waermenetz" not in report.counts and "WP_WaermeversorgungsgebietZieljahr" not in report.counts
    assert ("outside the plan boundary, left out: 1 WP_Waermenetz, 1 WP_WaermeversorgungsgebietZieljahr"
            in report.notes)
    assert "WP_GebaeudeBaublock" not in report.counts
    assert "heated buildings outside the plan boundary, in no building block: 3" in report.notes


def test_supply_areas_are_the_planning_areas(state, config, tmp_path):
    first, *others = state.buildings_gdf.representative_point()
    heat = state.buildings_gdf[cols.HEAT_DEMAND].tolist()
    around_first, around_all = first.buffer(1), unary_union([first, *others]).envelope.buffer(2)
    state.planning_area_gdf = planning_areas(state, around_first, around_all).to_crs(4326)  # drawn in WGS 84
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.ok, report.issues
    areas = read(report.file)["WP_WaermeversorgungsgebietZieljahr"]
    assert [a.number("waermeMenge") for a in areas] == pytest.approx([heat[0] / 1000, sum(heat) / 1000])
    assert "supply areas overlap by 0.00 ha; heated buildings counted in more than one: 1" in report.notes


def test_supply_area_is_cut_to_the_boundary_with_its_heat_demand(state, config, tmp_path):
    inside, *_ = state.buildings_gdf.representative_point()
    boundary = inside.buffer(3)
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", networks=[], boundary=boundary)
    assert report.ok, report.issues
    [area] = read(report.file)["WP_WaermeversorgungsgebietZieljahr"]
    assert area.geometry().area == pytest.approx(boundary.area, rel=1e-3)
    assert area.number("waermeMenge") == pytest.approx(state.buildings_gdf[cols.HEAT_DEMAND].iloc[0] / 1000)


@pytest.mark.parametrize("drawn", [None, []])
def test_without_a_planning_area_there_is_no_supply_area(state, config, tmp_path, drawn):
    state.planning_area_gdf = drawn if drawn is None else planning_areas(state)
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.ok, report.issues
    assert "WP_WaermeversorgungsgebietZieljahr" not in report.counts
    assert "no planning area: the file holds no supply area" in report.notes


def test_supply_area_findings_stop_the_export(state, config, tmp_path, monkeypatch):
    from fheat_core.export.xwp import export as export_module
    from fheat_core.export.xwp.mappers import map_versorgungsgebiete

    # a mapper that loses the supply areas
    monkeypatch.setattr(export_module, "map_versorgungsgebiete", lambda *args: map_versorgungsgebiete(*args)[1:])
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert [i.level for i in report.issues] == ["consistency"]
    assert report.issues[0].message.startswith("waermeMenge of the supply areas 0.000 MWh/a != heat demand of the heated")


def no_file_in(directory: Path) -> bool:
    """No export file in ``directory``, not even a partial one (the state fixture writes into ``out/``)."""
    return not any(p.suffix == ".gml" for p in directory.iterdir())


def test_invalid_codes_stop_the_export(state, config, tmp_path):
    config.procedure = "9999"  # past the config check: a code the schema does not know
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert report.issues and {i.level for i in report.issues} == {"schema"}
    assert "verfahrensart" in report.issues[0].message


def test_buildings_without_type_and_period_are_left_out_and_counted(state, config, tmp_path):
    state.buildings_gdf[cols.FLOOR_AREA] = 120.0
    state.buildings_gdf[cols.FUNCTION] = ["9998", "1010", "1010"]
    state.buildings_gdf[cols.CONSTRUCTION_YEAR] = None
    state.buildings_gdf[cols.AGE] = None
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.ok, report.issues
    assert report.counts["WP_GebaeudeBaublock"] == 2
    assert ("heated buildings without building type and construction period, in no building block: 1"
            in report.notes)


def test_buildings_with_the_same_block_id_are_one_block(state, config, tmp_path):
    state.buildings_gdf[cols.FLOOR_AREA] = 120.0
    state.buildings_gdf[cols.BLOCK_ID] = ["u1m0ww9qdgz4", "u1m0ww9qdgz4", None]
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.ok, report.issues
    block, alone = read(report.file)["WP_GebaeudeBaublock"]
    assert block.text("baublockId") == "u1m0ww9qdgz4" and block.number("nutzflaeche") == pytest.approx(0.024)
    assert block.geometry().equals(unary_union(state.buildings_gdf.geometry.iloc[:2]))
    assert alone.number("nutzflaeche") == pytest.approx(0.012)
    assert any(note.startswith("building blocks of a single building: 1;") for note in report.notes)


def test_consistency_findings_stop_the_export(state, config, tmp_path, monkeypatch):
    from fheat_core.export.xwp import export as export_module

    def wrong_heat(wld_gdf, boundary=None):  # a mapper that loses the unit conversion
        records = map_waermelinien(wld_gdf, boundary)
        for r in records:
            r["properties"]["waermeMenge"]["value"] *= 1000
        return records

    from fheat_core.export.xwp.mappers import map_waermelinien
    monkeypatch.setattr(export_module, "map_waermelinien", wrong_heat)
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert [i.level for i in report.issues] == ["consistency"] and "heat lines" in report.issues[0].message


def test_building_block_findings_stop_the_export(state, config, tmp_path, monkeypatch):
    from fheat_core.export.xwp import export as export_module
    from fheat_core.export.xwp.mappers import map_baubloecke

    # a mapper that loses the last block
    monkeypatch.setattr(export_module, "map_baubloecke", lambda *args: map_baubloecke(*args)[:-1])
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert [i.level for i in report.issues] == ["consistency"]
    assert report.issues[0].message == ("1 heated buildings inside the plan boundary do not lie in exactly one "
                                        "WP_GebaeudeBaublock")


def test_floor_area_findings_stop_the_export(state, config, tmp_path, monkeypatch):
    from fheat_core.export.xwp import export as export_module
    from fheat_core.export.xwp.mappers import map_baubloecke

    state.buildings_gdf[cols.FLOOR_AREA] = 120.0
    assert export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA).ok

    def wrong_area(*args):  # a mapper that loses the unit conversion
        records = map_baubloecke(*args)
        for r in records:
            r["properties"]["nutzflaeche"]["value"] *= 10_000
        return records

    monkeypatch.setattr(export_module, "map_baubloecke", wrong_area)
    report = export_xwaermeplan(state, config, tmp_path / "other.gml", boundary=AREA)
    assert report.file is None and not (tmp_path / "other.gml").exists()
    assert [i.level for i in report.issues] == ["consistency"]
    assert report.issues[0].message.startswith("nutzflaeche of the building blocks 360.000000 ha != floor area")


@pytest.mark.parametrize("change, missing", [
    ({"supply_type": "1000"}, "eignungDezentraleVersorgung, eignungWaermenetz, eignungWasserstoffnetz"),
    ({"supply_type": "1000", "suitability_thresholds": (415, 175, 70)}, "eignungDezentraleVersorgung"),
    ({"network_status": "1000"}, "temperatur"),
])
def test_conformity_findings_stop_the_export(state, config, tmp_path, change, missing):
    state.result_summary = {k: v for k, v in state.result_summary.items() if k != "supply_temperature_c"}
    report = export_xwaermeplan(state, dataclasses.replace(config, **change), tmp_path / "plan.gml", boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert {i.level for i in report.issues} == {"conformity"}
    assert report.issues[0].message.startswith(missing)


@pytest.mark.parametrize("procedure, legal_basis", [("2000", "1000"), ("4000", "2000")])
def test_suitability_is_optional_outside_the_regular_procedure(state, config, tmp_path, procedure, legal_basis):
    config = dataclasses.replace(config, supply_type="1000", procedure=procedure, legal_basis=legal_basis)
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA)
    assert report.ok, report.issues


def test_schema_findings_stop_the_export(state, config, tmp_path, monkeypatch):
    from fheat_core.export.xwp import writer

    monkeypatch.setattr(writer, "validate_gml", lambda path, schema_dir: ["line 1: not valid"])
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", schema_dir=XSD, boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert [i.level for i in report.issues] == ["schema"]


def test_xsd_of_another_version_stops_the_export(state, config, tmp_path):
    other = tmp_path / "xsd"
    shutil.copytree(XSD, other)
    xsd = other / "waermeplan.xsd"
    xsd.write_text(xsd.read_text(encoding="utf-8").replace(mapping.NAMESPACE, "http://www.xwaermeplan.de/0/9/6"),
                   encoding="utf-8")
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", schema_dir=other, boundary=AREA)
    assert report.file is None and no_file_in(tmp_path)
    assert {i.level for i in report.issues} == {"schema"}


def test_features_are_cut_to_the_parcels_by_default(state, config, tmp_path):
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml")
    assert report.ok, report.issues
    parcels = state.parcels_gdf.union_all().buffer(0.01)
    gml = read(report.file)
    areas = [o.geometry() for o in gml["WP_Waermenetz"] + gml["WP_WaermeversorgungsgebietZieljahr"]]
    assert areas and all(parcels.covers(a) for a in areas)
    # the stub street runs beyond the parcels: cut, its heat demand outside is named in the notes
    [line] = gml["WP_Waermelinie"]
    assert parcels.covers(line.geometry())
    assert line.number("laenge") == pytest.approx(90.0)
    assert line.number("waermeMenge") == pytest.approx(line.number("waermelinienDichte") * 90.0)
    assert report.notes[0] == "plan boundary: the union of the parcels (no boundary passed)"
    assert report.notes[1].startswith("heat lines cut at the plan boundary: 1;")


def test_schema_check_finds_invalid_gml(state, config, tmp_path):
    from fheat_core.export.xwp.writer import validate_gml

    path = export_xwaermeplan(state, config, tmp_path / "plan.gml", boundary=AREA).file
    assert validate_gml(path, XSD) == []
    path.write_text(path.read_text(encoding="utf-8").replace("<verfahrensart>1000<", "<verfahrensart>1234<"),
                    encoding="utf-8")
    findings = validate_gml(path, XSD)
    assert findings and "verfahrensart" in findings[0]


def test_schema_dir_may_be_relative(state, config, tmp_path, monkeypatch):
    monkeypatch.chdir(XSD.parent)
    report = export_xwaermeplan(state, config, tmp_path / "plan.gml", schema_dir=XSD.name, boundary=AREA)
    assert report.ok and report.schema_checked, report.issues


def test_geographic_crs_is_rejected(state, config, tmp_path):
    geographic = dataclasses.replace(state, wld_gdf=state.wld_gdf.to_crs("EPSG:4326"))
    with pytest.raises(ValueError, match="projected CRS"):
        export_xwaermeplan(geographic, config, tmp_path / "plan.gml", boundary=AREA)


@pytest.mark.parametrize("name", ["plan.json", "plan.gpkg"])
def test_only_gml_is_written(state, config, tmp_path, name):
    with pytest.raises(ValueError, match="GML only"):
        export_xwaermeplan(state, config, tmp_path / name, boundary=AREA)
