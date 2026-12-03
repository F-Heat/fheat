"""Tests for the expert network mode (topotherm STS backend).

Almost everything here runs without topotherm installed: the
backend's mapping steps are static methods, so they are exercised against a
synthetic topotherm result. Only the tests that actually solve a MILP need the
extra, and they skip via the :func:`tt` fixture.
"""
from __future__ import annotations

import builtins
import copy
import subprocess
import sys
import time
import warnings

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import LineString, Point, box

from fheat_core import columns as cols
from fheat_core.algorithms.network import calculate_glf
from fheat_core.cancel import CalculationCancelled, cancellable
from fheat_core.config import EconomicsConfig, FHeatConfig, NetworkMode, TopothermConfig
from fheat_core.network import DijkstraBackend, get_backend
from fheat_core.network.base import (
    EMPTY_NETWORK,
    NO_ROUTABLE_STREETS,
    PCST_UNAVAILABLE,
    SOLVER_UNAVAILABLE,
    SOURCE_ON_STREET,
    TIME_LIMIT,
    TOPOTHERM_UNAVAILABLE,
    NetworkBackend,
    NetworkBackendError,
)
from fheat_core.network import topotherm_backend
from fheat_core.network.topotherm_backend import (
    TopothermBackend,
    _as_2d_float,
    _interrupt_on_cancel,
    _merge_close_nodes,
    _require_topotherm,
    _set_solver_limits,
    _set_start,
    _tighten_big_m,
)
from fheat_core.resources import load_pipe_info
from fheat_core.schemas import NetSchema
from fheat_core.state import Phase, PipelineState
from fheat_core.steps import network as network_step
from tests.conftest import CRS, StubAdapter


# ---------------------------------------------------------------------------
# Config — no topotherm needed
# ---------------------------------------------------------------------------


def test_network_mode_defaults_to_phase0():
    config = FHeatConfig()
    assert config.network_mode == NetworkMode.PHASE0.value
    assert config.topotherm is None


def test_expert_mode_creates_default_topotherm_config():
    config = FHeatConfig(network_mode=NetworkMode.EXPERT.value)
    assert isinstance(config.topotherm, TopothermConfig)
    assert config.topotherm.optimization_mode == "economic"


def test_expert_mode_keeps_explicit_topotherm_config():
    tcfg = TopothermConfig(optimization_mode="forced", solver="highs")
    config = FHeatConfig(network_mode=NetworkMode.EXPERT.value, topotherm=tcfg)
    assert config.topotherm is tcfg
    assert config.topotherm.optimization_mode == "forced"


def test_enum_member_is_accepted_as_network_mode():
    """``NetworkMode.EXPERT`` and its ``.value`` must behave identically.

    ``NetworkMode`` is a str-mixin enum, so the member hashes and compares
    equal to its value — users may pass either form.
    """
    config = FHeatConfig(network_mode=NetworkMode.EXPERT)
    assert config.network_mode == NetworkMode.EXPERT.value
    assert isinstance(config.topotherm, TopothermConfig)
    assert get_backend(config.network_mode).name == "expert"


def test_invalid_network_mode_raises():
    with pytest.raises(ValueError, match="network_mode"):
        FHeatConfig(network_mode="dijkstra")


def test_invalid_optimization_mode_raises():
    with pytest.raises(ValueError, match="optimization_mode"):
        TopothermConfig(optimization_mode="cheapest")


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"mip_gap": -1e-3}, "mip_gap"),
        ({"time_limit": 0}, "time_limit"),
        ({"threads": 0}, "threads"),
        ({"start_solution": "greedy"}, "start_solution"),
    ],
)
def test_topotherm_config_rejects_invalid_numbers(kwargs, match):
    with pytest.raises(ValueError, match=match):
        TopothermConfig(**kwargs)


def test_connection_buffer_is_deprecated_and_ignored():
    with pytest.warns(DeprecationWarning, match="connection_buffer"):
        TopothermConfig(connection_buffer=2.5)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        TopothermConfig()


# ---------------------------------------------------------------------------
# Registry — phase 0 must work without the optional dependency
# ---------------------------------------------------------------------------


def test_get_backend_phase0_without_topotherm_installed():
    backend = get_backend("phase0")
    assert isinstance(backend, DijkstraBackend)
    assert backend.name == "phase0"


def test_get_backend_unknown_mode_raises():
    with pytest.raises(ValueError, match="Unknown network_mode"):
        get_backend("nope")


# ---------------------------------------------------------------------------
# Expert mode — requires topotherm itself (not just the [topotherm] extra,
# which ships only the solver and the pandas pin; see pyproject.toml)
# ---------------------------------------------------------------------------


@pytest.fixture
def tt():
    """The topotherm module, or skip the test.

    Deliberately *not* ``pytest.importorskip``: that only catches ImportError,
    while topotherm 0.6.0 raises **SyntaxError** on Python < 3.12 (its PEP 701
    f-string). pip happily installs it there — topotherm's own metadata claims
    ``requires-python = ">=3.10"`` — so an installed-but-unimportable
    topotherm is a real state, and it must skip rather than fail.
    """
    try:
        import topotherm
    except (ImportError, SyntaxError) as exc:
        pytest.skip(f"topotherm not usable on this interpreter: {exc}")
    pytest.importorskip("pyomo")
    return topotherm


@pytest.fixture
def source_off_street():
    """Heat source clear of the street geometry (see the on-street blocker)."""
    return gpd.GeoDataFrame(
        {"geometry": [Point(-10, -15)]},
        crs=CRS,
        geometry="geometry",
    )


@pytest.fixture
def expert_state(buildings_gdf, streets_gdf, parcels_gdf, source_off_street):
    return PipelineState(
        phase=Phase.STATUS,
        buildings_gdf=buildings_gdf,
        streets_gdf=streets_gdf,
        parcels_gdf=parcels_gdf,
        source_gdf=source_off_street,
    )


@pytest.fixture
def expert_adapter(buildings_gdf, streets_gdf, parcels_gdf, source_off_street,
                   priced_pipe_info_df, temperature_series):
    # topotherm fits its pipe model to the catalogue's costs
    return StubAdapter(
        buildings_gdf, streets_gdf, parcels_gdf, source_off_street,
        pipe_info=priced_pipe_info_df, temperature=temperature_series, holidays={},
    )


def _forced_config():
    return FHeatConfig(
        supply_temperature=80.0,
        return_temperature=50.0,
        network_mode=NetworkMode.EXPERT.value,
        topotherm=TopothermConfig(optimization_mode="forced"),
    )


@pytest.fixture
def solved_expert_net(tt, expert_state, expert_adapter):
    state = network_step.run(expert_state, _forced_config(), expert_adapter)
    return state


def test_an_untouched_expert_net_recalculates_to_topotherms_powers(solved_expert_net, expert_adapter):
    from fheat_core.algorithms.network import heat_loss_line
    from fheat_core.network.recalculate import recalculate_net
    from fheat_core.resources import resolve_pipe_info
    from fheat_core.steps.results import _recalculated_net

    net = solved_expert_net.net_gdf
    config = _forced_config()
    source = solved_expert_net.source_gdf.to_crs(net.crs).geometry.iloc[0]
    losses = heat_loss_line(resolve_pipe_info(expert_adapter), config.supply_temperature, config.return_temperature)
    assert losses is not None and losses["b"] > 0
    out, report = recalculate_net(
        net, source, resolve_pipe_info(expert_adapter),
        config.supply_temperature, config.return_temperature, config.civil_cost_share,
        heat_losses=losses,
    )
    # every edge carries what flows behind it plus topotherm's heat losses, as topotherm sized it
    assert report == {"disconnected": 0, "raised_manual": 0}
    assert out[cols.N_BUILDINGS].tolist() == net[cols.N_BUILDINGS].tolist()
    assert out[cols.THERMAL_POWER].to_numpy() == pytest.approx(net[cols.THERMAL_POWER].to_numpy(float), rel=1e-4)
    assert out[cols.NOMINAL_DIAMETER].tolist() == net[cols.NOMINAL_DIAMETER].tolist()
    # without the losses an edge carries less: the plain sum
    plain, _ = recalculate_net(
        net, source, resolve_pipe_info(expert_adapter),
        config.supply_temperature, config.return_temperature, config.civil_cost_share,
    )
    street = net[cols.TYPE] != cols.EDGE_TYPE_HOUSE_CONNECTION
    assert (plain.loc[street, cols.THERMAL_POWER] < out.loc[street, cols.THERMAL_POWER]).all()
    # untouched, the results step keeps topotherm's values
    assert _recalculated_net(solved_expert_net, config, expert_adapter) is net


def test_expert_net_satisfies_net_schema(solved_expert_net):
    net = solved_expert_net.net_gdf
    NetSchema.validate(net)
    expected = {
        "geometry",
        cols.TYPE,
        cols.LENGTH,
        cols.THERMAL_POWER,
        cols.N_BUILDINGS,
        cols.GLF,
        cols.THERMAL_POWER_GLF,
        cols.VOLUME_FLOW,
        cols.NOMINAL_DIAMETER,
        cols.VELOCITY,
        cols.HEAT_LOSS,
        cols.HEAT_LOSS_EXTRA_INSULATION,
        # written by the network step for every backend
        cols.CIVIL_COST_FACTOR,
        cols.ROAD_SURFACE,
        cols.PIPE_COST,
        cols.CIVIL_COST,
        cols.LENGTH_UNDER_BUILDINGS,
    }
    assert expected == set(net.columns)
    assert not net.empty
    assert solved_expert_net.phase == Phase.NETWORK


