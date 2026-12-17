"""Several heat sources feed one common net (``network_mode`` "multi").

The source frame holds every source with its installed power, heat price and
investment (``source_power``, ``source_price``, ``source_investment``). One
source may have no power: it covers the rest, and its power follows from the
net. The net
is one tree over all sources and the connected buildings on fheat_solver's
simplified street graph. What each pipe carries follows from the sources on
its two sides (:mod:`fheat_core.algorithms.dispatch`).

1. Buildings: ``forced`` takes every reachable one. ``economic`` takes the sets
   a prize-collecting Steiner tree picks that must hold every source.
2. Growing: buildings and sources join the tree one by one where that costs the
   least. The cost of joining is the new pipes plus the larger DN of the pipes
   already there (GLF and DN steps). A weight from 0 to 1 trades these costs
   against the way to the nearest source, after the constrained Steiner tree of
   Vieth et al. and Lambert et al. (Energy 367, 2026, 142881). No way gets longer
   than ``multi_route_factor`` times the longest one on the shortest routes; what
   finds no such way gets its shortest one.
3. Improving: the cheapest trees of all weights take branches off and put them
   back where they cost the least, until nothing gets cheaper. ``economic`` also
   leaves out branches that earn less than they cost.

The yearly heat is split over the sources hour by hour with the buildings'
standard load profiles, the cheapest source first.
"""
from __future__ import annotations

import heapq
import logging
import math
from bisect import bisect_right

import geopandas as gpd
import networkx as nx
import numpy as np
import pandas as pd
from shapely.geometry import LineString

from fheat_core import columns as cols
from fheat_core.algorithms.dispatch import (
    Dispatch,
    by_price,
    fill_rest,
    run_order,
    source_powers,
    split_load,
    validate_sources,
)
from fheat_core.algorithms.network import calculate_glf, calculate_velocity_loss, calculate_volumeflow
from fheat_core.algorithms.slp import build_load_profile
from fheat_core.cancel import raise_if_cancelled
from fheat_core.network.base import (
    EMPTY_NETWORK,
    NO_ROUTABLE_STREETS,
    SOURCE_POWER_TOO_LOW,
    SOURCES_NOT_CONNECTED,
    NetworkBackendError,
)
from fheat_core.network.costs import COST_MAIN
from fheat_core.network.dijkstra import DijkstraBackend
from fheat_core.network.fheat_solver import HOURS, _annuity, _chains, _multipliers, _pruned, _reachable
from fheat_core.network.pcst import run_pcst
from fheat_core.resources import load_default_holidays, load_default_temperature, resolve_pipe_info

logger = logging.getLogger(__name__)

WEIGHTS = tuple(k / 10 for k in range(11))  # costs (0) … way to the source (1)
IMPROVED_TREES = 3    # cheapest grown trees that are improved
MAX_PASSES = 50       # passes over all branches while improving one tree
LOSS_SHARES = (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50)  # tried for the prizes of economic
TOLERANCE = 1e-6      # m and €/a


class MultiBackend(DijkstraBackend):
    """One tree over several heat sources and the buildings."""

    name = "multi"

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        if streets.empty:
            raise NetworkBackendError("No routable streets left for the multi mode.", code=NO_ROUTABLE_STREETS)
        validate_sources(source)
        pipe_info = resolve_pipe_info(adapter)
        if COST_MAIN not in pipe_info.columns:
            raise NetworkBackendError(f"The pipe catalogue has no cost column {COST_MAIN}; the multi mode needs the pipe costs.")
        order = run_order(source)
        G, buildings, source = self._graph(buildings, streets, by_price(source))
        p = _Problem(G, buildings, source, pipe_info, config, civil_layers, _load_shape(buildings, config, adapter))
        tree = _economic(p) if config.optimization.optimization_mode == "economic" else _forced(p)
        result = tree.result()
        self.analysis = {
            **{key: result[key] for key in ("profit", "margin", "loss_cost", "source_annuity", "pipe_annuity")},
            # as in the source frame
            **{key: [value for _, value in sorted(zip(order, result[key]))] for key in ("source_heat_mwh", "source_power_kw")},
            "longest_way": tree.longest_way(), "way_limit": tree.way_limit,
        }
        out = buildings.copy()
        out[cols.CONNECT] = [int((c.x, c.y) in tree.served) for c in buildings[cols.CENTROID]]
        dropped = int((buildings[cols.CONNECT] == 1).sum() - out[cols.CONNECT].sum())
        if dropped > 0:
            logger.info("The multi mode left %d building(s) unconnected.", dropped)
        return tree.net(buildings.crs), out


