"""fheat_solver: the deterministic network design (``network_mode`` "expert").

A mixed-integer model on Phase 0's street graph, after the method of the
THERMOS network model (Centre for Sustainable Energy, technical description
of the network model). Written anew in Python; no THERMOS code is used.

1. Graph: Phase 0's street graph with house and source connections. What the
   source cannot reach is dropped, dead ends without a building are pruned,
   and runs of street through nodes with two neighbours become one candidate
   edge (a "chain"), built in one of its two directions or not at all.
2. Bounds: a chain that is a bridge carries at most the power of the buildings
   behind it, and only away from the source; a chain in a loop at most the
   power that enters its loop. The same gives the most buildings behind it.
3. Costs per chain: F|Heat's pipe costs [€/m] over the power a pipe carries
   are a step function (one step per DN). Every chain gets its own straight
   line, fitted over the powers it can carry, times its length and civil works
   multiplier. Its pipe's heat losses cost the heat and the source capacity.
4. GLF iteration: the line applies to the chain's flow times its GLF. The
   first solve takes the GLF of the most buildings the chain can have behind
   it (the lowest), then the net is sized as every F|Heat net
   (:func:`~fheat_core.algorithms.network.compute_network`: GLF, DN, losses)
   and its real profit evaluated. The built chains take the GLF and losses of
   the sized net and the model is solved again, until a net repeats,
   ``MAX_ITERATIONS`` or the time limit. The net with the highest real profit
   is kept.

The objective is the annual profit: heat sold minus heat bought for the
buildings and the losses, minus the annuities of pipes and source capacity
(the source with the GLF of all connected buildings). ``forced`` connects every
building the source can reach; ``economic`` only the profitable ones.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

import geopandas as gpd
import networkx as nx
import numpy as np
from shapely.geometry import LineString, Point

from fheat_core import columns as cols
from fheat_core.algorithms.civil_cost import civil_factors_for_lines, cost_multiplier, usable_layers
from fheat_core.algorithms.network import calculate_glf, calculate_volumeflow, compute_network, pipe_index
from fheat_core.cancel import CalculationCancelled, current_check, raise_if_cancelled
from fheat_core.network.base import (
    EMPTY_NETWORK,
    NO_OPTIMAL_SOLUTION,
    NO_ROUTABLE_STREETS,
    SOLVER_UNAVAILABLE,
    TIME_LIMIT,
    NetworkBackendError,
)
from fheat_core.network.costs import COST_MAIN
from fheat_core.network.dijkstra import DijkstraBackend
from fheat_core.network.steiner import pipe_cost
from fheat_core.resources import resolve_pipe_info

logger = logging.getLogger(__name__)

MAX_ITERATIONS = 10   # solves of the GLF iteration
HOURS = 8760          # h/a: heat losses run all year
_FIT_SAMPLES = 64     # powers the cost line of a chain is fitted on
_STOP_CHECK_INTERVAL = 0.5  # s — the optimisation asks should_stop at most this often
# HiGHS callbacks that can interrupt: the LP relaxation (simplex, interior point) and the MIP search
_HIGHS_INTERRUPTS = ("cbSimplexInterrupt", "cbIpmInterrupt", "cbMipInterrupt")


@dataclass
class Chain:
    """A candidate edge: a run of graph edges between two junctions."""

    nodes: list
    kind: str            # edge type: street, house connection or source connection
    length: float        # m
    cost_length: float   # m, each edge's length times its civil works multiplier
    arcs: list = field(default_factory=list)  # (tail, head, upper kW, lower kW, most buildings behind)

    @property
    def edges(self):
        return list(zip(self.nodes, self.nodes[1:]))


class FheatSolverBackend(DijkstraBackend):
    """Pipe network from fheat_solver's mixed-integer model with GLF iteration."""

    name = "expert"

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        ocfg = config.optimization
        if streets.empty:
            raise NetworkBackendError("No routable streets left for the expert mode.", code=NO_ROUTABLE_STREETS)
        pipe_info = resolve_pipe_info(adapter)
        if COST_MAIN not in pipe_info.columns:
            raise NetworkBackendError(
                f"The pipe catalogue has no cost column {COST_MAIN}; the expert mode needs the pipe costs."
            )
        G, buildings, source = self._graph(buildings, streets, source)
        raise_if_cancelled()
        start = (source.geometry.iloc[0].x, source.geometry.iloc[0].y)
        node_of = [(c.x, c.y) for c in buildings[cols.CENTROID]]
        H = _reachable(G, start, set(node_of))
        reached = np.array([n in H for n in node_of])
        if not reached.any():
            raise NetworkBackendError("No building can be reached from the heat source.", code=EMPTY_NETWORK)
        if not reached.all():
            logger.warning("%d building(s) cannot be reached from the heat source; they stay unconnected.",
                           int((~reached).sum()))
        mult = _multipliers(H, civil_layers, buildings.crs, config.civil_cost_share)
        keep = {n for n, r in zip(node_of, reached) if r} | {start}
        chains = _chains(_pruned(H, keep), keep, mult)
        demand = {}
        for n, r, q in zip(node_of, reached, buildings[cols.THERMAL_POWER].to_numpy(float)):
            if r:
                demand.setdefault(n, []).append(float(q))
        _set_bounds(chains, start, demand)
        raise_if_cancelled()

        problem = _Problem(chains, start, demand, buildings, pipe_info, config, mult)
        self.analysis = {}
        net, connected, self.time_limit_solution = self._optimise(problem, G, ocfg)
        out = buildings.copy()
        dropped = int((out[cols.CONNECT].to_numpy(int) == 1).sum() - connected.sum())
        out[cols.CONNECT] = connected.astype(int)
        if dropped > 0:
            logger.info("fheat_solver left %d building(s) unconnected.", dropped)
        return net, out

    def _optimise(self, problem, G, ocfg):
        """``(net, connected per building, time_limit_solution)``: the GLF iteration."""
        return problem.iterate(G, ocfg, self.analysis)