def test_expert_net_geometry_and_types(solved_expert_net):
    net = solved_expert_net.net_gdf
    assert set(net.geometry.geom_type.unique()) == {"LineString"}
    assert set(net[cols.TYPE].unique()) <= {"Hausanschluss", "Straßenleitung"}
    assert (net[cols.LENGTH] > 0).all()
    # the lines follow the streets: drawn length = routed length
    assert net.geometry.length.to_numpy() == pytest.approx(net[cols.LENGTH].to_numpy(), rel=1e-6)
    # DN is a catalogue label, not a number ("PEX 50" in the shipped catalogue)
    assert net[cols.NOMINAL_DIAMETER].notna().all()
    assert (net[cols.VELOCITY] > 0).all()


def test_glf_is_applied_after_optimisation(solved_expert_net):
    """thermal_power stays undiversified; glf kicks in on shared edges."""
    net = solved_expert_net.net_gdf
    # calculate_glf(1) is the maximum of the curve — and marginally above 1.0
    glf_single = calculate_glf(1)
    assert (net[cols.GLF] > 0).all()
    assert (net[cols.GLF] <= glf_single).all()
    # thermal_power_glf == thermal_power * glf, elementwise
    assert (
        (net[cols.THERMAL_POWER_GLF] - net[cols.THERMAL_POWER] * net[cols.GLF])
        .abs()
        .max()
        < 1e-9
    )
    # single-building edges are exactly the undiversified case
    single = net[net[cols.N_BUILDINGS] == 1]
    if not single.empty:
        assert (single[cols.GLF] - glf_single).abs().max() < 1e-12
    # edges carrying more than one building must be diversified
    shared = net[net[cols.N_BUILDINGS] > 1]
    if not shared.empty:
        assert (shared[cols.GLF] < glf_single).all()
        assert (
            shared[cols.THERMAL_POWER_GLF] < shared[cols.THERMAL_POWER] * glf_single
        ).all()


def test_forced_mode_connects_all_buildings(solved_expert_net, buildings_gdf):
    connected = solved_expert_net.buildings_gdf[cols.CONNECT]
    assert int(connected.sum()) == len(buildings_gdf)


def test_house_connections_meet_the_street_at_right_angles(
    tt, buildings_gdf, streets_gdf, parcels_gdf, source_off_street, priced_pipe_info_df,
    temperature_series,
):
    """Every building gets its own foot point on the street, as in Phase 0.

    The buildings stand 4 m apart on both sides of the street: topotherm's
    former 2.5 m connection buffer merged all their foot points into one node
    and connected them at an angle. A switched-off street in front of the real
    one leaves a gap in the street index, which made topotherm pick the wrong
    road.
    """
    polys = [box(x, y, x + 3, y + 3) for x in (0, 4, 8, 12) for y in (1, -14)]
    switched_off = gpd.GeoDataFrame(
        {cols.ROUTABLE: [0], "geometry": [LineString([(0, 60), (30, 60)])]}, crs=CRS
    )
    streets_gdf = pd.concat([switched_off, streets_gdf], ignore_index=True)
    buildings = gpd.GeoDataFrame(
        {
            cols.BUILDING_ID: range(len(polys)),
            cols.CONNECT: 1,
            cols.HEAT_DEMAND: 20000.0,
            cols.THERMAL_POWER: 12.0,
            cols.FULL_LOAD_HOURS: 1600.0,
            cols.LOAD_PROFILE: "EFH",
            "geometry": polys,
        },
        crs=CRS,
        geometry="geometry",
    )
    adapter = StubAdapter(
        buildings, streets_gdf, parcels_gdf, source_off_street,
        pipe_info=priced_pipe_info_df, temperature=temperature_series, holidays={},
    )
    state = PipelineState(
        phase=Phase.STATUS,
        buildings_gdf=buildings,
        streets_gdf=streets_gdf,
        parcels_gdf=parcels_gdf,
        source_gdf=source_off_street,
    )
    net = network_step.run(state, _forced_config(), adapter).net_gdf

    houses = net[net[cols.TYPE] == cols.EDGE_TYPE_HOUSE_CONNECTION]
    assert len(houses) == len(buildings)
    street = streets_gdf[streets_gdf[cols.ROUTABLE] == 1].geometry.union_all()
    for line in houses.geometry:
        on_street, at_building = sorted(street.distance(Point(c)) for c in line.boundary.geoms)
        assert on_street == pytest.approx(0.0, abs=1e-6)
        # straight to the nearest street point: as long as the building's distance
        assert line.length == pytest.approx(at_building, abs=1e-6)


@pytest.mark.parametrize("mode", [NetworkMode.PHASE0, NetworkMode.EXPERT])
def test_house_connection_under_another_building_is_marked(
    request, parcels_gdf, priced_pipe_info_df, temperature_series, mode
):
    """The rear house stays connected at right angles, 10 m under the front house, and the net says so."""
    if mode == NetworkMode.EXPERT:
        request.getfixturevalue("tt")
    streets = gpd.GeoDataFrame({cols.ROUTABLE: [1], "geometry": [LineString([(-50, 0), (50, 0)])]}, crs=CRS)
    polys = [box(-5, 5, 5, 15), box(-3, 20, 3, 26)]  # front house, rear house (centroid (0, 23))
    buildings = gpd.GeoDataFrame(
        {
            cols.BUILDING_ID: [0, 1],
            cols.CONNECT: 1,
            cols.HEAT_DEMAND: 20000.0,
            cols.THERMAL_POWER: 12.0,
            cols.FULL_LOAD_HOURS: 1600.0,
            cols.LOAD_PROFILE: "EFH",
            "geometry": polys,
        },
        crs=CRS,
    )
    source = gpd.GeoDataFrame({"geometry": [Point(-60, -10)]}, crs=CRS)
    adapter = StubAdapter(
        buildings, streets, parcels_gdf, source,
        pipe_info=priced_pipe_info_df, temperature=temperature_series, holidays={},
    )
    state = PipelineState(
        phase=Phase.STATUS, buildings_gdf=buildings, streets_gdf=streets,
        parcels_gdf=parcels_gdf, source_gdf=source,
    )
    config = _forced_config()
    config.network_mode = mode.value
    net = network_step.run(state, config, adapter).net_gdf

    houses = net[net[cols.TYPE] == cols.EDGE_TYPE_HOUSE_CONNECTION]
    marked = {
        round(line.length, 6): under
        for line, under in zip(houses.geometry, houses[cols.LENGTH_UNDER_BUILDINGS])
    }
    assert marked == {10.0: 0.0, 23.0: 10.0}  # front house free, rear house 10 m under the front one
    assert (net.loc[net[cols.TYPE] != cols.EDGE_TYPE_HOUSE_CONNECTION, cols.LENGTH_UNDER_BUILDINGS] == 0).all()


def test_source_on_street_raises_actionable_error(
    tt, buildings_gdf, streets_gdf, parcels_gdf, source_gdf, priced_pipe_info_df,
    temperature_series,
):
    """The conftest source_gdf sits exactly on the street start — blocker 3."""
    adapter = StubAdapter(
        buildings_gdf, streets_gdf, parcels_gdf, source_gdf,
        pipe_info=priced_pipe_info_df, temperature=temperature_series, holidays={},
    )
    state = PipelineState(
        phase=Phase.STATUS,
        buildings_gdf=buildings_gdf,
        streets_gdf=streets_gdf,
        parcels_gdf=parcels_gdf,
        source_gdf=source_gdf,
    )
    with pytest.raises(NetworkBackendError, match="lies exactly on the street network") as excinfo:
        network_step.run(state, _forced_config(), adapter)
    assert excinfo.value.code == SOURCE_ON_STREET


def test_economic_mode_without_profitability_names_the_knobs(
    tt, expert_state, expert_adapter
):
    """Heat price far below production cost — nothing is worth building."""
    config = FHeatConfig(
        network_mode=NetworkMode.EXPERT.value,
        topotherm=TopothermConfig(optimization_mode="economic"),
        economics=EconomicsConfig(heat_price=1e-6, source_price=10.0, pipes_c_irr=0.5),
    )
    with pytest.raises(NetworkBackendError, match="empty network") as excinfo:
        network_step.run(expert_state, config, expert_adapter)
    assert excinfo.value.code == EMPTY_NETWORK


def test_economic_mode_with_profitability_connects_buildings(
    tt, expert_state, expert_adapter
):
    config = FHeatConfig(
        network_mode=NetworkMode.EXPERT.value,
        topotherm=TopothermConfig(optimization_mode="economic"),
        economics=EconomicsConfig(heat_price=10.0, source_price=1e-3, pipes_c_irr=0.01),
    )
    state = network_step.run(expert_state, config, expert_adapter)
    NetSchema.validate(state.net_gdf)
    assert int(state.buildings_gdf[cols.CONNECT].sum()) >= 1