def _load_shape(buildings, config, adapter) -> np.ndarray:
    """Share of every hour in the yearly heat of the buildings (standard load profiles)."""
    # shortcut: the example year, not the DWD year of the results; only the split over the sources follows from it
    temperature, holidays = adapter.provide_temperature(), adapter.provide_holidays()
    profile = build_load_profile(
        buildings, pd.DataFrame(), config.year,
        load_default_temperature() if temperature is None else temperature,
        load_default_holidays(config.year) if holidays is None else holidays,
        config.building_class, config.wind_class,
    )[cols.BUILDING_DEMAND_SUM].to_numpy(dtype=float)
    if not profile.sum() > 0:  # no building has a load profile
        return np.full(len(profile), 1 / len(profile))
    return profile / profile.sum()


class _Problem:
    """Everything that stays the same for every tree."""

    def __init__(self, G, buildings, source, pipe_info, config, civil_layers, shape):
        self.G, self.pipe_info, self.config, self.shape = G, pipe_info, config, shape
        self.ocfg = ocfg = config.optimization
        self.sources = [(s.x, s.y) for s in source.geometry]
        self.bit = {s: 1 << i for i, s in enumerate(self.sources)}
        self.powers, self.prices = source_powers(source), source[cols.SOURCE_PRICE].astype(float).tolist()
        # €/a per kW of every source; every kW more in the net costs that of the one covering the rest
        self.kw_annuity = (_annuity(ocfg.source_c_irr, ocfg.source_lifetime) * source[cols.SOURCE_INVESTMENT].astype(float)).tolist()
        self.rest_annuity = self.kw_annuity[-1] if math.isinf(self.powers[-1]) else 0.0
        node_of = [(c.x, c.y) for c in buildings[cols.CENTROID]]
        H = _reachable(G, self.sources[0], set(node_of))
        if any(s not in H for s in self.sources):
            raise NetworkBackendError("No street connects the heat sources with each other.", code=SOURCES_NOT_CONNECTED)
        self.demand, self.heat = {}, {}  # building node -> (buildings, kW), kWh/a
        for n, kw, hours in zip(node_of, buildings[cols.THERMAL_POWER].astype(float), buildings[cols.FULL_LOAD_HOURS].astype(float)):
            if n in H:
                count, power = self.demand.get(n, (0, 0.0))
                self.demand[n] = (count + 1, power + kw)
                self.heat[n] = self.heat.get(n, 0.0) + kw * hours
        if not self.demand:
            raise NetworkBackendError("No building can be reached from the heat sources.", code=EMPTY_NETWORK)
        unreached = sum(n not in H for n in node_of)
        if unreached:
            logger.warning("%d building(s) cannot be reached from the heat sources; they stay unconnected.", unreached)

        keep = set(self.demand) | set(self.sources)
        self.chains = _chains(_pruned(H, keep), keep, _multipliers(H, civil_layers, buildings.crs, config.civil_cost_share))
        self.length = [ch.length for ch in self.chains]
        self.adjacent = {}  # node -> (neighbour, chain); none leaves a building: heat does not flow through it
        for c, ch in enumerate(self.chains):
            for tail, head in ((ch.nodes[0], ch.nodes[-1]), (ch.nodes[-1], ch.nodes[0])):
                if tail not in self.demand:
                    self.adjacent.setdefault(tail, []).append((head, c))

        ht, lt = config.supply_temperature, config.return_temperature
        self.flow_per_kw = calculate_volumeflow(1.0, ht, lt)
        self.max_flow = pipe_info["max_volumeFlow"].astype(float).tolist()
        self.first_pipe = [0 if ch.kind == cols.EDGE_TYPE_HOUSE_CONNECTION else 2 for ch in self.chains]  # as pipe_index
        unit, u_value = pipe_info[COST_MAIN].to_numpy(float), pipe_info["U-Value"].to_numpy(float)
        annuity = _annuity(ocfg.pipes_c_irr, ocfg.pipes_lifetime)
        k_loss = 2 * ((ht + lt) / 2 - 10) / 1000  # kW per W/(m·K) and m, as calculate_velocity_loss
        # per chain and pipe of the catalogue: annuity [€/a] and heat losses [kW]
        self.annuity = [(annuity * ch.cost_length * unit).tolist() for ch in self.chains]
        self.loss = [(k_loss * u_value * ch.length).tolist() for ch in self.chains]
        loss_price = HOURS * self.mean_price(sum(self.heat.values())) + self.rest_annuity  # €/a per kW
        self.cost = [[a + loss_price * kw for a, kw in zip(*row)] for row in zip(self.annuity, self.loss)]
        self.per_metre = annuity * float(unit[2])  # €/(m·a) of the smallest street pipe: a way in the unit of the costs

        # every node's shortest way to its nearest source
        self.shortest, self.towards = {s: 0.0 for s in self.sources}, {}
        heap = [(0.0, s) for s in self.sources]
        while heap:
            d, u = heapq.heappop(heap)
            if d > self.shortest[u]:
                continue
            for v, c in self.adjacent.get(u, ()):
                if d + self.length[c] < self.shortest.get(v, math.inf):
                    self.shortest[v], self.towards[v] = d + self.length[c], (u, c)
                    heapq.heappush(heap, (self.shortest[v], v))

    def heat_by_source(self, heat, loss_kw=0.0) -> list[float]:
        return [float(load.sum()) for load in split_load(heat * self.shape + loss_kw, self.powers)]

    def heat_cost(self, heat, loss_kw=0.0) -> float:
        return sum(kwh * price for kwh, price in zip(self.heat_by_source(heat, loss_kw), self.prices))

    def mean_price(self, heat) -> float:
        return self.heat_cost(heat) / heat if heat > 0 else self.prices[0]


