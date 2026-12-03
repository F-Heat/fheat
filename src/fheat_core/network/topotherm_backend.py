"""Expert backend: network topology from topotherm's single-time-step (STS) MILP.

Division of labour
------------------
topotherm decides **topology only**: which street segments are built and which
buildings are connected. Everything downstream — simultaneity factor (GLF),
volume flow, DN, velocity and heat losses — is computed by fheat_core with the
*same* functions the Phase-0 backend uses, so the two modes stay comparable and
the German export labels keep their meaning.

Civil works
-----------
With civil works layers, every candidate edge k gets its civil works factor
f_k and the multiplier m_k = (1 − s) + s·f_k (s = ``civil_cost_share``). m_k
scales topotherm's pipe cost term of that edge, so the MILP avoids expensive
routes. The factors of the built edges are handed on to the net; without
layers the model is topotherm's own, unchanged.
"""
from __future__ import annotations

import logging
import threading
import time

import geopandas as gpd
import networkx as nx
import numpy as np
import pandas as pd
import shapely
from shapely.geometry import LineString

from fheat_core import columns as cols
from fheat_core.algorithms.civil_cost import civil_factors_for_lines, cost_multiplier, usable_layers
from fheat_core.cancel import CalculationCancelled, current_check, raise_if_cancelled
from fheat_core.algorithms.network import (
    MAIN_PIPE_START,
    calculate_diameter_velocity_loss,
    calculate_glf,
    calculate_volumeflow,
    heat_loss_line,
)
from fheat_core.network.base import (
    EMPTY_NETWORK,
    NO_OPTIMAL_SOLUTION,
    NO_PIPE_COSTS,
    NO_ROUTABLE_STREETS,
    SOLVER_UNAVAILABLE,
    SOURCE_ON_STREET,
    TIME_LIMIT,
    TOPOTHERM_UNAVAILABLE,
    UNMATCHED_NODES,
    NetworkBackend,
    NetworkBackendError,
)
from fheat_core.config import annuity
from fheat_core.network.costs import COST_HOUSE_CONNECTION, COST_MAIN
from fheat_core.network.start_solution import candidate_lambda, heuristic_net
from fheat_core.resources import resolve_pipe_info

logger = logging.getLogger(__name__)

_MIN_SOURCE_OFFSET = 1e-3  # m — below this a source is treated as "on the road"
_NODE_TOLERANCE = 1e-3     # m — a candidate line ends at a node closer than this
# m — topotherm merges connection points closer than twice this buffer and
# links each building to the nearest remaining node. A larger buffer pulls the
# house connections to a shared node at an angle; this one keeps every
# building's own foot point, so it is connected at right angles to the street
# like in the Phase-0 backend.
_CONNECTION_BUFFER = 1e-3
# street nodes closer than this become one node (see _merge_close_nodes)
_MIN_EDGE_LENGTH = 1.0  # m
_STOP_CHECK_INTERVAL = 0.5  # s — the optimisation asks should_stop at most this often
# HiGHS callbacks that can interrupt: the LP relaxation (simplex, interior
# point) and the MIP search
_HIGHS_INTERRUPTS = ("cbSimplexInterrupt", "cbIpmInterrupt", "cbMipInterrupt")


# topotherm is not on PyPI, so the [topotherm] extra deliberately does not name
# it (see pyproject.toml) — it ships only the solver and the pandas pin. The
# install must be EDITABLE: topotherm 0.6.0 declares packages = ["topotherm"],
# omitting topotherm.models, so a regular install is importable-but-broken.
_INSTALL_HINT = (
    "Install it with: pip install --editable "
    '"git+https://github.com/jylambert/topotherm@v0.6.0#egg=topotherm" '
    "--src <dir outside this repo>, on a Python 3.12 interpreter. The "
    "--editable is required: a regular install omits topotherm.models."
)


def _require_topotherm():
    """Import topotherm with an actionable error message."""
    try:
        import topotherm as tt  # noqa: F401
    except SyntaxError as exc:  # PEP 701 f-string in topotherm 0.6.0
        raise NetworkBackendError(
            "topotherm 0.6.0 cannot be imported on this Python version "
            f"({exc}). The expert mode requires Python 3.12 — 3.10/3.11 hit "
            "this SyntaxError, and topotherm's own requires-python bound "
            '("<=3.13") excludes 3.13.1 and newer. ' + _INSTALL_HINT,
            code=TOPOTHERM_UNAVAILABLE,
        ) from exc
    except ImportError as exc:
        raise NetworkBackendError(
            "The expert mode requires topotherm. " + _INSTALL_HINT,
            code=TOPOTHERM_UNAVAILABLE,
        ) from exc
    import topotherm as tt

    return tt


def _relative_gap(result) -> float | None:
    """Relative gap between the best solution and the best bound (as the MIP-Gap option), None when unknown."""
    lower, upper = result.problem.lower_bound, result.problem.upper_bound
    if lower is None or upper is None or not np.isfinite([lower, upper]).all():
        return None
    return float(abs(upper - lower) / max(abs(upper), abs(lower), 1e-10))


def _is_scip(opt) -> bool:
    """True for Pyomo's SCIP interfaces (``scip_persistent``, ``scip_direct``)."""
    return getattr(opt, "name", "").startswith("scip")