@pytest.mark.parametrize("solver", ["highs", "scip_persistent"])
@pytest.mark.parametrize("mode", ["economic", "forced"])
def test_heuristic_start_solution_reaches_the_same_optimum(
    tt, expert_state, expert_adapter, mode, solver
):
    pytest.importorskip("pcst_fast")
    if solver == "scip_persistent":
        pytest.importorskip("pyscipopt")
    nets = []
    for start in ("none", "heuristic"):
        config = FHeatConfig(
            network_mode=NetworkMode.EXPERT.value,
            topotherm=TopothermConfig(optimization_mode=mode, start_solution=start, solver=solver),
            economics=EconomicsConfig(heat_price=10.0, source_price=1e-3, pipes_c_irr=0.01),
        )
        # run mutates the state (connect flags): each start begins from the same input
        state = network_step.run(copy.deepcopy(expert_state), config, expert_adapter)
        nets.append((int(state.buildings_gdf[cols.CONNECT].sum()), round(float(state.net_gdf[cols.LENGTH].sum()), 6)))
    assert nets[0] == nets[1]
    analysis = state.network_analysis
    # the solver accepted the start; a rejected one would leave the optimum unchanged
    assert analysis["start_ok"] is True
    # the optimum is at least as profitable as its start net
    assert analysis["profit"] >= analysis["start_profit"] - 1e-6
    assert {"seconds", "solver_seconds", "start_seconds", "start_fixed_seconds"} <= analysis.keys()


@pytest.mark.parametrize("error", [NetworkBackendError("invalid tree", code=PCST_UNAVAILABLE), KeyError("x")])
def test_a_failing_heuristic_leaves_topotherm_without_a_start(tt, expert_state, expert_adapter, monkeypatch, error):
    def broken(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(topotherm_backend, "heuristic_net", broken)
    config = FHeatConfig(
        network_mode=NetworkMode.EXPERT.value,
        topotherm=TopothermConfig(optimization_mode="economic"),
        economics=EconomicsConfig(heat_price=10.0, source_price=1e-3, pipes_c_irr=0.01),
    )
    state = network_step.run(expert_state, config, expert_adapter)
    assert int(state.buildings_gdf[cols.CONNECT].sum()) >= 1
    assert "start_ok" not in state.network_analysis


def test_house_connections_and_routes_get_their_own_cost_line():
    pyo = pytest.importorskip("pyomo.environ")
    from fheat_core.network.topotherm_backend import _weigh_pipe_capex

    m = pyo.ConcreteModel()
    m.set_n_i = pyo.Set(initialize=[0, 1])
    m.P = pyo.Var(["ij", "ji"], ["in"], [0, 1], [0], initialize=0.0)
    m.lambda_ = pyo.Var(["ij", "ji"], [0, 1], initialize=0.0)
    m.capex_pipes = pyo.Var()
    m.capex_pipe_constr = pyo.Constraint(expr=m.capex_pipes == 0)
    # nodes 0 (source) – 1 – 2 (building): edge 0 a route of 10 m, edge 1 the house connection of 2 m
    mat = {"a_i": np.array([[1, 0], [-1, 1], [0, -1]]), "a_c": np.array([[0], [0], [1]]), "l_i": np.array([10.0, 2.0])}
    lines = {"route": {"a": 1.0, "b": 100.0}, "house": {"a": 2.0, "b": 50.0}}
    _weigh_pipe_capex(m, mat, lines, EconomicsConfig(pipes_c_irr=0.0, pipes_lifetime=1.0))  # annuity 1
    for k in (0, 1):
        m.lambda_["ij", k].value, m.P["ij", "in", k, 0].value = 1.0, 3.0
    assert pyo.value(m.capex_pipe_constr.expr.args[1]) == pytest.approx((1 * 3 + 100) * 10 + (2 * 3 + 50) * 2)


def test_big_m_is_the_buildings_power_plus_losses():
    pyo = pytest.importorskip("pyomo.environ")
    m = pyo.ConcreteModel()
    m.P = pyo.Var(["ij"], ["in"], [0], [0], bounds=(0, 2e5))
    m.lambda_ = pyo.Var(["ij"], [0], domain=pyo.Binary)
    m.P_source = pyo.Var([0], [0], bounds=(0, 1e6))
    m.P_source_inst = pyo.Var([0], bounds=(0, 1e6))
    m.cons_power_bigm_P = pyo.Constraint(["ij"], [0], [0], rule=lambda m, d, k, t: m.P[d, "in", k, t] <= 2e5 * m.lambda_[d, k])
    # Q = 100 kW, L = 1000 m: M = (100 + 0.02·1000) / (1 − 1e-4·1000) = 120 / 0.9
    _tighten_big_m(m, {"q_c": np.array([[30.0], [70.0]]), "l_i": np.array([[1000.0]])}, {"a": 1e-4, "b": 0.02})
    big_m = 120 / 0.9
    m.P["ij", "in", 0, 0].value = m.lambda_["ij", 0].value = 1
    con = m.cons_power_bigm_P["ij", 0, 0]
    assert pyo.value(con.body) - pyo.value(con.upper) == pytest.approx(1 - big_m)
    assert m.P["ij", "in", 0, 0].ub == m.P_source[0, 0].ub == m.P_source_inst[0].ub == pytest.approx(big_m)


# ---------------------------------------------------------------------------
# Phase 0 must be unaffected by the dispatcher rewrite
# ---------------------------------------------------------------------------


def test_phase0_dispatch_leaves_buildings_frame_untouched(
    buildings_gdf, streets_gdf, parcels_gdf, source_gdf, stub_adapter
):
    state = PipelineState(
        phase=Phase.STATUS,
        buildings_gdf=buildings_gdf,
        streets_gdf=streets_gdf,
        parcels_gdf=parcels_gdf,
        source_gdf=source_gdf,
    )
    out = network_step.run(state, FHeatConfig(), stub_adapter)

    NetSchema.validate(out.net_gdf)
    assert out.phase == Phase.NETWORK
    # the original frame object survives: no helper columns, no dropped rows
    assert out.buildings_gdf is buildings_gdf
    assert cols.CENTROID not in out.buildings_gdf.columns
    assert cols.CONNECTION_POINT not in out.buildings_gdf.columns
    assert len(out.buildings_gdf) == 3
    # the network generation time, for comparing the methods
    assert set(out.network_analysis) == {"seconds"}


def test_phase0_never_imports_topotherm():
    """The lazy import is the reason the core runs without the extra.

    Checked in a subprocess so the result holds even in an environment where
    topotherm *is* installed and another test has already imported it.
    """
    code = (
        "import sys\n"
        "from fheat_core.network import get_backend\n"
        "assert 'topotherm' not in sys.modules, 'imported at module level'\n"
        "get_backend('phase0')\n"
        "assert 'topotherm' not in sys.modules, 'imported by the phase0 branch'\n"
        # even resolving the expert backend must not pull the package in
        "get_backend('expert')\n"
        "assert 'fheat_core.network.topotherm_backend' in sys.modules\n"
        "assert 'topotherm' not in sys.modules, 'imported by get_backend'\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert "ok" in proc.stdout


def test_expert_backend_resolves_without_topotherm_installed(monkeypatch):
    """``get_backend('expert')`` works; only ``build()`` needs the package."""
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "topotherm":
            raise ImportError("No module named 'topotherm'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    backend = get_backend("expert")
    assert backend.name == "expert"
    with pytest.raises(NetworkBackendError, match=r"git\+https://github\.com/jylambert/topotherm") as excinfo:
        _require_topotherm()
    assert excinfo.value.code == TOPOTHERM_UNAVAILABLE


def test_require_topotherm_explains_the_python_version_blocker(monkeypatch):
    """topotherm 0.6.0 uses PEP 701 f-strings — a SyntaxError below 3.12."""
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "topotherm":
            raise SyntaxError("invalid syntax")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(NetworkBackendError, match="requires Python 3.12") as excinfo:
        _require_topotherm()
    assert excinfo.value.code == TOPOTHERM_UNAVAILABLE


# ---------------------------------------------------------------------------
# _as_2d_float — the object-dtype matrices topotherm hands back
# ---------------------------------------------------------------------------


def test_merge_close_nodes_removes_short_street_edges_only():
    nodes = gpd.GeoDataFrame(
        {"Type": ["internal", "internal", "internal", "sink"], "Node_ID": ["A", "B", "C", "S"]},
        geometry=[Point(0, 0), Point(0.004, 0), Point(10, 0), Point(10, 0.5)],
        crs=CRS,
    )
    edges = gpd.GeoDataFrame(
        {"u": ["A", "B", "S"], "v": ["B", "C", "C"], "Road_ID": ["R0", "R1", "R2"]},
        geometry=[LineString([(0, 0), (0.004, 0)]), LineString([(0.004, 0), (10, 0)]), LineString([(10, 0.5), (10, 0)])],
        crs=CRS,
    )
    edges["Length"] = edges.geometry.length
    out_nodes, out_edges = _merge_close_nodes(nodes, edges)
    assert list(out_nodes["Node_ID"]) == ["A", "C", "S"]
    # the 4 mm edge is gone, the street now starts at A; the 0.5 m house connection stays
    assert list(zip(out_edges["u"], out_edges["v"])) == [("A", "C"), ("S", "C")]
    assert out_edges.geometry.iloc[0].coords[0] == (0, 0)
    assert out_edges["Length"].tolist() == pytest.approx([10.0, 0.5])


def test_as_2d_float_normalises_object_array_of_scalars():
    arr = np.empty(3, dtype=object)
    arr[:] = [10.0, 15.0, 20.0]
    out = _as_2d_float(arr)
    assert out.shape == (3, 1)
    assert out.dtype == float
    assert out.ravel().tolist() == [10.0, 15.0, 20.0]


def test_as_2d_float_normalises_object_array_of_rows():
    arr = np.empty(2, dtype=object)
    arr[:] = [np.array([1.0, 2.0]), np.array([3.0, 4.0])]
    out = _as_2d_float(arr)
    assert out.shape == (2, 2)
    assert out.tolist() == [[1.0, 2.0], [3.0, 4.0]]


@pytest.mark.parametrize(
    "value, shape",
    [
        (np.array([1.0, 2.0, 3.0]), (3, 1)),          # 1-D float
        (np.array([[1.0, 2.0], [3.0, 4.0]]), (2, 2)),  # already 2-D
    ],
)
def test_as_2d_float_passes_numeric_arrays_through(value, shape):
    out = _as_2d_float(value)
    assert out.shape == shape
    assert out.dtype == float


# ---------------------------------------------------------------------------
# _to_net_gdf — topology to NetSchema, without needing a solver
# ---------------------------------------------------------------------------
# A synthetic topotherm result, shaped exactly like postprocessing.to_dataframe:
#
#     0 ──e0──▶ 1 ──e1──▶ 2 ──e3──▶ 4 (sink)
#               │         └──e4──▶ 5 (sink)
#               └──e2──▶ 3 (sink)
#
# Downstream sink counts: e0 → 3, e1 → 2, e2/e3/e4 → 1.


_NODE_XY = {
    0: (0.0, 0.0),      # source
    1: (100.0, 0.0),    # internal
    2: (200.0, 0.0),    # internal
    3: (100.0, 50.0),   # sink
    4: (200.0, 50.0),   # sink
    5: (300.0, 0.0),    # sink
}
_EDGES = [
    # start, end, power [kW], to_consumer
    (0, 1, 45.0, False),
    (1, 2, 35.0, False),
    (1, 3, 10.0, True),
    (2, 4, 15.0, True),
    (2, 5, 20.0, True),
]
_EXPECTED_N_BUILDINGS = [3, 2, 1, 1, 1]


@pytest.fixture
def fake_nodes_df():
    types = ["source", "internal", "internal", "sink", "sink", "sink"]
    return pd.DataFrame(
        {
            "type_": types,
            "x": [_NODE_XY[i][0] for i in range(6)],
            "y": [_NODE_XY[i][1] for i in range(6)],
        },
        index=range(6),
    )


@pytest.fixture
def fake_edges_df():
    rows = []
    for start, end, power, to_consumer in _EDGES:
        (xs, ys), (xe, ye) = _NODE_XY[start], _NODE_XY[end]
        rows.append(
            {
                "start_node": start,
                "end_node": end,
                "x_start": xs,
                "y_start": ys,
                "x_end": xe,
                "y_end": ye,
                "length": float(np.hypot(xe - xs, ye - ys)),
                "power": power,
                "to_consumer": to_consumer,
            }
        )
    return pd.DataFrame(rows)


def test_to_net_gdf_works_with_the_shipped_string_dn_catalogue(
    fake_edges_df, fake_nodes_df, buildings_gdf
):
    """Regression: fheat's catalogue labels DN "PEX 50"/"KMR 100", not a number.

    Coercing that column to float crashed the real Burgsteinfurt run.
    """
    pipe_info = load_pipe_info()
    # dtype-agnostic on purpose: pandas 2 reads this as object, pandas 3 as
    # StringDtype. What matters is that DN is *not* numeric.
    assert not pd.api.types.is_numeric_dtype(pipe_info["DN"]), (
        "fixture assumes non-numeric DN labels"
    )

    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info, FHeatConfig()
    )

    NetSchema.validate(net)
    assert net[cols.NOMINAL_DIAMETER].notna().all()
    assert all(isinstance(v, str) for v in net[cols.NOMINAL_DIAMETER])
    assert set(net[cols.NOMINAL_DIAMETER]) <= set(pipe_info["DN"])


def test_to_net_gdf_counts_downstream_buildings(
    fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df
):
    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig()
    )
    assert net[cols.N_BUILDINGS].tolist() == _EXPECTED_N_BUILDINGS
    # GLF follows straight from that count
    assert net[cols.GLF].tolist() == [calculate_glf(n) for n in _EXPECTED_N_BUILDINGS]


def test_to_net_gdf_keeps_power_undiversified(
    fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df
):
    """thermal_power is topotherm's flow as-is; the GLF only feeds *_glf."""
    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig()
    )
    assert net[cols.THERMAL_POWER].tolist() == [e[2] for e in _EDGES]
    expected_glf = [p * calculate_glf(n) for (_, _, p, _), n in
                    zip(_EDGES, _EXPECTED_N_BUILDINGS)]
    assert net[cols.THERMAL_POWER_GLF].tolist() == pytest.approx(expected_glf)
    # the shared trunk really is diversified relative to the raw flow
    assert net[cols.THERMAL_POWER_GLF].iloc[0] < net[cols.THERMAL_POWER].iloc[0]


