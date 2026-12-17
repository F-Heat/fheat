"""Multi backend: several heat sources feed one common net."""
from __future__ import annotations

import geopandas as gpd
import networkx as nx
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import LineString, Point, box

from fheat_core import columns as cols
from fheat_core.algorithms.dispatch import Dispatch, fill_rest, glf, split_load, validate_sources
from fheat_core.cancel import CalculationCancelled, cancellable
from fheat_core.config import FHeatConfig, OptimizationConfig
from fheat_core.export.plots import CHARTS, source_series
from fheat_core.export.tables import collect_tables
from fheat_core.network import get_backend
from fheat_core.network.base import EMPTY_NETWORK, SOURCE_POWER_TOO_LOW, SOURCES_NOT_CONNECTED, NetworkBackendError
from fheat_core.network.recalculate import recalculate_net
from fheat_core.resources import load_pipe_info
from fheat_core.schemas import NetSchema
from fheat_core.state import Phase, PipelineState
from fheat_core.steps import network as network_step
from fheat_core.steps import results as results_step
from tests.conftest import CRS, StubAdapter

pytest.importorskip("pcst_fast")

PIPES = load_pipe_info()
WEST, EAST = (-20, -10), (420, 310)


def _sources(*rows):
    """Frame of ``((x, y), kW, €/kWh, €/kW)`` rows."""
    places, power, price, investment = zip(*rows)
    return gpd.GeoDataFrame(
        {cols.SOURCE_POWER: power, cols.SOURCE_PRICE: price, cols.SOURCE_INVESTMENT: investment},
        geometry=[Point(p) for p in places], crs=CRS,
    )


def _grid():
    """Streets every 100 m on 400 m x 300 m and three houses on every street of a row."""
    lines = [LineString([(x, y), (x + 100, y)]) for x in range(0, 400, 100) for y in range(0, 400, 100)]
    lines += [LineString([(x, y), (x, y + 100)]) for x in range(0, 500, 100) for y in range(0, 300, 100)]
    streets = gpd.GeoDataFrame({cols.ROUTABLE: 1}, index=range(len(lines)), geometry=lines, crs=CRS)
    places = [(x + dx, y + 12) for x in range(0, 400, 100) for y in range(0, 400, 100) for dx in (23, 51, 78)]
    power = [8.0 + 7 * (i % 5) for i in range(len(places))]
    buildings = gpd.GeoDataFrame(
        {
            cols.BUILDING_ID: range(len(places)), cols.CONNECT: 1, cols.THERMAL_POWER: power,
            cols.FULL_LOAD_HOURS: 1800.0, cols.HEAT_DEMAND: [p * 1800 for p in power], cols.LOAD_PROFILE: "EFH",
        },
        geometry=[box(x - 5, y - 5, x + 5, y + 5) for x, y in places], crs=CRS,
    )
    return buildings, streets


def _config(mode="forced", heat_price=0.2, **kwargs):
    return FHeatConfig(
        network_mode="multi", optimization=OptimizationConfig(optimization_mode=mode, heat_price=heat_price), **kwargs
    )


def _run(source, config, parcels_gdf, temperature_series, grid=None):
    buildings, streets = grid or _grid()
    adapter = StubAdapter(buildings, streets, parcels_gdf, source, pipe_info=PIPES, temperature=temperature_series, holidays={})
    state = PipelineState(phase=Phase.STATUS, buildings_gdf=buildings, streets_gdf=streets, parcels_gdf=parcels_gdf, source_gdf=source)
    state = network_step.run(state, config, adapter)
    NetSchema.validate(state.net_gdf)
    return state, adapter


def _graph(net):
    return nx.Graph([(line.coords[0], line.coords[-1], {"row": i, "length": line.length}) for i, line in net.geometry.items()])


TWO = _sources((WEST, 600.0, 0.05, 0.0), (EAST, 1500.0, 0.10, 0.0))