def _set_solver_limits(opt, time_limit: float, mip_gap: float, threads: int | None = None) -> None:
    """Hand the time limit, the relative MIP gap and the threads to a Pyomo solver.

    ``threads`` None keeps the solver's default.

    Pyomo's newer interface (``pyomo.contrib.solver``; ``SolverFactory("highs")``
    since Pyomo 6.9) passes ``options`` to the solver unchanged, and HiGHS
    rejects the legacy names "timelimit" and "mipgap" without an error in
    Python: the solver would run without either. That interface has
    solver-independent settings on ``config`` instead. The legacy plugins
    (Gurobi, CPLEX) have no ``config`` and translate the legacy names
    themselves. SCIP (also the newer interface) runs with its log switched off.
    """
    config = getattr(opt, "config", None)
    if config is not None and "time_limit" in config and "rel_gap" in config:
        config.time_limit = time_limit
        config.rel_gap = mip_gap
        if threads is not None:
            config.threads = threads
        if _is_scip(opt):
            # Pyomo captures the log through a pipe; SCIP blocks writing to it (seen from ~20 binaries)
            config.solver_options["display/verblevel"] = 0
    else:
        opt.options["timelimit"] = time_limit
        opt.options["mipgap"] = mip_gap
        if threads is not None:
            opt.options["threads"] = threads


def _interrupt_on_cancel(opt, model):
    """Let HiGHS or SCIP stop once the caller's ``should_stop`` is true (:mod:`fheat_core.cancel`).

    Pyomo's interfaces for HiGHS and SCIP (``pyomo.contrib.solver``) keep the
    solver's model (``highspy.Highs``, ``pyscipopt.Model``) in the private
    ``_solver_model``; ``set_instance`` builds it now, so the callbacks sit on
    the instance ``solve()`` then uses. ``set_instance`` also resets the time
    limit and MIP gap on ``opt.config``; they are set again afterwards. The
    callbacks run on the solver's thread (HiGHS' own, SCIP's is the one of
    ``solve()``), so the check is taken from this thread first and asked at
    most every ``_STOP_CHECK_INTERVAL`` seconds.

    Returns an Event that is set once the solver was interrupted, or None
    without a ``should_stop`` or for other solvers, which stop at the
    checkpoints around the solve.
    """
    should_stop = current_check()
    if should_stop is None or not hasattr(opt, "set_instance"):
        return None
    _set_instance(opt, model)
    solver_model = getattr(opt, "_solver_model", None)
    events = [getattr(solver_model, name, None) for name in _HIGHS_INTERRUPTS]
    if not _is_scip(opt) and not any(events):
        return None

    stopped = threading.Event()
    lock = threading.Lock()
    pending = {"next_check": 0.0, "warned": False}

    def _should_interrupt() -> bool:
        if not stopped.is_set():
            now = time.monotonic()
            with lock:
                if now < pending["next_check"]:
                    return False
                pending["next_check"] = now + _STOP_CHECK_INTERVAL
            try:
                if not should_stop():
                    return False
            except Exception as exc:  # the optimisation goes on, as without a check
                if not pending["warned"]:
                    pending["warned"] = True
                    logger.warning("should_stop failed during the optimisation (%s); it goes on.", exc)
                return False
            stopped.set()
        # also later callbacks: an interrupt in the LP relaxation may reach the MIP search
        return True

    if _is_scip(opt):
        solver_model.includeEventhdlr(_scip_stop_handler(_should_interrupt), "fheat_stop", "stops SCIP on a cancel")
        return stopped

    def _interrupt(event):
        if _should_interrupt():
            event.interrupt()

    for event in events:
        if event is not None:
            event.subscribe(_interrupt)
    return stopped


def _scip_stop_handler(should_interrupt):
    """A SCIP event handler that interrupts the solve once ``should_interrupt()`` is true."""
    from pyscipopt import SCIP_EVENTTYPE, Eventhdlr

    events = (SCIP_EVENTTYPE.NODESOLVED, SCIP_EVENTTYPE.LPSOLVED)

    class _ScipStop(Eventhdlr):
        def eventinit(self):
            for event in events:
                self.model.catchEvent(event, self)

        def eventexit(self):
            for event in events:
                self.model.dropEvent(event, self)

        def eventexec(self, event):
            if should_interrupt():
                self.model.interruptSolve()

    return _ScipStop()


def _set_instance(opt, model) -> None:
    """Build the solver's instance of ``model`` now; set_instance resets opt.config, so the limits set before are kept."""
    # HiGHS keeps the model in _model, SCIP in _pyomo_model
    if getattr(opt, "_model", None) is model or getattr(opt, "_pyomo_model", None) is model:
        return
    config = getattr(opt, "config", None)
    limits = {key: getattr(config, key) for key in ("time_limit", "rel_gap", "threads") if config is not None and key in config}
    opt.set_instance(model)
    for key, value in limits.items():
        setattr(config, key, value)


def _fixed_start(model, lam, settings, tcfg, analysis):
    """``(variable, value)`` of every model variable for the start net ``lam``, or None without a feasible one.

    The start net's edges (``(lambda_ij, lambda_ji)``) are fixed in topotherm's
    model and the rest (flows, source power, costs) is solved with them, so the
    start is feasible for the MILP. ``analysis`` gets the time of that solve
    and the start net's profit (see ``PipelineState.network_analysis``).
    """
    import pyomo.environ as pyo

    lam_ij, lam_ji = lam
    for k in model.set_n_i:
        model.lambda_["ij", k].fix(float(lam_ij[k]))
        model.lambda_["ji", k].fix(float(lam_ji[k]))
    try:
        opt = pyo.SolverFactory(tcfg.solver)
        _set_solver_limits(opt, settings.solver.time_limit, settings.solver.mip_gap, tcfg.threads)
        started = time.perf_counter()
        result = opt.solve(model, tee=False, load_solutions=False)
        analysis["start_fixed_seconds"] = time.perf_counter() - started
        cond = result.solver.termination_condition
        if cond != pyo.TerminationCondition.optimal:
            logger.warning("topotherm's model with the start net gave no optimum (%s); no start solution.", cond)
            return None
        model.solutions.load_from(result)
        analysis["start_profit"] = -float(pyo.value(model.obj))
        return [(v, v.value) for v in model.component_data_objects(pyo.Var) if v.value is not None]
    finally:
        model.lambda_.unfix()