def test_to_net_gdf_maps_edge_type_and_geometry(
    fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df
):
    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig()
    )
    assert net[cols.TYPE].tolist() == [
        "Hausanschluss" if e[3] else "Straßenleitung" for e in _EDGES
    ]
    assert net.crs == buildings_gdf.crs
    first = net.geometry.iloc[0]
    assert list(first.coords) == [_NODE_XY[0], _NODE_XY[1]]
    assert net[cols.LENGTH].tolist() == pytest.approx(
        fake_edges_df["length"].tolist()
    )


def test_expert_net_exports_with_german_labels(
    fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df
):
    """The export boundary needs no special-casing for the expert mode."""
    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig()
    )
    labelled = cols.to_display(net)
    for label in ("Typ", "Laenge [m]", "GLF", "DN [mm]", "Verlust [kWh/a]",
                  "Verlust bei extra Daemmung [kWh/a]"):
        assert label in labelled.columns


def test_net_schema_still_validates_without_the_optional_glf_column(
    fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df
):
    """``glf`` is optional, so externally produced nets keep validating."""
    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig()
    )
    NetSchema.validate(net.drop(columns=[cols.GLF]))


# ---------------------------------------------------------------------------
# _to_topotherm_inputs — the FHeat → topotherm column contract
# ---------------------------------------------------------------------------


def test_to_topotherm_inputs_maps_columns_undiversified(
    buildings_gdf, streets_gdf, source_off_street
):
    sinks, roads, srcs = TopothermBackend._to_topotherm_inputs(
        buildings_gdf, streets_gdf, source_off_street
    )
    assert sinks["ts_0"].tolist() == buildings_gdf[cols.THERMAL_POWER].tolist()
    assert sinks["flh_0"].tolist() == buildings_gdf[cols.FULL_LOAD_HOURS].tolist()
    assert sinks.crs == buildings_gdf.crs
    assert list(roads.columns) == ["geometry"]
    assert list(srcs.columns) == ["geometry"]


def test_to_topotherm_inputs_filters_non_routable_streets(
    buildings_gdf, source_off_street, crs
):
    from shapely.geometry import LineString

    streets = gpd.GeoDataFrame(
        {
            cols.ROUTABLE: [1, 0],
            "geometry": [
                LineString([(-10, -5), (200, -5)]),
                LineString([(-10, -60), (200, -60)]),
            ],
        },
        crs=crs,
        geometry="geometry",
    )
    _, roads, _ = TopothermBackend._to_topotherm_inputs(
        buildings_gdf, streets, source_off_street
    )
    assert len(roads) == 1


def test_to_topotherm_inputs_rejects_an_empty_street_frame(
    buildings_gdf, source_off_street, crs
):
    from shapely.geometry import LineString

    streets = gpd.GeoDataFrame(
        {cols.ROUTABLE: [0], "geometry": [LineString([(-10, -5), (200, -5)])]},
        crs=crs,
        geometry="geometry",
    )
    with pytest.raises(NetworkBackendError, match="No routable streets") as excinfo:
        TopothermBackend._to_topotherm_inputs(buildings_gdf, streets, source_off_street)
    assert excinfo.value.code == NO_ROUTABLE_STREETS


def test_to_topotherm_inputs_rejects_a_source_on_the_street(
    buildings_gdf, streets_gdf, source_gdf
):
    """Blocker 3, at unit level — runs without the optional dependency."""
    with pytest.raises(NetworkBackendError, match="lies exactly on the street network") as excinfo:
        TopothermBackend._to_topotherm_inputs(buildings_gdf, streets_gdf, source_gdf)
    assert excinfo.value.code == SOURCE_ON_STREET