class _Tree:
    """A tree rooted at the cheapest source: per node its parent and what lies behind the pipe to it."""

    def __init__(self, problem, served):
        self.p, self.root = problem, problem.sources[0]
        # what every end of the tree brings: (buildings, kW, sources)
        self.loads = {n: (*problem.demand[n], 0) for n in served} | {s: (0, 0.0, problem.bit[s]) for s in problem.sources[1:]}
        self.way_limit = problem.config.multi_route_factor * max(problem.shortest[n] for n in served)
        self._serve(served)
        self.parent = {}  # node -> (parent, chain)
        self.behind = {self.root: (0, 0.0, 0)}  # node -> (buildings, kW, sources)

    def _serve(self, served):
        self.served = set(served)
        self.dispatch = Dispatch(
            self.p.powers, sum(self.p.demand[n][0] for n in served), sum(self.p.demand[n][1] for n in served)
        )

    # -- costs

    def _pipe(self, c, load) -> int:
        """Row of the pipe catalogue for chain ``c`` with ``load`` behind it."""
        flow = self.dispatch.pipe_power(*load) * self.p.flow_per_kw
        return min(bisect_right(self.p.max_flow, flow, self.p.first_pipe[c]), len(self.p.max_flow) - 1)

    def _cost(self, c, load) -> float:
        """€/a of chain ``c`` with ``load`` behind it: annuity and heat losses; 0 for none."""
        return self.p.cost[c][self._pipe(c, load)] if load[0] or load[2] else 0.0

    def cost(self) -> float:
        return sum(self._cost(c, self.behind[v]) for v, (_, c) in self.parent.items())

    def result(self) -> dict:
        """Economics [€/a], heat per source and missing source power of the sized tree."""
        p = self.p
        pipes = [(c, self._pipe(c, self.behind[v])) for v, (_, c) in self.parent.items()]
        loss_kw = sum(p.loss[c][i] for c, i in pipes)
        heat = sum(p.heat[n] for n in self.served)
        without, total = p.heat_cost(heat), p.heat_cost(heat, loss_kw)
        powers = fill_rest(p.powers, self.dispatch.peak + loss_kw)
        r = {
            "margin": p.ocfg.heat_price * heat - without,
            "loss_cost": total - without,
            "source_annuity": sum(kw * a for kw, a in zip(powers, p.kw_annuity)),
            "pipe_annuity": sum(p.annuity[c][i] for c, i in pipes),
            "source_heat_mwh": [kwh / 1000 for kwh in p.heat_by_source(heat, loss_kw)],
            "source_power_kw": powers,
            "missing_kw": self.dispatch.peak + loss_kw - sum(p.powers),
        }
        r["profit"] = r["margin"] - r["loss_cost"] - r["source_annuity"] - r["pipe_annuity"]
        return r

    # -- the tree

    def _children(self) -> dict:
        children = {}
        for v, (u, _) in self.parent.items():
            children.setdefault(u, []).append(v)
        return children

    def _down(self, children) -> list:
        """Every node after its parent."""
        order = [self.root]
        for u in order:
            order.extend(children.get(u, ()))
        return order

    def _ways(self, children) -> dict:
        """Way [m] of every node to its nearest source along the tree."""
        order = self._down(children)
        way = {u: 0.0 if u in self.p.bit else math.inf for u in order}
        for v in reversed(order[1:]):
            u, c = self.parent[v]
            way[u] = min(way[u], way[v] + self.p.length[c])
        for v in order[1:]:
            u, c = self.parent[v]
            way[v] = min(way[v], way[u] + self.p.length[c])
        return way

    def longest_way(self) -> float:
        ways = self._ways(self._children())
        return max(ways[n] for n in self.served)

    def _add(self, v, load, sign=1):
        """``load`` joins at ``v`` (or leaves with ``sign`` -1): everything up to the root has it behind it."""
        n, kw, sources = load
        while True:
            bn, bkw, bsources = self.behind[v]
            self.behind[v] = (bn + sign * n, bkw + sign * kw, bsources | sources if sign > 0 else bsources & ~sources)
            if v == self.root:
                return
            v = self.parent[v][0]

    def _attach(self, path, load):
        for v, u, c in path:
            self.parent[v], self.behind[v] = (u, c), (0, 0.0, 0)
        self._add(path[-1][0], load)

    def _search(self, targets, load, weight, blocked=(), limit=math.inf, by_length=False):
        """Best way from the tree to one of ``targets`` for ``load``: ``(target, path, €/a, way to the source)`` or None.

        A label is (1 − weight) · costs + weight · way to the nearest source. The
        costs are the new pipes and what the pipes already there cost more;
        ``by_length`` takes the length of the new pipes instead.
        """
        p, children = self.p, self._children()
        ways = self._ways(children)
        n, kw, sources = load
        more, label, pred, heap = {self.root: 0.0}, {}, {}, []
        for u in self._down(children):
            if u != self.root:
                a, c = self.parent[u]
                bn, bkw, bsources = self.behind[u]
                more[u] = more[a] if by_length else (
                    more[a] + self._cost(c, (bn + n, bkw + kw, bsources | sources)) - self._cost(c, self.behind[u])
                )
            if u not in p.demand:
                label[u] = (1 - weight) * more[u] + weight * p.per_metre * ways[u]
                heap.append((label[u], u))
        heapq.heapify(heap)
        while heap:
            lab, u = heapq.heappop(heap)
            if lab > label[u]:
                continue
            if lab >= limit:
                return None
            if u in targets:
                path, v = [], u
                while v not in ways:
                    path.append((v, *pred[v]))
                    v = pred[v][0]
                cost = more[v] + sum(self._cost(c, load) for *_, c in path)
                return u, path[::-1], cost, ways[v] + sum(p.length[c] for *_, c in path)
            for v, c in p.adjacent.get(u, ()):
                if v in ways or v in blocked:
                    continue
                way = p.per_metre * p.length[c]
                new = lab + (1 - weight) * (way if by_length else self._cost(c, load)) + weight * way
                if new < label.get(v, math.inf):
                    label[v], pred[v] = new, (u, c)
                    heapq.heappush(heap, (new, v))
        return None

    def _link(self, target, load, weight, way_limit, way_behind=0.0, blocked=(), limit=math.inf):
        """:meth:`_search` with the first weight from ``weight`` on whose way keeps ``way_limit``; None without one."""
        for w in (w for w in WEIGHTS if w >= weight):
            hit = self._search({target}, load, w, blocked, limit if w == 0 else math.inf)
            if hit is None:
                return None
            if hit[3] + way_behind <= way_limit + TOLERANCE:
                return hit
        return None

    # -- growing

    def grow(self, weight, sources_first):
        """Connect every source and building; ``sources_first`` before the buildings, else after them."""
        if sources_first:
            self._grow_sources()
        left = set(self.served)
        while left:
            raise_if_cancelled()
            mean = (1, sum(self.loads[n][1] for n in left) / len(left), 0)
            n = self._search(left, mean, weight)[0]
            # a source that joins later only shortens the ways: checked at the end
            hit = self._link(n, self.loads[n], weight, self.way_limit if sources_first else math.inf)
            if hit:
                self._attach(hit[1], self.loads[n])
            else:
                self._shortest_ways([n])
            left.discard(n)
            self._join_passed_sources()
        self._grow_sources()
        ways = self._ways(self._children())
        far = [n for n in self.served if ways[n] > self.way_limit + TOLERANCE]
        if far:
            self._shortest_ways(far)
        return self

    def _grow_sources(self):
        """The sources not in the tree yet, the nearest one first."""
        self._join_passed_sources()
        while left := {s for s in self.p.sources[1:] if s not in self.parent}:
            s = self._search(left, (0, 0.0, 0), 0.0, by_length=True)[0]
            self._attach(self._link(s, self.loads[s], 0.0, math.inf)[1], self.loads[s])
            self._join_passed_sources()

    def _join_passed_sources(self):
        """A source the tree runs through feeds it."""
        for s in self.p.sources[1:]:
            if s in self.parent and not self.behind[s][2] & self.p.bit[s]:
                self._add(s, self.loads[s])

    def _shortest_ways(self, nodes):
        """``nodes`` get their shortest way to a source; no other way gets longer and the net stays one tree."""
        p = self.p
        ends = [v for v in self.loads if v in self.parent] + list(nodes)
        edges = {frozenset((v, u)): c for v, (u, c) in self.parent.items()}
        for v in nodes:
            while v in p.towards:
                u, c = p.towards[v]
                edges[frozenset((v, u))] = c
                v = u
        adjacent = {}
        for (a, b), c in edges.items():
            adjacent.setdefault(a, []).append((b, c))
            adjacent.setdefault(b, []).append((a, c))
        # every node on its shortest way within these pipes …
        way = {s: 0.0 for s in p.sources if s in adjacent or s == self.root}
        owner, pred = {s: s for s in way}, {}
        heap = [(0.0, s) for s in way]
        while heap:
            d, u = heapq.heappop(heap)
            if d > way[u]:
                continue
            for v, c in adjacent.get(u, ()):
                if d + p.length[c] < way.get(v, math.inf):
                    way[v], owner[v], pred[v] = d + p.length[c], owner[u], (u, c)
                    heapq.heappush(heap, (way[v], v))
        tree = nx.Graph()
        tree.add_nodes_from(owner)
        tree.add_edges_from((u, v, {"chain": c}) for v, (u, c) in pred.items())
        # … then the parts of the sources joined again, over the shortest connections
        joined = nx.utils.UnionFind(way)
        for (a, b), c in sorted(edges.items(), key=lambda e: sum(way[n] for n in e[0]) + p.length[e[1]]):
            if joined[owner[a]] != joined[owner[b]]:
                joined.union(owner[a], owner[b])
                tree.add_edge(a, b, chain=c)
        parent = dict(nx.bfs_predecessors(tree, self.root))
        self.parent = {}
        for v in ends:
            while v != self.root and v not in self.parent:
                self.parent[v] = (parent[v], tree.edges[v, parent[v]]["chain"])
                v = parent[v]
        self.behind = dict.fromkeys([self.root, *self.parent], (0, 0.0, 0))
        for v in dict.fromkeys(ends):
            self._add(v, self.loads[v])

    # -- improving

    def _branches(self) -> list:
        """Nodes a branch can be taken off at: buildings, sources and junctions."""
        children = self._children()
        return [v for v in self.parent if v in self.loads or len(children.get(v, ())) > 1]

    def _branch(self, v):
        """``(nodes behind v, pipes from v up to the node the branch leaves the tree at, that node, longest way behind v)``."""
        children = self._children()
        inside, stack, way_behind = set(), [(v, 0.0)], 0.0
        while stack:
            u, way = stack.pop()
            inside.add(u)
            if u in self.served:
                way_behind = max(way_behind, way)
            stack.extend((w, way + self.p.length[self.parent[w][1]]) for w in children.get(u, ()))
        pipes, u = [], v
        while True:
            up, c = self.parent[u]
            pipes.append((u, up, c))
            u = up
            if u == self.root or len(children[u]) > 1 or u in self.loads:
                return inside, pipes, u, way_behind

    def _saving(self, v, pipes, at) -> float:
        """€/a saved without the branch at ``v``: its ``pipes`` and the smaller DN from ``at`` to the root."""
        n, kw, sources = load = self.behind[v]
        saved = sum(self._cost(c, load) for *_, c in pipes)
        while at != self.root:
            up, c = self.parent[at]
            bn, bkw, bsources = self.behind[at]
            saved += self._cost(c, self.behind[at]) - self._cost(c, (bn - n, bkw - kw, bsources & ~sources))
            at = up
        return saved

    def improve(self):
        """Put branches where they cost the least, until nothing gets cheaper."""
        for _ in range(MAX_PASSES):
            moved = False
            for v in self._branches():
                raise_if_cancelled()
                if v in self.parent:
                    moved |= self._move(v)
            if not moved:
                break
        return self

    def _move(self, v) -> bool:
        load = self.behind[v]
        inside, pipes, at, way_behind = self._branch(v)
        saving = self._saving(v, pipes, at)
        before = dict(self.parent), dict(self.behind)
        self._add(at, load, -1)
        for w in inside | {w for w, *_ in pipes}:
            del self.parent[w]
        # a branch with a source has its own way to it: the limit is checked once it is back
        limit, way_behind = (math.inf, 0.0) if load[2] else (self.way_limit, way_behind)
        hit = self._link(v, load, 0.0, limit, way_behind, inside - {v}, saving - TOLERANCE)
        if hit and hit[2] < saving - TOLERANCE:
            self._attach(hit[1], load)
            for w in inside:
                if w != v:
                    self.parent[w] = before[0][w]
                self.behind[w] = before[1][w]
            if not load[2] or self.longest_way() <= self.way_limit + TOLERANCE:
                return True
        self.parent, self.behind = before
        return False

    def leave_out(self):
        """economic: leave out branches that earn less than they cost.

        While the sources lack power, the branch that costs the least profit
        per kW goes first, also a profitable one.
        """
        p = self.p
        margin = p.ocfg.heat_price - max(p.prices)
        while True:
            raise_if_cancelled()
            now, best = self.result(), None
            short = now["missing_kw"] > 0
            for v in self._branches():
                if self.behind[v][2]:
                    continue
                inside, pipes, at, _ = self._branch(v)
                gone = inside & self.served
                if gone == self.served:
                    continue
                # the exact profit is only worked out where the saving comes near the margin
                saving = self._saving(v, pipes, at) + p.rest_annuity * self.behind[v][1]
                if not short and saving < 0.5 * margin * sum(p.heat[n] for n in gone):
                    continue
                before = dict(self.parent), dict(self.behind), self.served
                self._cut(v, inside, pipes, at, gone)
                then = self.result()
                self.parent, self.behind = before[:2]
                self._serve(before[2])
                gain = then["profit"] - now["profit"]
                value = gain / max(now["missing_kw"] - then["missing_kw"], TOLERANCE) if short else gain
                if (short or gain > TOLERANCE) and (best is None or value > best[0]):
                    best = value, (v, inside, pipes, at, gone)
            if best is None:
                break
            self._cut(*best[1])
            self.loads = {n: load for n, load in self.loads.items() if n in self.served or load[2]}
        return self

    def _cut(self, v, inside, pipes, at, gone):
        self._add(at, self.behind[v], -1)
        for w in inside | {w for w, *_ in pipes}:
            del self.parent[w]
        self._serve(self.served - gone)

    # -- output

    def net(self, crs) -> gpd.GeoDataFrame:
        """The sized net, one row per pipe; buildings and power are those behind the pipe, seen from the cheapest source."""
        p, rows = self.p, []
        ht, lt = p.config.supply_temperature, p.config.return_temperature
        for v, (_, c) in self.parent.items():
            n, kw, _ = load = self.behind[v]
            power, pipe = self.dispatch.pipe_power(*load), p.pipe_info.iloc[self._pipe(c, load)]
            flow = calculate_volumeflow(power, ht, lt)
            for a, b in p.chains[c].edges:
                edge = p.G.edges[a, b]
                dn, velocity, loss, loss_extra = calculate_velocity_loss(flow, ht, lt, edge[cols.LENGTH], pipe)
                rows.append({
                    cols.TYPE: edge[cols.TYPE],
                    cols.LENGTH: edge[cols.LENGTH],
                    cols.THERMAL_POWER: kw,
                    cols.N_BUILDINGS: n,
                    cols.GLF: calculate_glf(n),
                    cols.THERMAL_POWER_GLF: power,
                    cols.VOLUME_FLOW: flow,
                    cols.NOMINAL_DIAMETER: dn,
                    cols.VELOCITY: velocity,
                    cols.HEAT_LOSS: loss,
                    cols.HEAT_LOSS_EXTRA_INSULATION: loss_extra,
                    "geometry": LineString([a, b]),
                })
        return gpd.GeoDataFrame(rows, crs=crs)