def test_one_source_is_sized_as_every_net(parcels_gdf, temperature_series):
    net = _run(_sources((WEST, 1e5, 0.08, 0.0)), _config(), parcels_gdf, temperature_series)[0].net_gdf
    again, report = recalculate_net(net, Point(WEST), PIPES, 80, 50, 0.6)
    assert report == {"disconnected": 0, "raised_manual": 0}
    assert (again[cols.NOMINAL_DIAMETER] == net[cols.NOMINAL_DIAMETER]).all()
    assert again[cols.THERMAL_POWER_GLF].to_numpy() == pytest.approx(net[cols.THERMAL_POWER_GLF].to_numpy())


def test_all_sources_feed_one_tree(parcels_gdf, temperature_series):
    state, _ = _run(TWO, _config(), parcels_gdf, temperature_series)
    graph = _graph(state.net_gdf)
    assert nx.is_tree(graph) and WEST in graph and EAST in graph
    assert (state.net_gdf[cols.TYPE] == cols.EDGE_TYPE_HOUSE_CONNECTION).sum() == len(state.buildings_gdf)
    analysis = state.network_analysis
    way = nx.multi_source_dijkstra_path_length(graph, {WEST, EAST}, weight="length")
    houses = {(c.x, c.y) for c in state.buildings_gdf.centroid}
    assert max(way[h] for h in houses) == pytest.approx(analysis["longest_way"])
    assert analysis["longest_way"] <= analysis["way_limit"] + 1e-6
    heat = state.buildings_gdf[cols.HEAT_DEMAND].sum() / 1000 + state.net_gdf[cols.HEAT_LOSS].sum() / 1000
    assert sum(analysis["source_heat_mwh"]) == pytest.approx(heat, rel=1e-3)
    parts = analysis["margin"] - analysis["loss_cost"] - analysis["source_annuity"] - analysis["pipe_annuity"]
    assert analysis["profit"] == pytest.approx(parts)


def test_the_way_limit_one_gives_every_building_its_shortest_way(parcels_gdf, temperature_series):
    analysis = _run(TWO, _config(multi_route_factor=1.0), parcels_gdf, temperature_series)[0].network_analysis
    assert analysis["longest_way"] == pytest.approx(analysis["way_limit"])


def test_recalculating_a_fresh_net_changes_nothing(parcels_gdf, temperature_series):
    # the dearer source first: the order of the frame must not matter
    source = TWO.iloc[::-1].reset_index(drop=True)
    state, adapter = _run(source, _config(), parcels_gdf, temperature_series)
    net = state.net_gdf
    dear, cheap = state.network_analysis["source_heat_mwh"]  # in the order of the frame
    assert cheap > dear
    again, report = recalculate_net(net, source, PIPES, 80, 50, 0.6)
    assert report == {"disconnected": 0, "raised_manual": 0}
    for column in (cols.THERMAL_POWER, cols.THERMAL_POWER_GLF, cols.HEAT_LOSS, cols.VELOCITY):
        assert again[column].to_numpy() == pytest.approx(net[column].to_numpy()), column
    assert (again[cols.NOMINAL_DIAMETER] == net[cols.NOMINAL_DIAMETER]).all()

    summary = results_step.run(state, _config(), adapter).result_summary
    power = state.buildings_gdf[cols.THERMAL_POWER].sum()
    assert summary[cols.TOTAL_POWER_GLF] == pytest.approx(power * glf(len(state.buildings_gdf)), abs=0.1)


def test_a_source_cut_off_by_an_edit_no_longer_counts(parcels_gdf, temperature_series):
    net = _run(TWO, _config(), parcels_gdf, temperature_series)[0].net_gdf
    last = net.index[[EAST in (line.coords[0], line.coords[-1]) for line in net.geometry]]
    again, report = recalculate_net(net.drop(last), TWO, PIPES, 80, 50, 0.6)
    alone, _ = recalculate_net(net.drop(last), Point(WEST), PIPES, 80, 50, 0.6)
    assert report["disconnected"] == 0
    assert again[cols.THERMAL_POWER_GLF].to_numpy() == pytest.approx(alone[cols.THERMAL_POWER_GLF].to_numpy())