def test_to_topotherm_inputs_reprojects_the_source(
    buildings_gdf, streets_gdf, source_off_street
):
    source_wgs84 = source_off_street.to_crs("EPSG:4326")
    _, _, srcs = TopothermBackend._to_topotherm_inputs(
        buildings_gdf, streets_gdf, source_wgs84
    )
    assert srcs.crs == buildings_gdf.crs
    assert srcs.geometry.iloc[0].distance(source_off_street.geometry.iloc[0]) < 1e-6


# ---------------------------------------------------------------------------
# _writeback_connect — economic mode deselecting buildings
# ---------------------------------------------------------------------------


def _sink_nodes_at(points):
    return pd.DataFrame(
        {
            "type_": ["sink"] * len(points),
            "x": [p[0] for p in points],
            "y": [p[1] for p in points],
        }
    )


def test_writeback_connect_clears_unconnected_buildings(buildings_gdf):
    """Only the buildings whose centroid is a sink node stay connected."""
    centroids = buildings_gdf.geometry.centroid
    kept = [(centroids.iloc[0].x, centroids.iloc[0].y),
            (centroids.iloc[2].x, centroids.iloc[2].y)]

    out = TopothermBackend._writeback_connect(
        buildings_gdf, edges_df=None, nodes_df=_sink_nodes_at(kept)
    )
    assert out[cols.CONNECT].tolist() == [1, 0, 1]
    # the input frame is not mutated
    assert buildings_gdf[cols.CONNECT].tolist() == [1, 1, 1]
    assert list(out.index) == list(buildings_gdf.index)


def test_writeback_connect_keeps_all_when_every_centroid_matches(buildings_gdf):
    centroids = buildings_gdf.geometry.centroid
    allpts = list(zip(centroids.x, centroids.y))
    out = TopothermBackend._writeback_connect(
        buildings_gdf, edges_df=None, nodes_df=_sink_nodes_at(allpts)
    )
    assert out[cols.CONNECT].tolist() == [1, 1, 1]


def test_writeback_connect_matches_within_a_micrometre(buildings_gdf):
    """A sink counts for a building up to 1e-6 m from its centroid; extra sinks elsewhere do not matter."""
    c = buildings_gdf.geometry.centroid
    sinks = [(c.iloc[0].x + 5e-7, c.iloc[0].y), (c.iloc[1].x + 2e-6, c.iloc[1].y), (1e9, 1e9)]
    out = TopothermBackend._writeback_connect(buildings_gdf, edges_df=None, nodes_df=_sink_nodes_at(sinks))
    assert out[cols.CONNECT].tolist() == [1, 0, 0]


def test_writeback_connect_rejects_an_empty_sink_set(buildings_gdf):
    nodes_df = pd.DataFrame({"type_": ["source"], "x": [0.0], "y": [0.0]})
    with pytest.raises(NetworkBackendError, match="no building was connected") as excinfo:
        TopothermBackend._writeback_connect(
            buildings_gdf, edges_df=None, nodes_df=nodes_df
        )
    assert excinfo.value.code == EMPTY_NETWORK


# ---------------------------------------------------------------------------
# _merge_connect — the dispatcher writing a backend decision back
# ---------------------------------------------------------------------------


def _minimal_net(crs):
    from shapely.geometry import LineString

    return gpd.GeoDataFrame(
        {
            cols.TYPE: ["Straßenleitung"],
            cols.LENGTH: [10.0],
            cols.THERMAL_POWER: [10.0],
            cols.N_BUILDINGS: [1],
            cols.THERMAL_POWER_GLF: [10.0],
            cols.VOLUME_FLOW: [0.1],
            cols.NOMINAL_DIAMETER: ["PEX 20"],
            cols.VELOCITY: [0.5],
            cols.HEAT_LOSS: [100.0],
            cols.HEAT_LOSS_EXTRA_INSULATION: [80.0],
        },
        geometry=[LineString([(0, 0), (10, 0)])],
        crs=crs,
    )


class _DroppingBackend(NetworkBackend):
    """Stub expert-style backend: deselects the last building it is given."""

    name = "stub"

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        out = buildings.copy()
        connect = np.ones(len(out), dtype=np.int64)
        connect[-1] = 0
        out[cols.CONNECT] = connect
        return _minimal_net(buildings.crs), out


@pytest.fixture
def dropping_backend(monkeypatch):
    monkeypatch.setattr(network_step, "get_backend", lambda mode: _DroppingBackend())


def _state_with(buildings, streets, parcels, source):
    return PipelineState(
        phase=Phase.STATUS,
        buildings_gdf=buildings,
        streets_gdf=streets,
        parcels_gdf=parcels,
        source_gdf=source,
    )


def test_merge_connect_does_not_reconnect_pre_excluded_buildings(
    buildings_gdf, streets_gdf, parcels_gdf, source_gdf, stub_adapter, dropping_backend
):
    """A building excluded before the step must stay excluded afterwards."""
    buildings = buildings_gdf.copy()
    buildings.loc[1, cols.CONNECT] = 0          # excluded up front
    state = _state_with(buildings, streets_gdf, parcels_gdf, source_gdf)

    out = network_step.run(state, FHeatConfig(), stub_adapter)

    # backend saw rows 0 and 2 and dropped the last of them
    assert out.buildings_gdf[cols.CONNECT].tolist() == [1, 0, 0]
    assert len(out.buildings_gdf) == 3           # no rows lost
    assert list(out.buildings_gdf.columns) == list(buildings_gdf.columns)


def test_merge_connect_accepts_an_int32_connect_column(
    buildings_gdf, streets_gdf, parcels_gdf, source_gdf, stub_adapter, dropping_backend
):
    """Regression: the NRW adapter yields int32; int64 into it warns/raises.

    pandas reports a dtype-incompatible setitem as a FutureWarning today and
    will raise later, so the merge must replace the column, not a slice.
    """
    buildings = buildings_gdf.copy()
    buildings[cols.CONNECT] = buildings[cols.CONNECT].astype("int32")
    state = _state_with(buildings, streets_gdf, parcels_gdf, source_gdf)

    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        out = network_step.run(state, FHeatConfig(), stub_adapter)

    assert out.buildings_gdf[cols.CONNECT].tolist() == [1, 1, 0]


def test_merge_connect_tolerates_a_missing_connect_column(
    buildings_gdf, streets_gdf, parcels_gdf, source_gdf, stub_adapter, dropping_backend
):
    buildings = buildings_gdf.drop(columns=[cols.CONNECT])
    state = _state_with(buildings, streets_gdf, parcels_gdf, source_gdf)

    out = network_step.run(state, FHeatConfig(), stub_adapter)

    assert out.buildings_gdf is buildings
    assert cols.CONNECT not in out.buildings_gdf.columns


# ---------------------------------------------------------------------------
# Integration — needs topotherm and a solver
# ---------------------------------------------------------------------------


def test_settings_take_temperatures_from_fheat_config(tt):
    """FHeatConfig is the single source of truth for supply/return."""
    config = FHeatConfig(
        supply_temperature=95.0,
        return_temperature=55.0,
        network_mode=NetworkMode.EXPERT.value,
        topotherm=TopothermConfig(),
    )
    settings = TopothermBackend._build_settings(tt, config)

    assert settings.temperatures.supply == 95.0
    assert settings.temperatures.return_ == 55.0


def test_topotherm_pipe_model_is_fitted_to_the_fheat_catalogue():
    from fheat_core.algorithms.network import MAIN_PIPE_START, calculate_velocity_loss, calculate_volumeflow
    from fheat_core.network.topotherm_backend import pipe_regressions

    catalogue = load_pipe_info()  # the real one: PEX 20 … KMR 300
    power = catalogue["max_volumeFlow"].to_numpy() / calculate_volumeflow(1.0, 80.0, 50.0)
    lines = pipe_regressions(catalogue, 80.0, 50.0, route_kw=1000.0, house_kw=50.0)
    # routes: PEX 32 up to the first pipe carrying 1000 kW (PEX 100) and one more
    route = slice(MAIN_PIPE_START, int(np.flatnonzero(power >= 1000.0)[0]) + 2)
    assert lines["route"]["power_flow_max_kW"] == pytest.approx(power[route])
    # house connections: PEX 20 up to the first carrying 50 kW (PEX 25) and one more
    assert lines["house"]["r2"] > 0.98
    house_cost = lines["house"]["a"] * power[:3] + lines["house"]["b"]
    assert house_cost == pytest.approx(catalogue["cost_h-connect"].to_numpy()[:3], rel=0.05)
    # the small route pipes keep close to their prices
    route_cost = lines["route"]["a"] * power[route] + lines["route"]["b"]
    assert route_cost[0] == pytest.approx(catalogue["cost_main"].iloc[MAIN_PIPE_START], rel=0.15)
    # losses: F|Heat's per metre over every route pipe
    pipes = catalogue.iloc[MAIN_PIPE_START:]
    loss = [calculate_velocity_loss(0, 80.0, 50.0, 1.0, pipe)[2] / 8760 for _, pipe in pipes.iterrows()]
    fitted = lines["losses"]["a"] * power[MAIN_PIPE_START:] + lines["losses"]["b"]
    assert np.mean(fitted) == pytest.approx(np.mean(loss))


