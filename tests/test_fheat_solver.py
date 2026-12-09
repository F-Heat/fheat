"""fheat_solver: the expert mode's mixed-integer model with GLF iteration."""
from __future__ import annotations

import geopandas as gpd
import networkx as nx
import pytest
from shapely.geometry import LineString, Point, box

from fheat_core import columns as cols
from fheat_core.algorithms.network import calculate_glf
from fheat_core.cancel import CalculationCancelled, cancellable
from fheat_core.config import FHeatConfig, NetworkMode, OptimizationConfig
from fheat_core.network import get_backend
from fheat_core.network.base import EMPTY_NETWORK, NetworkBackendError
from fheat_core.network.fheat_solver import FheatSolverBackend, _chains, _pruned, _set_bounds
from fheat_core.schemas import NetSchema
from fheat_core.state import Phase, PipelineState
from fheat_core.steps import network as network_step
from tests.conftest import CRS, StubAdapter

pytest.importorskip("pyomo")
pytest.importorskip("highspy")

STREET = cols.EDGE_TYPE_STREET
HOUSE = cols.EDGE_TYPE_HOUSE_CONNECTION


def _graph(edges):
    G = nx.Graph()
    for u, v, kind in edges:
        G.add_edge(u, v, **{cols.TYPE: kind, cols.LENGTH: float(Point(u).distance(Point(v)))})
    return G


def _ones(G):
    mult = {}
    for u, v in G.edges:
        mult[u, v] = mult[v, u] = 1.0
    return mult


def test_get_backend_expert_is_fheat_solver():
    assert isinstance(get_backend(NetworkMode.EXPERT.value), FheatSolverBackend)


def test_dead_ends_are_pruned_and_runs_become_one_chain():
    # source S - a - b - c - building B; a dead end b - d - e
    S, a, b, c, B, d, e = (0, 0), (10, 0), (20, 0), (30, 0), (30, 5), (20, 10), (20, 20)
    G = _graph([(S, a, "Quellenanschluss"), (a, b, STREET), (b, c, STREET), (c, B, HOUSE),
                (b, d, STREET), (d, e, STREET)])
    keep = {S, B}
    H = _pruned(G, keep)
    assert d not in H and e not in H
    chains = _chains(H, keep, _ones(H))
    assert sorted(ch.kind for ch in chains) == sorted(["Quellenanschluss", STREET, HOUSE])
    street = next(ch for ch in chains if ch.kind == STREET)
    assert street.length == pytest.approx(20.0) and len(street.nodes) == 3


def test_bridges_run_away_from_the_source_and_loops_both_ways():
    # S - a, then a loop a - b - c - a, building X at b (5 kW) and Y at c (7 kW)
    S, a, b, c, X, Y = (0, 0), (10, 0), (20, 10), (20, -10), (25, 10), (25, -10)
    G = _graph([(S, a, "Quellenanschluss"), (a, b, STREET), (b, c, STREET), (c, a, STREET),
                (b, X, HOUSE), (c, Y, HOUSE)])
    keep = {S, X, Y}
    chains = _chains(_pruned(G, keep), keep, _ones(G))
    _set_bounds(chains, S, {X: [5.0], Y: [7.0]})
    by_end = {frozenset((ch.nodes[0], ch.nodes[-1])): ch for ch in chains}
    assert [(t, h, up) for t, h, up, _, _ in by_end[frozenset((S, a))].arcs] == [(S, a, 12.0)]
    assert by_end[frozenset((b, X))].arcs == [(b, X, 5.0, 5.0, 1)]
    loop = by_end[frozenset((b, c))]
    assert {(t, h) for t, h, *_ in loop.arcs} == {(b, c), (c, b)}
    assert all(up == 12.0 and n == 2 for _, _, up, _, n in loop.arcs)