# -- graph -----------------------------------------------------------------


def _reachable(G, start, terminals) -> nx.Graph:
    """The part of ``G`` the source reaches, without passing through a building."""
    if start not in G:
        return nx.Graph()
    seen, stack = {start}, [start]
    while stack:
        v = stack.pop()
        if v in terminals and v != start:
            continue  # heat does not flow through a building
        for w in G[v]:
            if w not in seen:
                seen.add(w)
                stack.append(w)
    H = G.subgraph(seen).copy()
    H.remove_edges_from(list(nx.selfloop_edges(H)))
    # an edge between two buildings carries nothing
    H.remove_edges_from([(u, v) for u, v in H.edges if u in terminals and v in terminals])
    return H


def _multipliers(H, civil_layers, crs, share) -> dict:
    """Civil works multiplier of every edge of ``H``, keyed by both directions (1 without layers)."""
    edges = list(H.edges)
    m = np.ones(len(edges))
    if edges and usable_layers(civil_layers):
        lines = gpd.GeoSeries([LineString([u, v]) for u, v in edges], crs=crs)
        factor = civil_factors_for_lines(lines, civil_layers, crs=crs)[cols.CIVIL_COST_FACTOR]
        m = np.atleast_1d(cost_multiplier(factor.to_numpy(), share))
    out = {}
    for (u, v), k in zip(edges, m):
        out[u, v] = out[v, u] = float(k)
    return out


def _pruned(H, keep) -> nx.Graph:
    """``H`` without dead ends: nodes with one neighbour that are neither a building nor the source."""
    H = H.copy()
    stack = [n for n in H if H.degree(n) <= 1 and n not in keep]
    while stack:
        n = stack.pop()
        if n in keep or n not in H or H.degree(n) > 1:
            continue
        neighbours = list(H[n])
        H.remove_node(n)
        stack.extend(neighbours)
    return H