def test_topotherm_needs_pipe_costs(pipe_info_df):
    from fheat_core.network.base import NO_PIPE_COSTS
    from fheat_core.network.topotherm_backend import pipe_regressions

    with pytest.raises(NetworkBackendError) as exc:
        pipe_regressions(pipe_info_df, 80.0, 50.0)
    assert exc.value.code == NO_PIPE_COSTS


def test_unavailable_solver_names_the_fix(tt, expert_state, expert_adapter):
    config = FHeatConfig(
        network_mode=NetworkMode.EXPERT.value,
        topotherm=TopothermConfig(
            optimization_mode="forced", solver="no_such_solver_here"
        ),
    )
    with pytest.raises(NetworkBackendError, match="is not available") as excinfo:
        network_step.run(expert_state, config, expert_adapter)
    assert excinfo.value.code == SOLVER_UNAVAILABLE


def test_solver_limits_reach_highs_and_the_legacy_plugins():
    """HiGHS (Pyomo's newer interface) takes them from config, not from options.

    There HiGHS rejects the legacy option names without an error in Python,
    so the run would have no time limit at all.
    """
    pyo = pytest.importorskip("pyomo.environ")
    highs = pyo.SolverFactory("highs")
    _set_solver_limits(highs, 300, 0.01)
    assert (highs.config.time_limit, highs.config.rel_gap) == (300, 0.01)
    assert "timelimit" not in highs.options and "mipgap" not in highs.options

    # constructing the plugin needs no Gurobi installation
    gurobi = pyo.SolverFactory("gurobi")
    _set_solver_limits(gurobi, 300, 0.01)
    assert (gurobi.options["timelimit"], gurobi.options["mipgap"]) == (300, 0.01)
    assert "threads" not in gurobi.options


def test_solver_threads_reach_highs_and_the_legacy_plugins():
    pyo = pytest.importorskip("pyomo.environ")
    highs = pyo.SolverFactory("highs")
    _set_solver_limits(highs, 300, 0.01, threads=2)
    assert highs.config.threads == 2
    assert "threads" not in highs.options

    gurobi = pyo.SolverFactory("gurobi")
    _set_solver_limits(gurobi, 300, 0.01, threads=2)
    assert gurobi.options["threads"] == 2


def test_solver_limits_reach_scip_with_its_log_off():
    """Pyomo's newer interface like HiGHS; with SCIP's log on, solve() hangs on the captured output."""
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("pyscipopt")
    scip = pyo.SolverFactory("scip_persistent")
    _set_solver_limits(scip, 300, 0.01, threads=2)
    assert (scip.config.time_limit, scip.config.rel_gap, scip.config.threads) == (300, 0.01, 2)
    assert scip.config.solver_options["display/verblevel"] == 0


@pytest.mark.parametrize("should_stop", [None, lambda: False], ids=["without_check", "with_check"])
def test_reaching_the_time_limit_is_reported_as_such(tt, expert_state, expert_adapter, monkeypatch, should_stop):
    """The solver stops at the limit, also before any feasible solution.

    TopothermConfig takes whole seconds and the fixture solves within one, so
    the limit handed to the solver is made tiny. With a stop check the
    callbacks are set on the solver, which must keep the limit.
    """
    pytest.importorskip("highspy")
    set_limits = topotherm_backend._set_solver_limits
    monkeypatch.setattr(
        topotherm_backend, "_set_solver_limits", lambda opt, time_limit, mip_gap, threads=None: set_limits(opt, 1e-6, mip_gap, threads)
    )
    with cancellable(should_stop):
        with pytest.raises(NetworkBackendError, match="maxTimeLimit") as excinfo:
            network_step.run(expert_state, _forced_config(), expert_adapter)
    assert excinfo.value.code == TIME_LIMIT


def test_at_the_time_limit_the_best_solution_is_used(tt, expert_state, expert_adapter, monkeypatch):
    """The solver stopped at the limit with a solution: the net is that solution, marked as such.

    The fixture solves within a second, so the result is changed to what
    HiGHS reports at the limit: aborted, maxTimeLimit, with a solution.
    """
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("highspy")
    factory = pyo.SolverFactory

    def stopping_at_the_limit(name):
        opt = factory(name)
        solve = opt.solve

        def solve_until_the_limit(*args, **kwargs):
            result = solve(*args, **kwargs)
            result.solver.termination_condition = pyo.TerminationCondition.maxTimeLimit
            result.solver.status = pyo.SolverStatus.aborted
            return result

        opt.solve = solve_until_the_limit
        return opt

    monkeypatch.setattr(pyo, "SolverFactory", stopping_at_the_limit)
    state = network_step.run(expert_state, _forced_config(), expert_adapter)
    assert state.net_gdf is not None and not state.net_gdf.empty
    assert state.time_limit_solution is not None
    assert 0 <= state.time_limit_solution["gap"] <= 1e-3  # in fact optimal


def test_an_optimal_net_has_no_time_limit_mark(tt, expert_state, expert_adapter):
    state = network_step.run(expert_state, _forced_config(), expert_adapter)
    assert state.time_limit_solution is None


