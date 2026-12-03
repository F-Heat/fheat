"""PCST backend and the start solution topotherm gets from the heuristics."""
from __future__ import annotations

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import LineString, Point, box

from fheat_core import columns as cols
from fheat_core.config import EconomicsConfig, FHeatConfig, NetworkMode
from fheat_core.network import PcstBackend, get_backend
from fheat_core.network.base import EMPTY_NETWORK, NO_PIPE_COSTS, PCST_UNAVAILABLE, NetworkBackendError
from fheat_core.config import annuity
from fheat_core.network.pcst import _pcst_tree
from fheat_core.network.start_solution import candidate_lambda
from fheat_core.schemas import NetSchema
from fheat_core.state import Phase, PipelineState
from fheat_core.steps import network as network_step
from tests.conftest import CRS, StubAdapter

pcst_fast = pytest.importorskip("pcst_fast")


def test_get_backend_pcst():
    assert isinstance(get_backend(NetworkMode.PCST.value), PcstBackend)


def test_annuity():
    assert annuity(0.0, 40) == pytest.approx(1 / 40)
    assert annuity(0.08, 40) == pytest.approx(0.0838602, rel=1e-5)


def _run(pipe_info, economics, full_load_hours=2000.0):
    # Source near (0, 0). A (high demand) sits 100 m along the street, B (tiny
    # demand) 400 m further on: B's revenue cannot pay for its 400 m of pipe.
    streets = gpd.GeoDataFrame(
        {cols.ROUTABLE: 1, "geometry": [LineString([(0, 0), (100, 0)]), LineString([(100, 0), (500, 0)])]},
        crs=CRS,
    )
    buildings = gpd.GeoDataFrame(
        {
            cols.BUILDING_ID: [0, 1],
            cols.CONNECT: 1,
            cols.HEAT_DEMAND: [400000.0, 2000.0],
            cols.THERMAL_POWER: [200.0, 1.0],
            cols.FULL_LOAD_HOURS: full_load_hours,
            cols.LOAD_PROFILE: "EFH",
            "geometry": [box(97, 5, 103, 11), box(497, 5, 503, 11)],
        },
        crs=CRS,
    )
    source = gpd.GeoDataFrame({"geometry": [Point(-5, -5)]}, crs=CRS)
    adapter = StubAdapter(buildings, streets, None, source, pipe_info=pipe_info, temperature=None, holidays={})
    state = PipelineState(phase=Phase.STATUS, buildings_gdf=buildings, streets_gdf=streets, source_gdf=source)
    return network_step.run(state, FHeatConfig(network_mode=NetworkMode.PCST.value, economics=economics), adapter)


def test_pcst_connects_only_the_buildings_worth_their_pipes(priced_pipe_info_df):
    state = _run(priced_pipe_info_df, EconomicsConfig())
    NetSchema.validate(state.net_gdf)
    assert state.buildings_gdf[cols.CONNECT].tolist() == [1, 0]
    assert (state.net_gdf[cols.TYPE] == cols.EDGE_TYPE_HOUSE_CONNECTION).sum() == 1


def test_pcst_prizes_need_no_full_load_hours(priced_pipe_info_df):
    # the prize comes from the heat demand; missing full load hours change nothing
    state = _run(priced_pipe_info_df, EconomicsConfig(), full_load_hours=float("nan"))
    assert state.buildings_gdf[cols.CONNECT].tolist() == [1, 0]


def test_economics_are_validated():
    for bad in ({"pipes_lifetime": 0}, {"source_lifetime": -1}, {"heat_price": -0.1}, {"pipes_c_irr": -0.01}):
        with pytest.raises(ValueError, match=next(iter(bad))):
            EconomicsConfig(**bad)


def test_pcst_does_not_rely_on_the_order_of_the_catalogue(priced_pipe_info_df):
    state = _run(priced_pipe_info_df.iloc[::-1].reset_index(drop=True), EconomicsConfig())
    assert state.buildings_gdf[cols.CONNECT].tolist() == [1, 0]


def test_pcst_connects_every_building_when_heat_is_dear(priced_pipe_info_df):
    state = _run(priced_pipe_info_df, EconomicsConfig(heat_price=100.0))
    assert state.buildings_gdf[cols.CONNECT].tolist() == [1, 1]


def test_pcst_without_profitable_building_reports_an_empty_network(priced_pipe_info_df):
    with pytest.raises(NetworkBackendError) as exc:
        _run(priced_pipe_info_df, EconomicsConfig(heat_price=0.0))
    assert exc.value.code == EMPTY_NETWORK


def test_pcst_needs_pipe_costs(pipe_info_df):
    with pytest.raises(NetworkBackendError) as exc:
        _run(pipe_info_df, EconomicsConfig())
    assert exc.value.code == NO_PIPE_COSTS