def test_too_little_power(parcels_gdf, temperature_series):
    short = _sources((WEST, 150.0, 0.05, 0.0), (EAST, 150.0, 0.10, 0.0))
    with pytest.raises(NetworkBackendError) as error:
        _run(short, _config(), parcels_gdf, temperature_series)
    assert error.value.code == SOURCE_POWER_TOO_LOW
    # economic connects what the power is enough for
    state, _ = _run(short, _config("economic", 0.3), parcels_gdf, temperature_series)
    connected = state.buildings_gdf[state.buildings_gdf[cols.CONNECT] == 1]
    assert 0 < len(connected) < len(state.buildings_gdf)
    assert connected[cols.THERMAL_POWER].sum() * glf(len(connected)) + state.net_gdf[cols.HEAT_LOSS].sum() / 8760 <= 300


def test_economic_is_never_less_profitable_than_forced(parcels_gdf, temperature_series):
    forced = _run(TWO, _config("forced", 0.13), parcels_gdf, temperature_series)[0].network_analysis
    economic = _run(TWO, _config("economic", 0.13), parcels_gdf, temperature_series)[0].network_analysis
    assert economic["profit"] >= forced["profit"] - 1
    with pytest.raises(NetworkBackendError) as error:
        _run(TWO, _config("economic", 0.06), parcels_gdf, temperature_series)
    assert error.value.code == EMPTY_NETWORK


def test_sources_no_street_connects(parcels_gdf, temperature_series):
    buildings, streets = _grid()
    far = gpd.GeoDataFrame({cols.ROUTABLE: [1]}, geometry=[LineString([(900, 0), (1000, 0)])], crs=CRS)
    grid = buildings, pd.concat([streets, far], ignore_index=True)
    with pytest.raises(NetworkBackendError) as error:
        _run(_sources((WEST, 900.0, 0.05, 0.0), ((950, 5), 900.0, 0.1, 0.0)), _config(), parcels_gdf, temperature_series, grid)
    assert error.value.code == SOURCES_NOT_CONNECTED


def test_cancel(parcels_gdf, temperature_series):
    with cancellable(lambda: True), pytest.raises(CalculationCancelled):
        _run(TWO, _config(), parcels_gdf, temperature_series)


def test_pipe_power_follows_the_order_of_the_sources():
    dispatch = Dispatch([100.0, 400.0], 10, 300.0)
    # the whole demand lies beyond the pipe, seen from the second source: the cheap first 100 kW have to get through
    assert dispatch.pipe_power(0, 0.0, 0b10) == pytest.approx(300 * glf(10) - 100)
    assert dispatch.pipe_power(10, 300.0, 0b10) == pytest.approx(100)
    assert dispatch.pipe_power(4, 80.0, 0) == pytest.approx(80 * glf(4))


def test_source_heat_fills_the_cheapest_first():
    loads = split_load(np.array([50.0, 150.0, 400.0]), [100.0, 200.0])
    assert [load.tolist() for load in loads] == [[50.0, 100.0, 100.0], [0.0, 50.0, 300.0]]


REST = _sources((WEST, float("nan"), 0.04, 100.0), (EAST, 150.0, 0.10, 50.0))  # cheaper, but runs last