def _hard_milp():
    """A multi-dimensional knapsack HiGHS needs well over a second for."""
    import random

    import pyomo.environ as pyo

    rnd = random.Random(1)
    n, k = 250, 10
    weights = [[rnd.randint(20, 1000) for _ in range(n)] for _ in range(k)]
    value = [sum(w[i] for w in weights) / k + rnd.randint(0, 50) for i in range(n)]
    model = pyo.ConcreteModel()
    model.x = pyo.Var(range(n), domain=pyo.Binary)
    model.obj = pyo.Objective(expr=sum(value[i] * model.x[i] for i in range(n)), sense=pyo.maximize)
    model.cap = pyo.ConstraintList()
    for w in weights:
        model.cap.add(sum(w[i] * model.x[i] for i in range(n)) <= sum(w) // 4)
    return model


def test_a_cancel_interrupts_highs_during_the_optimisation():
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("highspy")
    model = _hard_milp()
    opt = pyo.SolverFactory("highs")
    _set_solver_limits(opt, 60, 0.0)
    stop_at = time.monotonic() + 0.5

    start = time.monotonic()
    with cancellable(lambda: time.monotonic() >= stop_at):
        stopped = _interrupt_on_cancel(opt, model)
        opt.solve(model, tee=False, load_solutions=False)

    assert stopped is not None and stopped.is_set()
    assert time.monotonic() - start < 5   # instead of the 60 s limit


def test_a_cancel_interrupts_scip_during_the_optimisation():
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("pyscipopt")
    model = _hard_milp()
    opt = pyo.SolverFactory("scip_persistent")
    _set_solver_limits(opt, 60, 0.0)
    stop_at = time.monotonic() + 0.5

    start = time.monotonic()
    with cancellable(lambda: time.monotonic() >= stop_at):
        stopped = _interrupt_on_cancel(opt, model)
        opt.solve(model, tee=False, load_solutions=False)

    assert stopped is not None and stopped.is_set()
    assert time.monotonic() - start < 5   # instead of the 60 s limit


def test_a_failing_check_does_not_stop_scip(caplog):
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("pyscipopt")
    opt = pyo.SolverFactory("scip_persistent")
    _set_solver_limits(opt, 1, 0.0)

    def should_stop():
        raise RuntimeError("database unreachable")

    with caplog.at_level("WARNING", logger=topotherm_backend.__name__):
        with cancellable(should_stop):
            stopped = _interrupt_on_cancel(opt, _hard_milp())
            result = opt.solve(opt._pyomo_model, tee=False, load_solutions=False)

    assert not stopped.is_set()
    assert result.solver.termination_condition == pyo.TerminationCondition.maxTimeLimit
    assert len([r for r in caplog.records if "should_stop failed" in r.getMessage()]) == 1


@pytest.mark.parametrize("feasible", [True, False])
def test_scip_takes_only_a_feasible_start(feasible):
    """SCIP's addSol stores infeasible solutions too, so the start is checked before."""
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("pyscipopt")
    model = pyo.ConcreteModel()
    model.x = pyo.Var(range(5), domain=pyo.Binary)
    model.cap = pyo.Constraint(expr=sum(model.x[i] for i in range(5)) <= 2)
    model.obj = pyo.Objective(expr=sum(model.x[i] for i in range(5)), sense=pyo.maximize)
    ones = 2 if feasible else 4   # four ones break the capacity of 2
    values = [(model.x[i], 1.0 if i < ones else 0.0) for i in range(5)]
    opt = pyo.SolverFactory("scip_persistent")
    _set_solver_limits(opt, 10, 0.0)

    assert _set_start(opt, model, values) is feasible
    assert opt.solve(model, tee=False, load_solutions=False).solver.termination_condition == pyo.TerminationCondition.optimal


def test_without_a_check_highs_gets_no_callback():
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("highspy")
    assert _interrupt_on_cancel(pyo.SolverFactory("highs"), _hard_milp()) is None


def test_the_callbacks_keep_the_solver_limits():
    """set_instance resets Pyomo's config; the run would have no time limit and the default gap."""
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("highspy")
    opt = pyo.SolverFactory("highs")
    _set_solver_limits(opt, 300, 0.01, threads=2)
    with cancellable(lambda: False):
        assert _interrupt_on_cancel(opt, _hard_milp()) is not None
    assert (opt.config.time_limit, opt.config.rel_gap, opt.config.threads) == (300, 0.01, 2)


def test_a_cancel_stops_the_expert_mode_before_the_optimisation(tt, expert_state, expert_adapter):
    with cancellable(lambda: True):
        with pytest.raises(CalculationCancelled):
            network_step.run(expert_state, _forced_config(), expert_adapter)
    assert expert_state.net_gdf is None


# The network step asks twice before the backend (after each civil works
# layer); the backend then after its inputs (3), between topotherm's two
# matrix steps (4) and after the matrices (5).
@pytest.mark.parametrize("stop_at_call", [3, 4, 5])
def test_a_cancel_inside_the_expert_backend_stops_before_the_optimisation(
    tt, expert_state, expert_adapter, monkeypatch, stop_at_call
):
    calls = []

    def should_stop():
        calls.append(1)
        return len(calls) >= stop_at_call

    def solve(*args, **kwargs):
        pytest.fail("the optimisation started after the cancel")

    monkeypatch.setattr(TopothermBackend, "_solve", staticmethod(solve))
    with cancellable(should_stop):
        with pytest.raises(CalculationCancelled):
            network_step.run(expert_state, _forced_config(), expert_adapter)
    assert len(calls) == stop_at_call
    assert expert_state.net_gdf is None


def test_a_failing_check_does_not_stop_the_optimisation(caplog):
    """should_stop raising inside the solver callback: HiGHS goes on, one warning."""
    pyo = pytest.importorskip("pyomo.environ")
    pytest.importorskip("highspy")
    model = _hard_milp()
    opt = pyo.SolverFactory("highs")
    _set_solver_limits(opt, 1, 0.0)

    def should_stop():
        raise RuntimeError("database unreachable")

    with caplog.at_level("WARNING", logger=topotherm_backend.__name__):
        with cancellable(should_stop):
            stopped = _interrupt_on_cancel(opt, model)
            result = opt.solve(model, tee=False, load_solutions=False)

    assert not stopped.is_set()
    assert result.solver.termination_condition == pyo.TerminationCondition.maxTimeLimit
    warnings_logged = [r for r in caplog.records if "should_stop failed" in r.getMessage()]
    assert len(warnings_logged) == 1
    assert "database unreachable" in warnings_logged[0].getMessage()


def test_an_interrupted_optimisation_is_reported_as_cancelled(tt, expert_state, expert_adapter, monkeypatch):
    """Pyomo reports HiGHS' interrupt only as "unknown": the backend must know it stopped it.

    The fixture solves too fast to interrupt it for real, so the interrupt is
    recorded as if the callback had fired.
    """
    pytest.importorskip("highspy")
    interrupt_on_cancel = topotherm_backend._interrupt_on_cancel

    def interrupted(opt, model):
        stopped = interrupt_on_cancel(opt, model)
        stopped.set()
        return stopped

    monkeypatch.setattr(topotherm_backend, "_interrupt_on_cancel", interrupted)
    with cancellable(lambda: False):
        with pytest.raises(CalculationCancelled, match="during the optimisation"):
            network_step.run(expert_state, _forced_config(), expert_adapter)


def test_expert_mode_uses_the_shipped_catalogue_when_the_adapter_has_none(
    tt, expert_state, buildings_gdf, streets_gdf, parcels_gdf, source_off_street,
    temperature_series,
):
    """End-to-end with the real string-DN catalogue, as the examples run it."""
    adapter = StubAdapter(
        buildings_gdf, streets_gdf, parcels_gdf, source_off_street,
        pipe_info=None, temperature=temperature_series, holidays={},
    )
    state = network_step.run(expert_state, _forced_config(), adapter)

    NetSchema.validate(state.net_gdf)
    catalogue = set(load_pipe_info()["DN"])
    assert set(state.net_gdf[cols.NOMINAL_DIAMETER]) <= catalogue


def test_results_phase_accepts_the_expert_net(solved_expert_net, expert_adapter):
    """The RESULTS phase must consume the topotherm net without any change."""
    from fheat_core.schemas import LOAD_PROFILE_SCHEMA, RESULT_SUMMARY_SCHEMA
    from fheat_core.steps import results as results_step

    state = results_step.run(solved_expert_net, _forced_config(), expert_adapter)

    LOAD_PROFILE_SCHEMA.validate(state.load_profile_df)
    RESULT_SUMMARY_SCHEMA.validate(state.result_summary)
    assert state.phase == Phase.RESULTS
    assert len(state.load_profile_df) == 8760
    assert state.result_summary["total_buildings"] == 3
    assert state.result_summary["total_network_length_m"] > 0
    assert state.result_summary["total_loss_mwh_a"] > 0


def test_result_tables_from_the_expert_net(solved_expert_net, expert_adapter):
    """Pipe and building summaries work on the topotherm net as well."""
    from fheat_core.schemas import BuildingSummarySchema, PipeSummarySchema
    from fheat_core.steps import results as results_step

    state = results_step.run(solved_expert_net, _forced_config(), expert_adapter)
    s = state.result_summary
    pipes = state.pipe_summary_df

    PipeSummarySchema.validate(pipes)
    BuildingSummarySchema.validate(state.building_summary_df)
    # topotherm: exactly one house connection edge per connected building
    assert pipes[cols.N_HOUSE_CONNECTIONS].sum() == s["total_buildings"]
    assert s["total_house_connection_length_m"] + s["total_route_length_m"] == pytest.approx(
        s["total_network_length_m"], abs=0.11
    )
    assert pipes[cols.HEAT_LOSS_MWH].sum() == pytest.approx(s["total_loss_mwh_a"], abs=1e-3)
    assert state.building_summary_df[cols.N_BUILDINGS].sum() == s["total_buildings"]


def test_both_modes_produce_the_same_columns(
    buildings_gdf, streets_gdf, parcels_gdf, source_off_street, expert_adapter,
    solved_expert_net,
):
    """Comparability is the whole point of doing the sizing in fheat."""
    phase0_state = _state_with(
        buildings_gdf, streets_gdf, parcels_gdf, source_off_street
    )
    phase0 = network_step.run(phase0_state, FHeatConfig(), expert_adapter)

    assert set(phase0.net_gdf.columns) == set(solved_expert_net.net_gdf.columns)
    assert (
        set(cols.to_display(phase0.net_gdf).columns)
        == set(cols.to_display(solved_expert_net.net_gdf).columns)
    )


# ---------------------------------------------------------------------------
# Civil works factors — mapping without topotherm, MILP with it
# ---------------------------------------------------------------------------


def _civil_layer(factor, geometry, civil_class=None):
    return gpd.GeoDataFrame(
        {cols.CIVIL_COST_FACTOR: [factor], "civil_class": [civil_class]},
        geometry=[geometry], crs=CRS,
    )


def test_candidate_factors_fill_the_matrices():
    from shapely.geometry import LineString, box

    edges = gpd.GeoDataFrame(
        geometry=[LineString([(0, 0), (10, 0)]), LineString([(0, 50), (10, 50)])], crs=CRS
    )
    mat = {"l_i": np.array([10.0, 10.0])}
    layers = [_civil_layer(3.0, box(-5, -5, 15, 5)), None]
    config = FHeatConfig(civil_cost_share=0.5)

    civil = TopothermBackend._candidate_civil_factors(mat, edges, layers, CRS, config)

    assert civil[cols.CIVIL_COST_FACTOR].tolist() == pytest.approx([3.0, 1.0])
    assert mat["civil_f"].tolist() == pytest.approx([3.0, 1.0])
    assert mat["civil_m"].tolist() == pytest.approx([2.0, 1.0])     # 0.5 + 0.5·f


@pytest.mark.parametrize("layers", [None, [], [None, None], [gpd.GeoDataFrame(geometry=[], crs=CRS)]])
def test_without_layers_the_matrices_stay_untouched(layers):
    from shapely.geometry import LineString

    edges = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (10, 0)])], crs=CRS)
    mat = {"l_i": np.array([10.0])}
    assert TopothermBackend._candidate_civil_factors(mat, edges, layers, CRS, FHeatConfig()) is None
    assert set(mat) == {"l_i"}


def test_candidate_factors_refuse_misaligned_edges(caplog):
    from shapely.geometry import LineString, box

    edges = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (10, 0)])], crs=CRS)
    mat = {"l_i": np.array([12.0])}                     # not the edge's length
    layers = [_civil_layer(3.0, box(-5, -5, 15, 5))]
    with caplog.at_level("WARNING"):
        assert TopothermBackend._candidate_civil_factors(mat, edges, layers, CRS, FHeatConfig()) is None
    assert "civil_m" not in mat
    assert "do not match" in caplog.text


def _candidate_civil():
    return pd.DataFrame(
        {
            cols.CIVIL_COST_FACTOR: [1.1, 3.0, 1.2, 0.9],
            cols.ROAD_SURFACE: ["asphalt", None, "sett", None],
        }
    )