def _set_start(opt, model, values) -> bool:
    """Hand ``values`` (pairs of pyomo variable and value) to HiGHS or SCIP as its first solution; True if it took it."""
    if not hasattr(opt, "set_instance"):
        # shortcut: Gurobi/CPLEX would take it with solve(warmstart=True); add when they are used
        logger.warning("The start solution is passed to HiGHS and SCIP only; %s starts without it.", type(opt).__name__)
        return False
    if _is_scip(opt):
        return _set_scip_start(opt, model, values)
    import highspy

    _set_instance(opt, model)
    var_map = opt._pyomo_var_to_solver_var_map
    pairs = [(var_map[id(v)], value) for v, value in values if id(v) in var_map]
    index = np.array([i for i, _ in pairs], dtype=np.int32)
    value = np.array([x for _, x in pairs], dtype=float)
    status = opt._solver_model.setSolution(len(pairs), index, value)
    accepted = status == highspy.HighsStatus.kOk
    (logger.info if accepted else logger.warning)("Start solution handed to HiGHS (%d values): %s", len(pairs), status)
    return accepted


def _set_scip_start(opt, model, values) -> bool:
    """SCIP part of :func:`_set_start`: the start is checked first, as SCIP's addSol stores infeasible ones too."""
    import pyomo.environ as pyo

    _set_instance(opt, model)
    scip = opt._solver_model
    sol = scip.createSol()
    var_map = opt._pyomo_var_to_solver_var_map
    n_values = 0
    for var, value in values:
        var.set_value(value, skip_validation=True)  # the objective below is evaluated on the start
        if var in var_map:
            sol[var_map[var]] = value
            n_values += 1
    # Pyomo hands mutable parameters and the objective to SCIP as variables
    for param, scip_var in opt._pyomo_param_to_solver_param_map.items():
        sol[scip_var] = param.value
    if opt._obj_var is not None:
        sol[opt._obj_var] = pyo.value(model.obj)
    accepted = bool(scip.checkSol(sol, printreason=False, original=True)) and bool(scip.addSol(sol))
    (logger.info if accepted else logger.warning)("Start solution handed to SCIP (%d values): %s", n_values, accepted)
    return accepted


def _merge_close_nodes(gdf_nodes, gdf_edges, min_length: float = _MIN_EDGE_LENGTH):
    """Merge the street nodes at both ends of a candidate edge shorter than ``min_length``.

    topotherm splits a street where a house connection meets it; a meeting
    point millimetres from a street vertex leaves an edge that short, and its
    length as coefficient (down to ~1e-7) made HiGHS prove wrong optima (seen
    2026-11-23). Only "internal" (street) nodes merge, so buildings and sources
    keep their one connection edge; the edges at a merged node get the kept
    node's position as end point and their length anew.
    """
    kind = dict(zip(gdf_nodes["Node_ID"], gdf_nodes["Type"]))
    parent: dict = {}

    def find(node):
        while node in parent:
            node = parent[node]
        return node

    for u, v in gdf_edges.loc[gdf_edges["Length"] < min_length, ["u", "v"]].itertuples(index=False):
        ru, rv = find(u), find(v)
        if ru != rv and kind[ru] == kind[rv] == "internal":
            parent[rv] = ru
    if not parent:
        return gdf_nodes, gdf_edges

    point = dict(zip(gdf_nodes["Node_ID"], gdf_nodes.geometry))
    old = gdf_edges[["u", "v"]]
    edges = gdf_edges.copy()
    edges["u"], edges["v"] = old["u"].map(find), old["v"].map(find)
    edges = edges[edges["u"] != edges["v"]]
    lines = []
    for (ou, ov), (nu, nv), line in zip(
        old.loc[edges.index].itertuples(index=False), edges[["u", "v"]].itertuples(index=False), edges.geometry
    ):
        coords = list(line.coords)
        for was, now in ((ou, nu), (ov, nv)):
            if was != now:
                end = 0 if shapely.Point(coords[0]).distance(point[was]) <= shapely.Point(coords[-1]).distance(point[was]) else -1
                coords[end] = (point[now].x, point[now].y)
        lines.append(LineString(coords))
    edges = edges.set_geometry(gpd.GeoSeries(lines, index=edges.index, crs=gdf_edges.crs))
    edges["Length"] = edges.geometry.length
    nodes = gdf_nodes[~gdf_nodes["Node_ID"].isin(parent)].reset_index(drop=True)
    logger.info("Merged %d street nodes closer than %s m.", len(parent), min_length)
    return nodes, edges.reset_index(drop=True)


def _as_2d_float(arr) -> np.ndarray:
    """Coerce topotherm's object-dtype matrices to (rows, timesteps) float."""
    a = np.asarray(arr)
    if a.dtype == object:
        a = np.vstack([np.atleast_1d(np.asarray(x, dtype=float)) for x in a])
    else:
        a = np.asarray(a, dtype=float)
    return a.reshape(a.shape[0], -1)