def _best_tree(p, served) -> _Tree:
    """The cheapest tree for ``served``: grown with every weight, the best ones improved."""
    grown = {}
    for weight in WEIGHTS:
        for sources_first in (True, False):
            tree = _Tree(p, served).grow(weight, sources_first)
            grown.setdefault(frozenset(c for _, c in tree.parent.values()), tree)
    best = sorted(grown.values(), key=_Tree.cost)[:IMPROVED_TREES]
    return min((tree.improve() for tree in best), key=_Tree.cost)


def _power_too_low(missing_kw) -> NetworkBackendError:
    return NetworkBackendError(f"The heat sources lack {missing_kw:.0f} kW for the buildings and the heat losses.",
                               code=SOURCE_POWER_TOO_LOW)


def _forced(p) -> _Tree:
    missing = Dispatch(p.powers, *map(sum, zip(*p.demand.values()))).peak - sum(p.powers)
    if missing > 0:  # already without heat losses
        raise _power_too_low(missing)
    tree = _best_tree(p, set(p.demand))
    if (missing := tree.result()["missing_kw"]) > 0:
        raise _power_too_low(missing)
    return tree


def _economic(p) -> _Tree:
    # every set of buildings gets one quick tree, the two most profitable ones the full search;
    # all buildings get it too: economic must not end up below forced
    quick = [_Tree(p, served).grow(0.2, True).leave_out() for served in _profitable_sets(p)]
    quick.sort(key=lambda tree: tree.result()["profit"], reverse=True)
    searched = dict.fromkeys([*(frozenset(tree.served) for tree in quick[:2]), frozenset(p.demand)])
    trees = [_best_tree(p, set(served)).leave_out().improve().leave_out() for served in searched]
    best = max(trees, key=lambda tree: (tree.result()["missing_kw"] <= 0, tree.result()["profit"]))
    result = best.result()
    if result["missing_kw"] > 0:
        raise _power_too_low(result["missing_kw"])
    if result["profit"] <= 0:
        raise NetworkBackendError("No connection is profitable with these heat sources.", code=EMPTY_NETWORK)
    return best