def _chains(H, keep, mult) -> list[Chain]:
    """Runs of edges of the same type through nodes with two neighbours, each one candidate edge."""

    def junction(n):
        return n in keep or H.degree(n) != 2 or len({H.edges[n, w][cols.TYPE] for w in H[n]}) > 1

    chains, seen = [], set()
    for n in H:
        if not junction(n):
            continue
        for w in H[n]:
            if frozenset((n, w)) in seen:
                continue
            seen.add(frozenset((n, w)))
            path = [n, w]
            while not junction(path[-1]):
                nxt = next(x for x in H[path[-1]] if x != path[-2])
                seen.add(frozenset((path[-1], nxt)))
                path.append(nxt)
            if path[0] == path[-1]:
                continue  # a loop back to its own junction carries nothing
            steps = list(zip(path, path[1:]))
            length = [H.edges[a, b][cols.LENGTH] for a, b in steps]
            chains.append(Chain(
                nodes=path,
                kind=H.edges[n, w][cols.TYPE],
                length=float(sum(length)),
                cost_length=float(sum(ln * mult[e] for ln, e in zip(length, steps))),
            ))
    return chains


def _set_bounds(chains, start, demand) -> None:
    """The arcs of every chain with their bounds (``Chain.arcs``).

    Two-edge-connected blocks form a tree around the source's block. A bridge
    runs from its parent block to its child and carries at most the power
    of the child's block and all blocks behind it; a chain inside a block runs
    either way and carries at most the power behind that block. The lower
    bound is the smallest building behind: a built pipe carries at least one.
    No arc ends at the source or leaves a building.
    """
    S = nx.Graph()
    S.add_node(start)
    for c, ch in enumerate(chains):
        u, v = ch.nodes[0], ch.nodes[-1]
        if S.has_edge(u, v):
            S.edges[u, v]["chains"].append(c)
        else:
            S.add_edge(u, v, chains=[c])
    bridges = [(u, v) for u, v in nx.bridges(S) if len(S.edges[u, v]["chains"]) == 1]
    blocks = S.copy()
    blocks.remove_edges_from(bridges)
    block = {}
    for k, members in enumerate(nx.connected_components(blocks)):
        for n in members:
            block[n] = k
    tree = nx.Graph()
    tree.add_nodes_from(set(block.values()))
    tree.add_edges_from((block[u], block[v]) for u, v in bridges)
    root = block[start]
    parent = dict(nx.bfs_predecessors(tree, root))
    power = {k: [] for k in tree}
    for n, qs in demand.items():
        if n in block:
            power[block[n]].extend(qs)
    for k in nx.dfs_postorder_nodes(tree, root):
        if k in parent:
            power[parent[k]].extend(power[k])

    def bounds(k):
        qs = power[k]
        return (float(sum(qs)), float(min(qs)), len(qs)) if qs else (0.0, 0.0, 0)

    is_bridge = {frozenset(e) for e in bridges}
    for ch in chains:
        u, v = ch.nodes[0], ch.nodes[-1]
        if frozenset((u, v)) in is_bridge:
            tail, head = (u, v) if parent.get(block[v]) == block[u] else (v, u)
            candidates = [(tail, head, *bounds(block[head]))]
        else:
            candidates = [(u, v, *bounds(block[u])), (v, u, *bounds(block[u]))]
        ch.arcs = [
            arc for arc in candidates
            if arc[4] > 0 and arc[1] != start and (arc[0] == start or arc[0] not in demand)
        ]


# -- model -----------------------------------------------------------------


def _annuity(rate: float, years: float) -> float:
    """Annuity factor [1/a]; the limit 1/years at a rate of 0."""
    if rate == 0:
        return 1.0 / years
    q = (1 + rate) ** years
    return rate * q / (q - 1)