def test_result_civil_keeps_the_built_candidates_in_order():
    opt_mats = {"lambda_b_orig": np.array([1.0, 0.0, 1.0, 0.0])}
    mat = {"l_i": np.array([10.0, 0.0, 20.0, 0.0])}     # postprocessing zeroes unbuilt edges
    edges_df = pd.DataFrame({"length": [10.0, 20.0]})
    out = TopothermBackend._result_civil(_candidate_civil(), opt_mats, mat, edges_df)
    assert out[cols.CIVIL_COST_FACTOR].tolist() == [1.1, 1.2]
    assert out[cols.ROAD_SURFACE].tolist() == ["asphalt", "sett"]


def test_result_civil_gives_up_when_the_mapping_does_not_add_up(caplog):
    opt_mats = {"lambda_b_orig": np.array([1.0, 0.0, 1.0, 0.0])}
    mat = {"l_i": np.array([10.0, 0.0, 20.0, 0.0])}
    with caplog.at_level("WARNING"):
        assert TopothermBackend._result_civil(
            _candidate_civil(), opt_mats, mat, pd.DataFrame({"length": [10.0, 20.0, 5.0]})
        ) is None
        assert TopothermBackend._result_civil(
            _candidate_civil(), opt_mats, mat, pd.DataFrame({"length": [10.0, 25.0]})
        ) is None
    assert TopothermBackend._result_civil(None, opt_mats, mat, pd.DataFrame()) is None


def test_to_net_gdf_carries_the_civil_factors(fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df):
    civil = pd.DataFrame(
        {
            cols.CIVIL_COST_FACTOR: [1.1, 1.2, 1.3, 1.4, 1.5],
            cols.ROAD_SURFACE: ["asphalt", "sett", None, None, "asphalt"],
        }
    )
    net = TopothermBackend._to_net_gdf(
        fake_edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig(), civil=civil
    )
    NetSchema.validate(net)
    assert net[cols.CIVIL_COST_FACTOR].tolist() == [1.1, 1.2, 1.3, 1.4, 1.5]
    surfaces = [None if pd.isna(v) else v for v in net[cols.ROAD_SURFACE]]  # pandas 3: NaN
    assert surfaces == ["asphalt", "sett", None, None, "asphalt"]


# Two equally long routes between the junctions (0, 0) and (100, 0): north via
# y = 20 and south via y = −20. Each is split in the middle so topotherm does
# not drop one of them as a duplicate edge. Source in the west, one building
# in the east.
def _two_route_inputs():
    from shapely.geometry import LineString, box

    streets = gpd.GeoDataFrame(
        {
            cols.ROUTABLE: [1] * 6,
            "geometry": [
                LineString([(-50, 0), (0, 0)]),
                LineString([(0, 0), (0, 20), (50, 20)]),
                LineString([(50, 20), (100, 20), (100, 0)]),
                LineString([(0, 0), (0, -20), (50, -20)]),
                LineString([(50, -20), (100, -20), (100, 0)]),
                LineString([(100, 0), (150, 0)]),
            ],
        },
        crs=CRS,
    )
    buildings = gpd.GeoDataFrame(
        {
            cols.BUILDING_ID: [0],
            cols.CONNECT: [1],
            cols.HEAT_DEMAND: [30000.0],
            cols.THERMAL_POWER: [20.0],
            cols.FULL_LOAD_HOURS: [1500.0],
            cols.LOAD_PROFILE: ["EFH"],
            "geometry": [box(120, 8, 130, 16)],
        },
        crs=CRS,
    )
    source = gpd.GeoDataFrame({"geometry": [Point(-25, 10)]}, crs=CRS)
    return buildings, streets, source


def _solve_two_routes(expensive_y):
    """Run the expert network step with factor 3 on the route at ``expensive_y``."""
    from shapely.geometry import box

    buildings, streets, source = _two_route_inputs()
    landuse = None
    if expensive_y is not None:
        landuse = _civil_layer(3.0, box(-5, expensive_y - 5, 105, expensive_y + 5), "Bahnverkehr")
    # the eastern stem is asphalt (factor 1.5) in the surface layer
    osm = _civil_layer(1.5, box(105, -2, 140, 2), "asphalt")
    adapter = StubAdapter(buildings, streets, buildings.iloc[0:0], source, landuse=landuse, osm_surface=osm)
    state = PipelineState(phase=Phase.STATUS, buildings_gdf=buildings, streets_gdf=streets, source_gdf=source)
    return network_step.run(state, _forced_config(), adapter).net_gdf


def _routes_built(net):
    """(north route built, south route built) — only they reach |y| = 20."""
    bounds = net.geometry.bounds
    return bool((bounds["maxy"] > 15).any()), bool((bounds["miny"] < -15).any())


def test_milp_avoids_the_expensive_route(tt):
    assert _routes_built(_solve_two_routes(expensive_y=-20)) == (True, False)
    assert _routes_built(_solve_two_routes(expensive_y=20)) == (False, True)


def test_milp_hands_its_factors_to_the_net(tt):
    net = _solve_two_routes(expensive_y=-20)
    stem = net[np.isclose(net[cols.CIVIL_COST_FACTOR], 1.5)]
    assert not stem.empty
    assert set(stem[cols.ROAD_SURFACE]) == {"asphalt"}
    assert net[cols.PIPE_COST].notna().all()
    # nothing on the expensive route was built
    assert not np.isclose(net[cols.CIVIL_COST_FACTOR], 3.0).any()


@pytest.mark.parametrize("layers", [[None, None], [gpd.GeoDataFrame(geometry=[], crs=CRS), None]])
def test_milp_without_layers_builds_the_same_net(tt, expert_state, expert_adapter, layers):
    backend = TopothermBackend()
    args = (
        expert_state.buildings_gdf, expert_state.streets_gdf, expert_state.source_gdf,
        _forced_config(), expert_adapter,
    )
    reference, _ = backend.build(*args)
    without, _ = backend.build(*args, civil_layers=layers)
    assert cols.CIVIL_COST_FACTOR not in without.columns
    pd.testing.assert_frame_equal(pd.DataFrame(without), pd.DataFrame(reference))


# --- route geometry: the built edges follow the street, not a straight line ---

def _bent_candidates():
    from shapely.geometry import LineString

    return gpd.GeoDataFrame(
        geometry=[
            LineString([(0, 0), (50, 20), (100, 0)]),     # drawn start → end
            LineString([(0, 0), (5, 5)]),                 # not built
            LineString([(200, 0), (150, -10), (100, 0)]),  # drawn end → start
        ],
        crs=CRS,
    )


def _built_edges(lengths):
    return pd.DataFrame(
        {
            "x_start": [0.0, 100.0], "y_start": [0.0, 0.0],
            "x_end": [100.0, 200.0], "y_end": [0.0, 0.0],
            "length": lengths,
        }
    )


def _bent_result():
    candidates = _bent_candidates()
    l_i = candidates.length.to_numpy()
    opt_mats = {"lambda_b_orig": np.array([1.0, 0.0, 1.0])}
    edges_df = _built_edges([l_i[0], l_i[2]])
    return candidates, opt_mats, {"l_i": l_i}, edges_df


def test_result_lines_follow_the_street_from_start_to_end_node():
    candidates, opt_mats, mat, edges_df = _bent_result()
    lines = TopothermBackend._result_lines(candidates, opt_mats, mat, edges_df)
    assert list(lines[0].coords) == [(0, 0), (50, 20), (100, 0)]
    # drawn the other way round in the street data: reversed to run start → end
    assert list(lines[1].coords) == [(100, 0), (150, -10), (200, 0)]


def test_net_uses_the_street_geometry(fake_nodes_df, buildings_gdf, pipe_info_df):
    candidates, opt_mats, mat, edges_df = _bent_result()
    edges_df = edges_df.assign(
        start_node=[0, 1], end_node=[1, 3], power=[20.0, 10.0], to_consumer=[False, True]
    )
    lines = TopothermBackend._result_lines(candidates, opt_mats, mat, edges_df)
    net = TopothermBackend._to_net_gdf(
        edges_df, fake_nodes_df, buildings_gdf, pipe_info_df, FHeatConfig(), lines=lines
    )
    assert list(net.geometry.iloc[0].coords) == [(0, 0), (50, 20), (100, 0)]
    assert net.geometry.length.to_numpy() == pytest.approx(net[cols.LENGTH].to_numpy())


def test_result_lines_fall_back_to_straight_lines(caplog):
    candidates, opt_mats, mat, edges_df = _bent_result()
    with caplog.at_level("WARNING"):
        # mapping does not add up: no street geometry at all
        assert TopothermBackend._result_lines(
            candidates, opt_mats, mat, edges_df.assign(length=[1.0, 2.0])
        ) is None
        # a line that does not end at its nodes: only that edge falls back
        moved = edges_df.copy()
        moved.loc[1, "x_end"] = 210.0
        lines = TopothermBackend._result_lines(candidates, opt_mats, mat, moved)
    assert lines[0] is not None and lines[1] is None
    assert "straight lines" in caplog.text