def _profitable_sets(p) -> list[set]:
    """Sets of buildings worth connecting: PCST trees that hold every source, for several loss shares and pipe prices; and all."""
    nodes = {p.sources[0]: 0}
    for ch in p.chains:
        for n in (ch.nodes[0], ch.nodes[-1]):
            nodes.setdefault(n, len(nodes))
    edges = np.array([[nodes[ch.nodes[0]], nodes[ch.nodes[-1]]] for ch in p.chains], dtype=np.int64)
    price = p.mean_price(sum(p.heat.values()))
    kw_cost = p.rest_annuity * calculate_glf(sum(n for n, _ in p.demand.values()))
    sets = {frozenset(p.demand)}
    for factor in (1.0, 1.3):  # €/m of the smallest street pipe and 30 % more: larger DN are not known yet
        costs = np.array([factor * row[2] for row in p.annuity])
        for share in LOSS_SHARES:
            prizes = np.zeros(len(nodes))
            for n, heat in p.heat.items():
                prizes[nodes[n]] = max((p.ocfg.heat_price - price * (1 + share)) * heat - kw_cost * p.demand[n][1], 0.0)
            for s in p.sources:
                prizes[nodes[s]] = 10 * costs.sum()  # more than every pipe together: always in the tree
            _, inside = run_pcst(edges, prizes, costs)
            sets.add(frozenset(n for n in p.demand if nodes[n] in inside))
    return [set(served) for served in sorted(sets, key=len) if served]