class _Problem:
    """The model's data and the GLF iteration."""

    def __init__(self, chains, start, demand, buildings, pipe_info, config, mult):
        ocfg = config.optimization
        self.chains, self.start, self.demand = chains, start, demand
        self.buildings, self.pipe_info, self.config, self.mult = buildings, pipe_info, config, mult
        self.ann_pipe = _annuity(ocfg.pipes_c_irr, ocfg.pipes_lifetime)
        self.ann_source = _annuity(ocfg.source_c_irr, ocfg.source_lifetime) * ocfg.source_c_inv  # €/(kW·a)
        self.loss_price = ocfg.source_price * HOURS + self.ann_source  # €/(kW·a) of heat losses
        self.margin = ocfg.heat_price - ocfg.source_price  # €/kWh sold
        self.ht, self.lt = config.supply_temperature, config.return_temperature
        self.k_loss = 2 * ((self.ht + self.lt) / 2 - 10) / 1000  # kW per W/(m·K) and m, as calculate_velocity_loss
        self.sold = {}  # €/a of the buildings at a node
        for c, q, flh in zip(buildings[cols.CENTROID], buildings[cols.THERMAL_POWER].astype(float),
                             buildings[cols.FULL_LOAD_HOURS].astype(float)):
            key = (c.x, c.y)
            self.sold[key] = self.sold.get(key, 0.0) + self.margin * q * flh
        # per chain: cost line (α €/m, β €/(m·kW)), GLF and heat losses [kW]
        self.alpha, self.beta, self.glf, self.loss = [], [], [], []
        for ch in chains:
            upper = max((a[2] for a in ch.arcs), default=0.0)
            lower = min((a[3] for a in ch.arcs), default=0.0)
            glf = calculate_glf(max(max((a[4] for a in ch.arcs), default=1), 1))
            a, b = self._cost_line(ch.kind, lower, glf * upper)
            self.alpha.append(a)
            self.beta.append(b)
            self.glf.append(glf)
            self.loss.append(self._loss_kw(ch, lower))
        self.glf_source = calculate_glf(max(sum(len(qs) for qs in demand.values()), 1))

    def _row(self, kind, kw):
        return pipe_index(calculate_volumeflow(kw, self.ht, self.lt), self.pipe_info, kind)

    def _unit_cost(self, kind, kw) -> float:
        return float(self.pipe_info[COST_MAIN].iloc[self._row(kind, kw)])

    def _cost_line(self, kind, low, high):
        """Least-squares line of the pipe costs [€/m] over the powers ``low``…``high`` [kW]."""
        if high <= low:
            return self._unit_cost(kind, low), 0.0
        kw = np.linspace(low, high, _FIT_SAMPLES)
        cost = np.array([self._unit_cost(kind, p) for p in kw])
        beta, alpha = np.polyfit(kw, cost, 1)
        return float(alpha), float(beta)

    def _loss_kw(self, ch, kw) -> float:
        """Heat losses [kW] of the chain in the pipe for ``kw``."""
        return self.k_loss * float(self.pipe_info["U-Value"].iloc[self._row(ch.kind, kw)]) * ch.length

    def iterate(self, G, ocfg, analysis):
        """``(net, connected per building, time_limit_solution)`` of the best net of the GLF iteration."""
        deadline = time.perf_counter() + ocfg.time_limit
        seen, best = set(), None
        analysis.update(iterations=0, solver_seconds=0.0)
        for _ in range(MAX_ITERATIONS):
            remaining = deadline - time.perf_counter()
            if best is not None and remaining < 1:
                break
            try:
                built, terminals, limit, seconds = self.solve(ocfg, max(1.0, remaining))
            except NetworkBackendError:
                if best is None:
                    raise
                break  # a later solve without a solution: the best so far stays
            analysis["iterations"] += 1
            analysis["solver_seconds"] += seconds
            key = (frozenset(built), frozenset(terminals))
            if key in seen:
                break
            seen.add(key)
            net, connected, profit, parts = self.evaluate(G, built, terminals)
            logger.info("fheat_solver iteration %d: %d chains, %d buildings, profit %.0f €/a",
                        analysis["iterations"], len(built), int(connected.sum()), profit)
            if best is None or profit > best[2]:
                best = (net, connected, profit, parts, limit)
            if limit is not None:
                break  # the time limit is spent
            self.update(net, built, len(terminals))
        net, connected, profit, parts, limit = best
        if not connected.any():
            raise NetworkBackendError("fheat_solver built an empty network: no connection was profitable.",
                                      code=EMPTY_NETWORK)
        analysis.update(profit=profit, **parts)
        return net, connected, limit

    def solve(self, ocfg, time_limit):
        """``(built chains, connected building nodes, time_limit_solution or None, seconds)`` of one solve."""
        try:
            import pyomo.environ as pyo
        except ImportError as exc:
            raise NetworkBackendError("The expert mode needs Pyomo: pip install fheat[solver].",
                                      code=SOLVER_UNAVAILABLE) from exc
        model, arcs, terminals = self._model(pyo, ocfg.optimization_mode == "forced")
        opt = pyo.SolverFactory(ocfg.solver)
        if not opt.available(False):
            raise NetworkBackendError(
                f"Solver '{ocfg.solver}' is not available. Install a MILP solver, "
                "e.g. `pip install highspy` for the open-source HiGHS solver.",
                code=SOLVER_UNAVAILABLE,
            )
        _set_solver_limits(opt, time_limit, ocfg.mip_gap, ocfg.threads)
        raise_if_cancelled()
        started = time.perf_counter()
        stopped = _interrupt_on_cancel(opt, model)
        # loaded only once there is one: Pyomo's newer interface raises when the time limit ends without
        result = opt.solve(model, tee=False, load_solutions=False)
        seconds = time.perf_counter() - started
        if stopped is not None and stopped.is_set():
            # Pyomo reports HiGHS' interrupt only as "unknown"
            raise CalculationCancelled("The calculation was cancelled during the optimisation.")
        raise_if_cancelled()
        cond = result.solver.termination_condition
        limit = None
        if cond == pyo.TerminationCondition.maxTimeLimit and len(result.solution):
            # the best solution found until the time limit, not proven optimal
            limit = {"gap": _relative_gap(result)}
            logger.warning("fheat_solver reached the time limit; using its best solution (gap %s).", limit["gap"])
            result.solver.status = pyo.SolverStatus.ok  # Pyomo warns when loading an "aborted" result
        elif cond != pyo.TerminationCondition.optimal:
            code = TIME_LIMIT if cond == pyo.TerminationCondition.maxTimeLimit else NO_OPTIMAL_SOLUTION
            raise NetworkBackendError(f"fheat_solver optimisation failed: {cond}", code=code)
        model.solutions.load_from(result)
        built = {c for k, (c, _, _) in enumerate(arcs) if pyo.value(model.x[k]) > 0.5}
        connected = {n for i, n in enumerate(terminals) if pyo.value(model.y[i]) > 0.5}
        return built, connected, limit, seconds

    def _model(self, pyo, forced):
        """``(model, arcs as (chain, tail, head), building nodes)``."""
        arcs, upper, lower, fixed, var = [], [], [], [], []
        for c, ch in enumerate(self.chains):
            line = self.ann_pipe * ch.cost_length
            for tail, head, up, low, _ in ch.arcs:
                arcs.append((c, tail, head))
                upper.append(up)
                lower.append(low)
                fixed.append(line * self.alpha[c] + self.loss_price * self.loss[c])
                var.append(line * self.beta[c] * self.glf[c])
        terminals = list(self.demand)
        revenue = [self.sold[n] - self.ann_source * self.glf_source * sum(self.demand[n]) for n in terminals]

        m = pyo.ConcreteModel()
        A, T = range(len(arcs)), range(len(terminals))
        m.x = pyo.Var(A, domain=pyo.Binary)
        m.f = pyo.Var(A, domain=pyo.NonNegativeReals, bounds=lambda _, a: (0.0, upper[a]))
        m.y = pyo.Var(T, domain=pyo.Binary)
        if forced:
            m.y.fix(1)
        m.cons = pyo.ConstraintList()
        into, out, pairs = {}, {}, {}
        for a, (c, tail, head) in enumerate(arcs):
            out.setdefault(tail, []).append(a)
            into.setdefault(head, []).append(a)
            pairs.setdefault(c, []).append(a)
            m.cons.add(m.f[a] <= upper[a] * m.x[a])
            if lower[a] > 0:
                m.cons.add(m.f[a] >= lower[a] * m.x[a])  # no pipe to nowhere
        for both in pairs.values():
            if len(both) == 2:
                m.cons.add(m.x[both[0]] + m.x[both[1]] <= 1)
        index = {n: i for i, n in enumerate(terminals)}
        for n in set(into) | set(out):
            if n == self.start:
                continue
            balance = sum(m.f[a] for a in into.get(n, [])) - sum(m.f[a] for a in out.get(n, []))
            if n in index:
                m.cons.add(balance == sum(self.demand[n]) * m.y[index[n]])
                m.cons.add(sum(m.x[a] for a in into.get(n, [])) == m.y[index[n]])
            else:
                m.cons.add(balance == 0)
        m.cons.add(sum(m.f[a] for a in out.get(self.start, [])) <= float(self.config.optimization.source_max_power))
        m.obj = pyo.Objective(
            expr=sum(revenue[i] * m.y[i] for i in T) - sum(fixed[a] * m.x[a] + var[a] * m.f[a] for a in A),
            sense=pyo.maximize,
        )
        return m, arcs, terminals

    def evaluate(self, G, built, terminals):
        """``(net, connected per building, annual profit, its parts)`` of the built chains, sized as every F|Heat net."""
        edges = [e for c in built for e in self.chains[c].edges]
        connected = np.array([(c.x, c.y) in terminals for c in self.buildings[cols.CENTROID]])
        source = gpd.GeoDataFrame(geometry=[Point(self.start)], crs=self.buildings.crs)
        net = compute_network(
            G.edge_subgraph(edges), self.buildings[connected], source, self.pipe_info,
            power_att=cols.THERMAL_POWER, htemp=self.ht, ltemp=self.lt, crs=self.buildings.crs,
        )
        if net.empty:
            return net, connected, 0.0, {}
        loss_kwh = float(net[cols.HEAT_LOSS].sum())
        power = sum(sum(self.demand[n]) for n in terminals)
        n_connected = int(connected.sum())
        parts = {  # €/a
            "margin": float(sum(self.sold[n] for n in terminals)),
            "loss_cost": float(self.config.optimization.source_price * loss_kwh),
            "source_annuity": float(self.ann_source * (calculate_glf(max(n_connected, 1)) * power + loss_kwh / HOURS)),
            "pipe_annuity": float(self.ann_pipe * pipe_cost(net, self.pipe_info, self.mult)),
        }
        profit = parts["margin"] - parts["loss_cost"] - parts["source_annuity"] - parts["pipe_annuity"]
        return net, connected, profit, parts

    def update(self, net, built, n_connected) -> None:
        """The built chains take the GLF and heat losses of the sized net; the source the GLF of all connected."""
        if net.empty:
            return
        n, loss = {}, {}
        for line, count, heat_loss in zip(net.geometry, net[cols.N_BUILDINGS], net[cols.HEAT_LOSS]):
            key = frozenset((line.coords[0], line.coords[-1]))
            n[key], loss[key] = int(count), float(heat_loss)
        for c in built:
            keys = [frozenset(e) for e in self.chains[c].edges]
            if keys[0] not in n:
                continue  # not on a route from the source
            self.glf[c] = calculate_glf(max(n[keys[0]], 1))
            self.loss[c] = sum(loss.get(k, 0.0) for k in keys) / HOURS
        self.glf_source = calculate_glf(max(n_connected, 1))


# -- solver plumbing -----------------------------------------------------------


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