def _tighten_big_m(model, mat, regression_losses) -> None:
    """Bound every pipe and source power by the buildings' total power plus all losses.

    topotherm 0.6.0 takes the capacity of its largest pipe as Big-M
    (``cons_power_bigm_P``: P ≤ M·λ), e.g. 200 MW for a 2 MW network. With
    coefficients that far apart HiGHS proves wrong optima. No pipe carries more
    than the source delivers: the buildings Q plus the losses (a·P + b)·l of the
    built pipes, at most a·M·L + b·L over all candidate pipes (length L), so
    M = (Q + b·L) / (1 − a·L) cuts off no network.
    """
    q = float(np.asarray(mat["q_c"], dtype=float).sum(axis=0).max())
    length = float(np.asarray(mat["l_i"], dtype=float).sum())
    a, b = float(regression_losses["a"]), float(regression_losses["b"])
    if a * length >= 1:
        return  # no finite bound from the losses; topotherm's stays
    big_m = (q + b * length) / (1 - a * length)
    for (d, k, t), con in model.cons_power_bigm_P.items():
        if big_m < model.P[d, "in", k, t].ub:
            con.set_value(model.P[d, "in", k, t] - big_m * model.lambda_[d, k] <= 0)
    for var in (model.P, model.P_source, model.P_source_inst):
        for v in var.values():
            if v.ub is None or v.ub > big_m:
                v.setub(max(big_m, v.lb or 0.0))


def _house_connections(mat) -> np.ndarray:
    """True for every candidate edge that ends at a building (sink)."""
    a_i = np.asarray(mat["a_i"])
    sinks = set(np.argmax(np.asarray(mat["a_c"]) != 0, axis=0).tolist())
    start, end = np.argmax(a_i == 1, axis=0), np.argmax(a_i == -1, axis=0)
    return np.array([int(u) in sinks or int(v) in sinks for u, v in zip(start, end)])


def _weigh_pipe_capex(model, mat, regressions, economics) -> None:
    """Replace topotherm's pipe CAPEX constraint by F|Heat's: own lines for house connections and routes.

    topotherm 0.6.0 prices every candidate edge k with (a·P_k + b·λ_k)·l_k in
    ``model.capex_pipe_constr`` (single time step 0, P indexed
    [dir, "in", k, t], lambda_ indexed [dir, k]), with one line for all
    edges. Here an edge to a building takes the house connection line, every
    other edge the route line (:func:`pipe_regressions`), and the civil works
    multiplier mat["civil_m"] (1 without layers) scales the term — the same m
    the net's pipe_cost uses.
    """
    import pyomo.environ as pyo

    house = _house_connections(mat)
    # plain floats: numpy scalars on the left of a pyomo expression misbehave
    a = [float(regressions["house" if h else "route"]["a"]) for h in house]
    b = [float(regressions["house" if h else "route"]["b"]) for h in house]
    l_i = [float(v) for v in np.asarray(mat["l_i"], dtype=float)]
    m = [float(v) for v in np.asarray(mat["civil_m"], dtype=float)] if "civil_m" in mat else [1.0] * len(l_i)
    pipe_annuity = float(annuity(economics.pipes_c_irr, economics.pipes_lifetime))

    def _rule(mdl):
        return mdl.capex_pipes == sum(
            (
                a[k] * (mdl.P["ij", "in", k, 0] + mdl.P["ji", "in", k, 0])
                + b[k] * (mdl.lambda_["ij", k] + mdl.lambda_["ji", k])
            )
            * l_i[k]
            * m[k]
            for k in mdl.set_n_i
        ) * pipe_annuity

    model.del_component(model.capex_pipe_constr)
    model.capex_pipe_constr = pyo.Constraint(rule=_rule, doc="CAPEX Pipe (F|Heat catalogue, civil works weighted)")