def test_the_rest_source_gets_the_power_the_others_lack(parcels_gdf, temperature_series):
    state, adapter = _run(REST, _config(), parcels_gdf, temperature_series)
    net, power = state.net_gdf, state.buildings_gdf[cols.THERMAL_POWER].sum()
    peak = power * glf(len(state.buildings_gdf)) + net[cols.HEAT_LOSS].sum() / 8760
    rest, given = state.network_analysis["source_power_kw"]
    assert (given, rest) == (150.0, pytest.approx(peak - 150, rel=1e-3))
    # the same net as with that power entered (and the same order)
    entered = _run(_sources((WEST, rest, 0.11, 100.0), (EAST, 150.0, 0.10, 50.0)), _config(), parcels_gdf, temperature_series)[0]
    assert entered.net_gdf[cols.LENGTH].sum() == pytest.approx(net[cols.LENGTH].sum(), rel=0.05)
    again, _ = recalculate_net(net, REST, PIPES, 80, 50, 0.6)
    assert again[cols.THERMAL_POWER_GLF].to_numpy() == pytest.approx(net[cols.THERMAL_POWER_GLF].to_numpy())

    state.source_gdf = REST.assign(**{cols.SOURCE_NAME: ["Kessel", "Kessel"]})
    state = results_step.run(state, _config(), adapter)
    table, profile = state.source_summary_df, state.load_profile_df
    assert list(table[cols.HEAT_SOURCE]) == ["Kessel", "Kessel (2)"]
    assert table[cols.SOURCE_POWER].tolist() == [150.0, pytest.approx(rest, rel=1e-3)]
    assert table[cols.SOURCE_SHARE].sum() == pytest.approx(100)
    for prefix, total in ((cols.SOURCE_LOAD, cols.TOTAL), (cols.SOURCE_LOAD_EXTRA_INSULATION, cols.TOTAL_EXTRA_INSULATION)):
        loads = profile[[prefix + "Kessel", prefix + "Kessel (2)"]]
        assert loads.sum(axis=1).to_numpy() == pytest.approx(profile[total].to_numpy(), abs=0.002)
        assert loads.iloc[:, 0].max() <= 0.15
    labels = collect_tables(state, translate=True)
    assert "Quelle: Kessel (2) (extra Dämmung)" in labels["lastprofil"] and "Deckungsanteil [%]" in labels["waermequellen"]
    ordered = source_series(profile, CHARTS[1])
    assert sum(ordered.values()) == pytest.approx(np.sort(profile[cols.TOTAL])[::-1], abs=0.002)


def test_economic_with_a_rest_source_pays_for_its_power(parcels_gdf, temperature_series):
    def connected(investment):
        source = _sources((WEST, 100.0, 0.05, 0.0), (EAST, float("nan"), 0.08, investment))
        return _run(source, _config("economic", 0.16), parcels_gdf, temperature_series)[0].buildings_gdf[cols.CONNECT].sum()
    assert connected(0.0) > connected(300.0) > 0


def test_a_single_source_may_cover_everything(parcels_gdf, temperature_series):
    net = _run(_sources((WEST, float("nan"), 0.08, 0.0)), _config(), parcels_gdf, temperature_series)[0].net_gdf
    same = _run(_sources((WEST, 1e5, 0.08, 0.0)), _config(), parcels_gdf, temperature_series)[0].net_gdf
    assert net[cols.THERMAL_POWER_GLF].to_numpy() == pytest.approx(same[cols.THERMAL_POWER_GLF].to_numpy())


def test_only_one_source_covers_the_rest():
    assert fill_rest([100.0, float("inf")], 80.0) == [100.0, 0.0]
    with pytest.raises(ValueError):
        validate_sources(TWO.assign(**{cols.SOURCE_POWER: float("nan")}))


@pytest.mark.parametrize("change", [
    {cols.SOURCE_POWER: 0.0}, {cols.SOURCE_PRICE: -0.1}, {cols.SOURCE_INVESTMENT: float("nan")},
])
def test_invalid_sources(change):
    with pytest.raises(ValueError):
        validate_sources(TWO.assign(**change))
    with pytest.raises(ValueError):
        validate_sources(TWO.drop(columns=list(change)))


def test_two_sources_at_one_place():
    with pytest.raises(ValueError):
        validate_sources(_sources((WEST, 1.0, 0.1, 0.0), (WEST, 2.0, 0.1, 0.0)))


def test_config():
    assert FHeatConfig(network_mode="multi").optimization is not None
    assert get_backend("multi").name == "multi"
    with pytest.raises(ValueError):
        FHeatConfig(network_mode="multi", multi_route_factor=0.9)