def _state(mode, parcels_gdf, temperature_series, heat_price=0.12, power=(12.0, 12.0, 12.0),
           network_mode=NetworkMode.EXPERT.value):
    # As the Steiner test: A at the end of the straight street, B at the end of
    # the diagonal one, a 20 m link joins both ends; C cannot be reached. A dead
    # end runs from (50, 0) to (50, -40).
    streets = gpd.GeoDataFrame(
        {
            cols.ROUTABLE: 1,
            "geometry": [
                LineString([(0, 0), (100, 0)]),
                LineString([(0, 0), (100, 20)]),
                LineString([(100, 0), (100, 20)]),
                LineString([(200, 0), (300, 0)]),
                LineString([(50, 0), (50, -40)]),
            ],
        },
        crs=CRS,
    )
    buildings = gpd.GeoDataFrame(
        {
            cols.BUILDING_ID: [0, 1, 2],
            cols.CONNECT: 1,
            cols.HEAT_DEMAND: 20000.0,
            cols.THERMAL_POWER: list(power),
            cols.FULL_LOAD_HOURS: 1600.0,
            cols.LOAD_PROFILE: "EFH",
            "geometry": [box(104, -3, 110, 3), box(104, 17, 110, 23), box(247, 5, 253, 11)],
        },
        crs=CRS,
    )
    source = gpd.GeoDataFrame({"geometry": [Point(-5, -5)]}, crs=CRS)
    adapter = StubAdapter(buildings, streets, parcels_gdf, source, temperature=temperature_series, holidays={})
    state = PipelineState(
        phase=Phase.STATUS, buildings_gdf=buildings, streets_gdf=streets,
        parcels_gdf=parcels_gdf, source_gdf=source,
    )
    config = FHeatConfig(
        network_mode=network_mode,
        optimization=OptimizationConfig(optimization_mode=mode, solver="highs", heat_price=heat_price, time_limit=60),
    )
    return network_step.run(state, config, adapter)


def test_forced_connects_every_reachable_building_on_the_cheapest_routes(parcels_gdf, temperature_series):
    state = _state("forced", parcels_gdf, temperature_series)
    net = state.net_gdf
    NetSchema.validate(net)
    assert list(state.buildings_gdf[cols.CONNECT]) == [1, 1, 0]  # C cannot be reached
    assert (net[cols.TYPE] == HOUSE).sum() == 2
    assert net.loc[net[cols.TYPE] == STREET, cols.LENGTH].sum() == pytest.approx(120.0)  # straight street + link
    assert all(y > -10 for line in net.geometry for _, y in line.coords)  # not into the dead end (to y = -40)
    assert state.network_analysis["iterations"] >= 1
    a = state.network_analysis  # the profit is the margin minus its three costs
    assert a["profit"] == pytest.approx(a["margin"] - a["loss_cost"] - a["source_annuity"] - a["pipe_annuity"])


def test_the_net_is_sized_with_the_glf_of_the_buildings_behind_each_pipe(parcels_gdf, temperature_series):
    net = _state("forced", parcels_gdf, temperature_series).net_gdf
    shared = net[(net[cols.TYPE] == STREET) & (net[cols.N_BUILDINGS] == 2)]
    assert not shared.empty
    assert shared[cols.GLF].iloc[0] == pytest.approx(calculate_glf(2))
    assert shared[cols.THERMAL_POWER_GLF].iloc[0] == pytest.approx(24.0 * calculate_glf(2))


def test_economic_without_profit_builds_no_net(parcels_gdf, temperature_series):
    with pytest.raises(NetworkBackendError) as err:
        _state("economic", parcels_gdf, temperature_series, heat_price=0.0)
    assert err.value.code == EMPTY_NETWORK


def test_economic_leaves_an_unprofitable_building_unconnected(parcels_gdf, temperature_series):
    # B needs little heat: its share of route and house connection costs more than it earns
    state = _state("economic", parcels_gdf, temperature_series, heat_price=0.25, power=(400.0, 0.5, 12.0))
    assert list(state.buildings_gdf[cols.CONNECT]) == [1, 0, 0]


def test_a_cancel_stops_the_optimisation(parcels_gdf, temperature_series):
    with cancellable(lambda: True), pytest.raises(CalculationCancelled):
        _state("forced", parcels_gdf, temperature_series)


# -- PCST (network_mode "pcst"): the same graph and evaluation, no solver


def test_pcst_connects_the_profitable_buildings(parcels_gdf, temperature_series):
    pytest.importorskip("pcst_fast")
    state = _state("economic", parcels_gdf, temperature_series, heat_price=0.25, power=(400.0, 400.0, 12.0),
                   network_mode=NetworkMode.PCST.value)
    NetSchema.validate(state.net_gdf)
    assert list(state.buildings_gdf[cols.CONNECT]) == [1, 1, 0]  # C cannot be reached
    assert "profit" in state.network_analysis


def test_pcst_leaves_an_unprofitable_building_unconnected(parcels_gdf, temperature_series):
    pytest.importorskip("pcst_fast")
    state = _state("economic", parcels_gdf, temperature_series, heat_price=0.25, power=(400.0, 0.5, 12.0),
                   network_mode=NetworkMode.PCST.value)
    assert list(state.buildings_gdf[cols.CONNECT]) == [1, 0, 0]