class TopothermBackend(NetworkBackend):
    """Network generation via topotherm's STS optimisation."""

    name = "expert"

    # -- public ---------------------------------------------------------

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        tt = _require_topotherm()
        tcfg = config.topotherm

        pipe_info = resolve_pipe_info(adapter)

        sinks, roads, srcs = self._to_topotherm_inputs(buildings, streets, source)
        raise_if_cancelled()
        mat, gdf_nodes, gdf_edges = self._build_matrices(tt, sinks, roads, srcs, buildings.crs)
        raise_if_cancelled()
        civil = self._candidate_civil_factors(mat, gdf_edges, civil_layers, buildings.crs, config)
        settings = self._build_settings(tt, config)
        power = pd.to_numeric(buildings[cols.THERMAL_POWER], errors="coerce").fillna(0.0)
        regressions = pipe_regressions(
            pipe_info, config.supply_temperature, config.return_temperature,
            route_kw=float(power.sum()), house_kw=float(power.max()),
        )
        # F|Heat sizes the source with simultaneity: the same for the whole area, as topotherm's model is linear
        settings.economics.source_c_inv = [float(config.economics.source_c_inv) * calculate_glf(len(buildings))]
        self.analysis = {}
        start = None
        if tcfg.start_solution == "heuristic":
            start = self._heuristic_start(buildings, streets, source, config, adapter, civil_layers, mat, gdf_edges)
        model, opt_mats, self.time_limit_solution = self._solve(
            tt, mat, settings, tcfg, self.analysis, start, regressions
        )
        nodes_df, edges_df = tt.postprocessing.to_dataframe(opt_mats, mat)
        raise_if_cancelled()

        net_gdf = self._to_net_gdf(
            edges_df, nodes_df, buildings, pipe_info, config,
            civil=self._result_civil(civil, opt_mats, mat, edges_df),
            lines=self._result_lines(gdf_edges, opt_mats, mat, edges_df),
        )
        buildings = self._writeback_connect(buildings, edges_df, nodes_df)
        return net_gdf, buildings

    def _heuristic_start(self, buildings, streets, source, config, adapter, civil_layers, mat, gdf_edges):
        """``(lambda_ij, lambda_ji)`` of the heuristic's net, or None; ``self.analysis`` gets its time."""
        started = time.perf_counter()
        try:
            net = heuristic_net(buildings, streets, source, config, adapter, civil_layers)
            lam = candidate_lambda(net, gdf_edges, mat) if not net.empty else None
        except Exception as exc:  # noqa: BLE001 — the start only helps; a cancel (BaseException) still stops
            logger.warning("No start solution: %s", exc, exc_info=not isinstance(exc, NetworkBackendError))
            lam = None
        self.analysis["start_seconds"] = time.perf_counter() - started
        if lam is None:
            logger.info("The heuristic connects no building; topotherm starts without a start solution.")
        return lam

    # -- step 1: FHeat frames -> topotherm frames -------------------------

    @staticmethod
    def _to_topotherm_inputs(buildings, streets, source):
        """Map canonical FHeat columns onto topotherm's ts_/flh_ contract.

        The *undiversified* thermal power goes in as ``ts_0`` — the GLF is
        deliberately not applied here (it is a post-processing concern).
        """
        if cols.ROUTABLE in streets.columns:
            streets = streets[streets[cols.ROUTABLE] == 1]
        if streets.empty:
            raise NetworkBackendError(
                "No routable streets left for the expert mode.", code=NO_ROUTABLE_STREETS
            )

        sinks = gpd.GeoDataFrame(
            {
                "ts_0": buildings[cols.THERMAL_POWER].astype(float).values,
                "flh_0": buildings[cols.FULL_LOAD_HOURS].astype(float).values,
            },
            geometry=buildings.geometry.values,
            crs=buildings.crs,
        )
        # topotherm finds the nearest road by index label (idxmin) but reads it by
        # position (iloc). Filtered-out streets leave gaps in the index, and the
        # buildings are then connected to the wrong road.
        roads = streets[["geometry"]].reset_index(drop=True)
        srcs = source[["geometry"]].reset_index(drop=True)
        if srcs.crs != buildings.crs:
            srcs = srcs.to_crs(buildings.crs)

        # topotherm matches nodes by exact coordinate; a source sitting on a road
        # vertex produces two candidate nodes and silently drops the edge.
        road_union = roads.geometry.union_all()
        on_road = srcs.geometry.distance(road_union) < _MIN_SOURCE_OFFSET
        if bool(on_road.any()):
            raise NetworkBackendError(
                "The heat source lies exactly on the street network. topotherm "
                "cannot resolve the resulting duplicate node. Move the source "
                f"point at least {_MIN_SOURCE_OFFSET} m off the street geometry.",
                code=SOURCE_ON_STREET,
            )
        return sinks, roads, srcs

    # -- step 2: incidence matrices ---------------------------------------

    @staticmethod
    def _build_matrices(tt, sinks, roads, srcs, crs):
        gdf_nodes, gdf_edges = tt.create_matrices.connect_sinks_from_gdfs(
            sinks=sinks,
            roads=roads,
            sources=srcs,
            buffer=_CONNECTION_BUFFER,
            crs=crs,
        )
        unmatched = int((gdf_edges["u"] == "").sum() + (gdf_edges["v"] == "").sum())
        if unmatched:
            raise NetworkBackendError(
                f"{unmatched} edge endpoints could not be matched to a node. "
                "This usually means duplicate or coincident geometries in the "
                "street/source input.",
                code=UNMATCHED_NODES,
            )
        gdf_nodes, gdf_edges = _merge_close_nodes(gdf_nodes, gdf_edges)
        raise_if_cancelled()
        # topotherm drops duplicate candidate edges here; the gdf_edges it
        # returns stays aligned with the matrices: mat["l_i"][k] and column k
        # of a_i belong to gdf_edges.iloc[k] (topotherm 0.6.0).
        mat, gdf_nodes, gdf_edges = tt.create_matrices.create_matrices_from_gdf(gdf_nodes, gdf_edges)

        # topotherm returns object arrays here; the model needs 2-D floats.
        mat["q_c"] = _as_2d_float(mat["q_c"])
        mat["flh_sinks"] = _as_2d_float(mat["flh_sinks"])
        mat["l_i"] = np.asarray(mat["l_i"], dtype=float)
        n_src = mat["a_p"].shape[1]
        weighted = (mat["q_c"] * mat["flh_sinks"]).sum(axis=0) / mat["q_c"].sum(axis=0)
        mat["flh_sources"] = np.tile(np.round(weighted, 2), (n_src, 1))
        return mat, gdf_nodes, gdf_edges

    @staticmethod
    def _candidate_civil_factors(mat, gdf_edges, civil_layers, crs, config):
        """Civil works factor per candidate edge, stored as mat["civil_f"] / ["civil_m"].

        Returns the factors and surfaces in candidate order, or None without
        usable layers — then mat is left untouched and the model stays
        topotherm's own.
        """
        if not usable_layers(civil_layers):
            return None
        lines = gdf_edges.geometry.reset_index(drop=True)
        l_i = np.asarray(mat["l_i"], dtype=float)
        if len(lines) != len(l_i) or not np.allclose(lines.length.to_numpy(), l_i, rtol=1e-6, atol=1e-6):
            logger.warning(
                "topotherm's candidate edges do not match its matrices; the routes "
                "are chosen without civil works factors."
            )
            return None
        civil = civil_factors_for_lines(lines, civil_layers, crs=crs)
        factor = civil[cols.CIVIL_COST_FACTOR].to_numpy(dtype=float)
        mat["civil_f"] = factor
        mat["civil_m"] = np.atleast_1d(cost_multiplier(factor, config.civil_cost_share))
        return civil

    # -- step 3: FHeatConfig -> topotherm Settings -------------------------

    @staticmethod
    def _build_settings(tt, config):
        tcfg = config.topotherm
        if tcfg.settings_yaml:
            settings = tt.settings.load(tcfg.settings_yaml)
        else:
            settings = tt.settings.Settings()

        # FHeatConfig stays the single source of truth for the temperatures;
        # the pipes come from F|Heat's catalogue (pipe_regressions), not from settings.piping
        settings.temperatures.supply = float(config.supply_temperature)
        settings.temperatures.return_ = float(config.return_temperature)

        settings.solver.mip_gap = float(tcfg.mip_gap)
        settings.solver.time_limit = int(tcfg.time_limit)

        c, e = config.economics, settings.economics
        e.heat_price = float(c.heat_price)
        e.source_price = [[float(c.source_price)]]
        e.source_c_inv = [float(c.source_c_inv)]
        e.source_c_irr = [float(c.source_c_irr)]
        e.source_lifetime = [float(c.source_lifetime)]
        e.source_max_power = [float(tcfg.source_max_power)]
        e.pipes_c_irr = float(c.pipes_c_irr)
        e.pipes_lifetime = float(c.pipes_lifetime)
        return settings

    # -- step 4: solve -----------------------------------------------------

    @staticmethod
    def _solve(tt, mat, settings, tcfg, analysis, start, regressions):
        """Solve topotherm's model; ``analysis`` gets the solver time and the profit (see ``PipelineState.network_analysis``).

        ``start``: ``(lambda_ij, lambda_ji)`` of a net handed to the solver as its
        first solution, or None. ``regressions``: :func:`pipe_regressions`.
        """
        import pyomo.environ as pyo

        r_cap, r_loss = regressions["route"], regressions["losses"]
        logger.info(
            "Pipe model R²: routes %.4f, house connections %.4f, losses %.4f",
            r_cap["r2"], regressions["house"]["r2"], r_loss["r2"],
        )
        raise_if_cancelled()

        model = tt.models.single_timestep.create(
            matrices=mat,
            sets=tt.models.sets.create(mat),
            economics=settings.economics,
            optimization_mode=tcfg.optimization_mode,
            regression_inst=r_cap,
            regression_losses=r_loss,
        )
        _weigh_pipe_capex(model, mat, regressions, settings.economics)
        _tighten_big_m(model, mat, r_loss)
        opt = pyo.SolverFactory(tcfg.solver)
        if not opt.available(False):
            raise NetworkBackendError(
                f"Solver '{tcfg.solver}' is not available. Install a MILP solver, "
                "e.g. `pip install highspy` for the open-source HiGHS solver.",
                code=SOLVER_UNAVAILABLE,
            )
        started = time.perf_counter()
        values = _fixed_start(model, start, settings, tcfg, analysis) if start is not None else None
        # the time limit covers the start solution too, so the job stays inside its worker limit
        used = time.perf_counter() - started + analysis.get("start_seconds", 0.0)
        time_limit = max(1.0, settings.solver.time_limit - used)
        raise_if_cancelled()
        _set_solver_limits(opt, time_limit, settings.solver.mip_gap, tcfg.threads)
        raise_if_cancelled()
        # from here: the solver's instance of the model is built in every case
        started = time.perf_counter()
        stopped = _interrupt_on_cancel(opt, model)
        if values is not None:
            analysis["start_ok"] = _set_start(opt, model, values)
        raise_if_cancelled()
        # loaded only once it is optimal: Pyomo's newer interface raises when
        # the time limit ends the run before any feasible solution
        result = opt.solve(model, tee=False, load_solutions=False)
        analysis["solver_seconds"] = time.perf_counter() - started
        if stopped is not None and stopped.is_set():
            # Pyomo reports HiGHS' interrupt only as "unknown"
            raise CalculationCancelled("The calculation was cancelled during the optimisation.")
        raise_if_cancelled()

        cond = result.solver.termination_condition
        time_limit_solution = None
        if cond == pyo.TerminationCondition.maxTimeLimit and len(result.solution):
            # the best solution found until the time limit, not proven optimal
            time_limit_solution = {"gap": _relative_gap(result)}
            logger.warning("topotherm reached the time limit; using its best solution (gap %s).", time_limit_solution["gap"])
            result.solver.status = pyo.SolverStatus.ok  # Pyomo warns when loading an "aborted" result
        elif cond != pyo.TerminationCondition.optimal:
            code = TIME_LIMIT if cond == pyo.TerminationCondition.maxTimeLimit else NO_OPTIMAL_SOLUTION
            raise NetworkBackendError(f"topotherm optimisation failed: {cond}", code=code)
        model.solutions.load_from(result)
        analysis["profit"] = -float(pyo.value(model.obj))

        try:
            opt_mats = tt.postprocessing.sts(model=model, matrices=mat, settings=settings)
        except ValueError as exc:
            raise NetworkBackendError(
                "topotherm built an empty network — in 'economic' mode no "
                "connection was profitable. Raise `heat_price`, lower "
                "`source_price`/`pipes_c_irr`, or use optimization_mode='forced'.",
                code=EMPTY_NETWORK,
            ) from exc
        if np.asarray(opt_mats["p"]).size == 0 or np.asarray(opt_mats["q_c"]).size == 0:
            raise NetworkBackendError(
                "topotherm built an empty network — in 'economic' mode no "
                "connection was profitable. Raise `heat_price`, lower "
                "`source_price`/`pipes_c_irr`, or use optimization_mode='forced'.",
                code=EMPTY_NETWORK,
            )
        return model, opt_mats, time_limit_solution

    # -- step 5: topotherm result -> NetSchema ------------------------------

    @staticmethod
    def _built_candidates(opt_mats, mat, edges_df):
        """Candidate index of every built edge, in the order of ``edges_df``.

        topotherm's postprocessing keeps the built candidate edges in their
        order: those with lambda_ij or lambda_ji set (``lambda_b_orig`` != 0).
        None when that mapping does not add up.
        """
        kept = np.flatnonzero(np.asarray(opt_mats["lambda_b_orig"], dtype=float).ravel() != 0)
        lengths = np.asarray(mat["l_i"], dtype=float)
        if len(kept) != len(edges_df) or not np.allclose(
            lengths[kept], edges_df["length"].to_numpy(float), rtol=1e-6, atol=1e-6
        ):
            return None
        return kept

    @staticmethod
    def _result_civil(civil, opt_mats, mat, edges_df):
        """Civil works factors of the built edges, in the order of ``edges_df``.

        None without layers, or when the built edges cannot be mapped to their
        candidates — the step then intersects the result lines instead.
        """
        if civil is None:
            return None
        kept = TopothermBackend._built_candidates(opt_mats, mat, edges_df)
        if kept is None:
            logger.warning(
                "Could not map topotherm's built edges to their candidates; the civil "
                "works factors are taken from the result lines instead."
            )
            return None
        return civil.iloc[kept].reset_index(drop=True)

    @staticmethod
    def _result_lines(gdf_edges, opt_mats, mat, edges_df):
        """Street geometry of every built edge, running from start to end node.

        topotherm's result has only the two end nodes of an edge; the candidate
        line in ``gdf_edges`` follows the street in between. Its point order is
        the one of the street data, so a line whose first point lies at the end
        node is reversed. An edge whose line does not end at its two nodes gets
        None (straight line in :meth:`_to_net_gdf`); all None when the built
        edges cannot be mapped to their candidates.
        """
        kept = TopothermBackend._built_candidates(opt_mats, mat, edges_df)
        if kept is None:
            logger.warning(
                "Could not map topotherm's built edges to their candidates; the net "
                "shows straight lines between the nodes."
            )
            return None
        candidates = gdf_edges.geometry.reset_index(drop=True)
        lines = []
        for k, (_, r) in zip(kept, edges_df.iterrows()):
            line = candidates.iloc[k]
            if line is None or line.geom_type != "LineString":
                lines.append(None)
                continue
            start = np.array([r["x_start"], r["y_start"]], dtype=float)
            end = np.array([r["x_end"], r["y_end"]], dtype=float)
            first, last = np.asarray(line.coords[0]), np.asarray(line.coords[-1])
            if np.allclose(first[:2], start, atol=_NODE_TOLERANCE) and np.allclose(last[:2], end, atol=_NODE_TOLERANCE):
                lines.append(line)
            elif np.allclose(first[:2], end, atol=_NODE_TOLERANCE) and np.allclose(last[:2], start, atol=_NODE_TOLERANCE):
                lines.append(line.reverse())
            else:
                lines.append(None)
        if any(line is None for line in lines):
            logger.warning(
                "%d of topotherm's built edges do not end at their nodes; they are "
                "shown as straight lines.", sum(line is None for line in lines),
            )
        return lines

    @staticmethod
    def _to_net_gdf(edges_df, nodes_df, buildings, pipe_info, config, civil=None, lines=None):
        """Apply FHeat's own GLF + sizing to topotherm's topology.

        ``civil`` (from :meth:`_result_civil`) adds the civil works factor and
        road surface the optimisation used for each edge. ``lines`` (from
        :meth:`_result_lines`) is the street geometry of each edge; without it,
        or where an entry is None, the edge is a straight line between its nodes.
        """
        # downstream building count per edge (topotherm's a_i is directed)
        G = nx.DiGraph()
        for i, r in edges_df.iterrows():
            G.add_edge(int(r["start_node"]), int(r["end_node"]), idx=i)
        sink_nodes = set(nodes_df.index[nodes_df["type_"] == "sink"])
        n_bld = np.array(
            [
                len(({int(r["end_node"])} | nx.descendants(G, int(r["end_node"]))) & sink_nodes)
                for _, r in edges_df.iterrows()
            ],
            dtype=int,
        ).clip(min=1)

        power = edges_df["power"].to_numpy(float)      # kW, undiversified
        length = edges_df["length"].to_numpy(float)    # m
        edge_type = np.where(
            edges_df["to_consumer"].to_numpy(), cols.EDGE_TYPE_HOUSE_CONNECTION, cols.EDGE_TYPE_STREET
        )

        glf = np.array([calculate_glf(int(n)) for n in n_bld])
        power_glf = power * glf

        dn, vel, loss, loss_extra, vflow = [], [], [], [], []
        for p_glf, ln, et in zip(power_glf, length, edge_type):
            vf = calculate_volumeflow(
                p_glf, config.supply_temperature, config.return_temperature
            )
            d, v, l1, l2 = calculate_diameter_velocity_loss(
                vf,
                config.supply_temperature,
                config.return_temperature,
                ln,
                pipe_info,
                et,
            )
            vflow.append(vf)
            dn.append(d)
            vel.append(v)
            loss.append(l1)
            loss_extra.append(l2)

        if lines is None:
            lines = [None] * len(edges_df)
        geom = [
            line if line is not None
            else LineString([(r["x_start"], r["y_start"]), (r["x_end"], r["y_end"])])
            for line, (_, r) in zip(lines, edges_df.iterrows())
        ]
        civil_columns = {}
        if civil is not None:
            civil_columns = {
                cols.CIVIL_COST_FACTOR: civil[cols.CIVIL_COST_FACTOR].to_numpy(dtype=float),
                cols.ROAD_SURFACE: civil[cols.ROAD_SURFACE].to_numpy(),
            }
        return gpd.GeoDataFrame(
            {
                cols.TYPE: edge_type,
                cols.LENGTH: length,
                cols.THERMAL_POWER: power,
                cols.N_BUILDINGS: n_bld,
                cols.GLF: glf,
                cols.THERMAL_POWER_GLF: power_glf,
                cols.VOLUME_FLOW: np.asarray(vflow, dtype=float),
                # DN is passed through *uncast*: fheat's pipe catalogue labels
                # rows "PEX 50" / "KMR 100", so this column is a string in
                # phase 0 too. Coercing to float breaks on the real catalogue.
                cols.NOMINAL_DIAMETER: dn,
                cols.VELOCITY: np.asarray(vel, dtype=float),
                cols.HEAT_LOSS: np.asarray(loss, dtype=float),
                cols.HEAT_LOSS_EXTRA_INSULATION: np.asarray(loss_extra, dtype=float),
                **civil_columns,
            },
            geometry=geom,
            crs=buildings.crs,
        )

    # -- step 6: economic mode may drop buildings ---------------------------

    @staticmethod
    def _writeback_connect(buildings, edges_df, nodes_df):
        """Set connect=0 for buildings topotherm chose not to connect."""
        connected_pts = nodes_df.loc[nodes_df["type_"] == "sink", ["x", "y"]].to_numpy(float)
        if connected_pts.size == 0:
            raise NetworkBackendError(
                "topotherm built an empty network — no building was connected.",
                code=EMPTY_NETWORK,
            )
        # a spatial index instead of a buildings × sinks distance matrix (19 GB at 20,000)
        tree = shapely.STRtree(shapely.points(connected_pts))
        hit, _ = tree.query_nearest(buildings.geometry.centroid.values, max_distance=1e-6, all_matches=False)
        is_connected = np.zeros(len(buildings), dtype=int)
        is_connected[hit] = 1

        out = buildings.copy()
        dropped = int((out[cols.CONNECT].to_numpy(int) == 1).sum() - is_connected.sum())
        out[cols.CONNECT] = is_connected
        if dropped > 0:
            logger.info("topotherm (economic) left %d building(s) unconnected.", dropped)
        return out