def test_an_edge_that_costs_almost_nothing_does_not_hang_pcst_fast(monkeypatch):
    from fheat_core.network.pcst import MIN_EDGE_COST

    seen = {}
    real = pcst_fast.pcst_fast
    monkeypatch.setattr(pcst_fast, "pcst_fast", lambda pairs, prizes, costs, *rest: seen.setdefault("costs", costs) is None or real(pairs, prizes, costs, *rest))
    _pcst_tree(pcst_fast, np.array([[0, 1], [1, 2]]), np.array([0.0, 0.0, 10.0]), np.array([3e-9, 1.0]), 0)
    assert seen["costs"].tolist() == [MIN_EDGE_COST, 1.0]


def test_an_invalid_pcst_tree_is_reported(monkeypatch):
    # the broken manylinux wheel under numpy 2: every vertex 0, one edge repeated
    monkeypatch.setattr(pcst_fast, "pcst_fast", lambda *_: (np.zeros(3, dtype=int), np.full(2, 1)))
    with pytest.raises(NetworkBackendError, match="from source") as exc:
        _pcst_tree(pcst_fast, np.array([[0, 1]]), np.zeros(2), np.ones(1), 1)
    assert exc.value.code == PCST_UNAVAILABLE


def test_pcst_stops_after_its_first_tree_when_time_is_up(priced_pipe_info_df, monkeypatch):
    from fheat_core.network import pcst

    trees = []
    real = pcst._pcst_tree
    monkeypatch.setattr(pcst, "_pcst_tree", lambda *args: trees.append(1) or real(*args))
    monkeypatch.setattr(pcst.PcstBackend, "__init__", lambda self, max_seconds=-1.0: setattr(self, "max_seconds", max_seconds))
    state = _run(priced_pipe_info_df, EconomicsConfig())
    assert len(trees) == 1 and state.buildings_gdf[cols.CONNECT].tolist() == [1, 0]


def test_candidate_lambda_directs_the_covered_edges_away_from_the_source():
    # nodes 0 (source) – 1 – 2 along x, and a spur 1 – 3 the net does not cover;
    # edge 1 is stored against the flow (2 → 1)
    gdf_edges = gpd.GeoDataFrame(
        geometry=[LineString([(0, 0), (10, 0)]), LineString([(20, 0), (10, 0)]), LineString([(10, 0), (10, 10)])],
        crs=CRS,
    )
    mat = {
        "a_i": np.array([[1, 0, 0], [-1, -1, 1], [0, 1, 0], [0, 0, -1]]),
        "a_p": np.array([[1], [0], [0], [0]]),
    }
    net = gpd.GeoDataFrame(geometry=[LineString([(0, 0.5), (20, 0.5)])], crs=CRS)
    lam_ij, lam_ji = candidate_lambda(net, gdf_edges, mat)
    assert lam_ij.tolist() == [1, 0, 0]
    assert lam_ji.tolist() == [0, 1, 0]


def test_a_short_house_connection_next_to_a_pipe_is_not_taken():
    # the pipe runs along y = 0; a 1.5 m house connection to a building the net left out starts on it
    gdf_edges = gpd.GeoDataFrame(
        geometry=[LineString([(0, 0), (10, 0)]), LineString([(5, 0), (5, 1.5)])], crs=CRS,
    )
    mat = {"a_i": np.array([[1, 0], [-1, 0], [0, 1], [0, -1]]), "a_p": np.array([[1], [0], [0], [0]])}
    net = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (10, 0)])], crs=CRS)
    lam_ij, lam_ji = candidate_lambda(net, gdf_edges, mat)
    assert (lam_ij + lam_ji).tolist() == [1, 0]


def test_candidate_lambda_without_covered_edges_is_none():
    gdf_edges = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (10, 0)])], crs=CRS)
    mat = {"a_i": np.array([[1], [-1]]), "a_p": np.array([[1], [0]])}
    net = gpd.GeoDataFrame(geometry=[LineString([(0, 50), (10, 50)])], crs=CRS)
    assert candidate_lambda(net, gdf_edges, mat) is None


def test_an_economic_net_without_profit_is_reported_as_empty():
    import pandas as pd

    from fheat_core.steps.network import _require_profit

    buildings = pd.DataFrame({cols.CONNECT: [1, 0], cols.HEAT_DEMAND: [100000.0, 50000.0]})
    net = pd.DataFrame({cols.PIPE_COST: [20000.0], cols.HEAT_LOSS: [5000.0], cols.THERMAL_POWER: [50.0]})
    # 0.04 €/kWh margin on 100 MWh minus production of the losses and the pipe annuity: positive
    _require_profit(net, buildings, EconomicsConfig())
    with pytest.raises(NetworkBackendError) as exc:
        _require_profit(net.assign(**{cols.PIPE_COST: [200000.0]}), buildings, EconomicsConfig())
    assert exc.value.code == EMPTY_NETWORK
    # without pipe costs there is no judgement
    _require_profit(net.assign(**{cols.PIPE_COST: [float("nan")]}), buildings, EconomicsConfig(heat_price=0.0))