def test_pcst_without_profit_builds_no_net(parcels_gdf, temperature_series):
    pytest.importorskip("pcst_fast")
    with pytest.raises(NetworkBackendError) as err:
        _state("economic", parcels_gdf, temperature_series, heat_price=0.0, network_mode=NetworkMode.PCST.value)
    assert err.value.code == EMPTY_NETWORK


def test_pcst_searches_the_loss_share_and_sizes_every_tree_once(parcels_gdf, temperature_series):
    pytest.importorskip("pcst_fast")
    from fheat_core.network import fheat_solver, pcst

    shares, evaluated = [], []
    tree, evaluate = pcst._tree, fheat_solver._Problem.evaluate

    def spy_tree(problem, share, heat, per_m):
        shares.append(share)
        return tree(problem, share, heat, per_m)

    def spy_evaluate(self, G, built, terminals):
        evaluated.append(frozenset(built))
        return evaluate(self, G, built, terminals)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pcst, "_tree", spy_tree)
        mp.setattr(fheat_solver._Problem, "evaluate", spy_evaluate)
        # B is left out: the measured share relates the losses to A's heat only, not to all buildings
        state = _state("economic", parcels_gdf, temperature_series, heat_price=0.25, power=(400.0, 0.5, 12.0),
                       network_mode=NetworkMode.PCST.value)
    assert len(shares) == 3 * 14  # each of the three prices: 6 coarse, 8 fine
    for first in (0, 14, 28):
        assert shares[first:first + 6] == list(pcst.COARSE)
        best = shares[first + 6] + 0.04  # the fine steps run from best − 0.04 to best + 0.04 without best itself
        assert shares[first + 6:first + 14] == pytest.approx([round(best + k * 0.01, 2) for k in (-4, -3, -2, -1, 1, 2, 3, 4)])
    assert len(evaluated) == len(set(evaluated))  # a tree several shares or prices give is sized once
    assert state.network_analysis["iterations"] == 42
    assert state.network_analysis["price"] in (1, 2, 3)
    delivered = 400.0 * 1600.0
    assert state.network_analysis["heat_loss_share"] == pytest.approx(state.net_gdf[cols.HEAT_LOSS].sum() / delivered)


def test_pcst_tries_the_three_pipe_prices(parcels_gdf, temperature_series):
    pcst_fast = pytest.importorskip("pcst_fast")
    from fheat_core.network import fheat_solver

    calls, real = [], pcst_fast.pcst_fast
    problems, init = [], fheat_solver._Problem.__init__

    def keep(self, *args, **kwargs):
        init(self, *args, **kwargs)
        problems.append(self)

    def spy(edges, prizes, costs, *rest):
        calls.append(costs)
        return real(edges, prizes, costs, *rest)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fheat_solver._Problem, "__init__", keep)
        mp.setattr(pcst_fast, "pcst_fast", spy)
        _state("economic", parcels_gdf, temperature_series, heat_price=0.25, power=(400.0, 0.5, 12.0),
               network_mode=NetworkMode.PCST.value)
    problem = problems[0]
    smallest = problem._unit_cost(cols.EDGE_TYPE_STREET, 0.5)  # the smallest building
    b, _ = problem._cost_line(cols.EDGE_TYPE_STREET, 0.5, 400.5 * fheat_solver.calculate_glf(2))  # C is unreachable
    house = [ch.kind == cols.EDGE_TYPE_HOUSE_CONNECTION for ch in problem.chains]
    assert any(house) and not all(house) and b != smallest
    for first, per_m in ((0, [smallest] * len(house)), (14, [b] * len(house)),
                         (28, [smallest if h else b for h in house])):
        expected = [problem.ann_pipe * ch.cost_length * m for ch, m in zip(problem.chains, per_m)]
        assert list(calls[first]) == pytest.approx(expected)


def test_pcst_fails_when_the_sized_net_loses_money(parcels_gdf, temperature_series):
    pytest.importorskip("pcst_fast")
    from fheat_core.network import fheat_solver

    evaluate = fheat_solver._Problem.evaluate

    def losing(self, G, built, terminals):
        net, connected, _, parts = evaluate(self, G, built, terminals)
        return net, connected, -1.0, parts

    with pytest.MonkeyPatch.context() as mp, pytest.raises(NetworkBackendError) as err:
        mp.setattr(fheat_solver._Problem, "evaluate", losing)
        _state("economic", parcels_gdf, temperature_series, heat_price=0.25, power=(400.0, 400.0, 12.0),
               network_mode=NetworkMode.PCST.value)
    assert err.value.code == EMPTY_NETWORK