def _fit_rows(power, first: int, need_kw: float | None) -> slice:
    """Catalogue rows from ``first`` to the first one that carries ``need_kw`` and one more.

    The extra row leaves room for the heat losses; without ``need_kw`` or a
    pipe that large: every row. At least two rows, so a line can be fitted.
    """
    carries = np.flatnonzero(power[first:] >= need_kw) if need_kw is not None else np.array([], dtype=int)
    last = first + int(carries[0]) + 1 if len(carries) else len(power) - 1
    return slice(first, min(max(last, first + 1), len(power) - 1) + 1)


def pipe_regressions(pipe_info, supply_temperature: float, return_temperature: float,
                     route_kw: float | None = None, house_kw: float | None = None) -> dict:
    """topotherm's linear pipe model, fitted to F|Heat's pipe catalogue.

    For every pipe of the catalogue: its largest power P [kW] from
    ``max_volumeFlow`` and the temperatures, and its heat loss [kW/m] as F|Heat
    computes it from the U-value. Returns lines y ≈ a·P + b (``a``, ``b``, ``r2``):

    - ``route``: ``cost_main`` [€/m] over the route pipes (from ``MAIN_PIPE_START``,
      as F|Heat sizes routes) up to the one that carries ``route_kw``, the power
      of all buildings; also ``power_flow_max_kW``, the pipes topotherm may build.
    - ``house``: ``cost_h-connect`` [€/m] over the pipes up to the one that
      carries ``house_kw``, the largest building.
    - ``losses``: heat loss [kW/m] over every route pipe
      (:func:`~fheat_core.algorithms.network.heat_loss_line`).

    Fitting only the pipes the area can need keeps the lines close to the
    prices of the small pipes most of the net is built with.
    """
    from scipy import stats

    if pipe_info is None or not {COST_MAIN, COST_HOUSE_CONNECTION} <= set(pipe_info.columns):
        raise NetworkBackendError(
            f"topotherm needs pipe costs: the pipe catalogue lacks {COST_MAIN} or {COST_HOUSE_CONNECTION}.",
            code=NO_PIPE_COSTS,
        )
    power = pipe_info["max_volumeFlow"].to_numpy(float) / calculate_volumeflow(1.0, supply_temperature, return_temperature)

    def line(rows, y):
        fit = stats.linregress(power[rows], y[rows])
        return {"a": float(fit.slope), "b": float(fit.intercept), "r2": float(fit.rvalue**2)}

    route = _fit_rows(power, MAIN_PIPE_START, route_kw)
    house = _fit_rows(power, 0, house_kw)
    return {
        "route": {**line(route, pd.to_numeric(pipe_info[COST_MAIN], errors="coerce").to_numpy(float)),
                  "power_flow_max_kW": power[route], "power_flow_max_partload": 1},
        "house": line(house, pd.to_numeric(pipe_info[COST_HOUSE_CONNECTION], errors="coerce").to_numpy(float)),
        "losses": heat_loss_line(pipe_info, supply_temperature, return_temperature),
    }
