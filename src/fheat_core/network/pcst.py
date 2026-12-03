"""PCST backend: a prize-collecting Steiner tree connects only the buildings worth their pipes.

Same street graph and pipe sizing as Phase 0. pcst_fast (Goemans–Williamson,
strong pruning) picks the tree from the source that maximises the prizes of
the buildings it reaches minus the costs of its edges, both per year
(``FHeatConfig.economics``):

    prize of a building = (heat price − source price) · heat demand
                          − source investment · source annuity · power · GLF
    cost of an edge     = (pipe annuity · €/m of its DN · civil works multiplier
                           + source price · heat loss of its DN per metre) · length

GLF is the simultaneity factor of all buildings, as F|Heat sizes the source
with it. The DN of an edge is only known once the net is sized. The first
tree prices every edge with the cheapest pipe it may use (house connections:
any, routes: from ``MAIN_PIPE_START``); every further tree prices the edges of
the previous net with their sized DN, until a tree repeats or ``MAX_ROUNDS``
is reached (or ``max_seconds``, as topotherm's start). The net with the
highest profit (prizes minus pipe annuity and the production of its losses)
wins. Buildings it leaves out get ``connect = 0``. The same values as
topotherm's model (:func:`~fheat_core.network.topotherm_backend.pipe_regressions`)
and the profit of the RESULTS step, only per DN instead of fitted lines.
"""
from __future__ import annotations

import logging
import time

import numpy as np
import pandas as pd

from fheat_core import columns as cols
from fheat_core.algorithms.network import MAIN_PIPE_START, calculate_glf, calculate_velocity_loss
from fheat_core.cancel import raise_if_cancelled
from fheat_core.config import annuity
from fheat_core.network.base import EMPTY_NETWORK, NO_PIPE_COSTS, PCST_UNAVAILABLE, NetworkBackendError
from fheat_core.network.costs import COST_HOUSE_CONNECTION, COST_MAIN, _unit_costs
from fheat_core.network.dijkstra import DijkstraBackend
from fheat_core.network.steiner import civil_multipliers

logger = logging.getLogger(__name__)

#: trees at most, each priced with the DN of the previous net
MAX_ROUNDS = 10
#: €/a — pcst_fast never returns on an edge that costs almost nothing (an edge
#: of 3e-9 €/a, a street piece of a fraction of a millimetre, seen 2026-12-02)
MIN_EDGE_COST = 1e-3


def _endpoints(net) -> set:
    return {point for line in net.geometry for point in (line.coords[0], line.coords[-1])}


class PcstBackend(DijkstraBackend):
    """Tree over the source and the buildings whose revenue pays for their pipes."""

    name = "pcst"

    def __init__(self, max_seconds: float | None = None):
        #: no further tree after this time; the first one is always built
        self.max_seconds = max_seconds

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        net, buildings = super().build(buildings, streets, source, config, adapter, civil_layers)
        if net.empty:  # the source is not on the street graph: keep the selection, as Phase 0
            return net, buildings
        reached = _endpoints(net)
        buildings[cols.CONNECT] = [int((c.x, c.y) in reached) for c in buildings[cols.CENTROID]]
        return net, buildings

    def _network(self, G, buildings, source, pipe_info, civil_layers, config):
        start = (source.geometry.iloc[0].x, source.geometry.iloc[0].y)
        if start not in G:
            return super()._network(G, buildings, source, pipe_info, civil_layers, config)  # empty, as Phase 0
        try:
            import pcst_fast
        except ImportError as exc:
            raise NetworkBackendError(
                "The PCST mode requires pcst_fast: pip install --no-binary pcst_fast pcst_fast",
                code=PCST_UNAVAILABLE,
            ) from exc
        if pipe_info is None or not {COST_MAIN, COST_HOUSE_CONNECTION} <= set(pipe_info.columns):
            raise NetworkBackendError(
                f"The PCST mode needs pipe costs: the pipe catalogue lacks {COST_MAIN} or {COST_HOUSE_CONNECTION}.",
                code=NO_PIPE_COSTS,
            )
        e = config.economics

        nodes = list(G)
        index = {node: i for i, node in enumerate(nodes)}
        edges = list(G.edges(data=True))
        pairs = np.array([[index[u], index[v]] for u, v, _ in edges], dtype=np.int64)
        length = np.array([data[cols.LENGTH] for *_, data in edges], dtype=float)
        is_house = np.array([data.get(cols.TYPE) == cols.EDGE_TYPE_HOUSE_CONNECTION for *_, data in edges])
        m = civil_multipliers(edges, buildings.crs, civil_layers, config.civil_cost_share)
        edge_of = {}
        for k, (u, v, _) in enumerate(edges):
            edge_of[u, v] = edge_of[v, u] = k

        # missing values count as 0: such a building only connects on the way
        demand = pd.to_numeric(buildings[cols.HEAT_DEMAND], errors="coerce").fillna(0.0).to_numpy()  # kWh/a
        power = pd.to_numeric(buildings[cols.THERMAL_POWER], errors="coerce").fillna(0.0).to_numpy()  # kW
        value = (
            (e.heat_price - e.source_price) * demand
            - e.source_c_inv * annuity(e.source_c_irr, e.source_lifetime) * power * calculate_glf(len(buildings))
        )
        prizes = np.zeros(len(nodes))
        for centroid, v in zip(buildings[cols.CENTROID], value):
            if (centroid.x, centroid.y) in index:
                prizes[index[centroid.x, centroid.y]] += max(v, 0.0)

        house_pipe = _cheapest(pipe_info, COST_HOUSE_CONNECTION, 0)
        route_pipe = _cheapest(pipe_info, COST_MAIN, MAIN_PIPE_START)
        unit = np.where(is_house, float(house_pipe[COST_HOUSE_CONNECTION]), float(route_pipe[COST_MAIN]))
        # heat loss [kWh/(m·a)] of the pipe, as F|Heat computes it
        loss_m = np.where(
            is_house,
            calculate_velocity_loss(0.0, config.supply_temperature, config.return_temperature, 1.0, house_pipe)[2],
            calculate_velocity_loss(0.0, config.supply_temperature, config.return_temperature, 1.0, route_pipe)[2],
        )
        pipe_annuity = annuity(e.pipes_c_irr, e.pipes_lifetime)
        best_profit, best_net, seen = 0.0, None, set()
        started = time.perf_counter()
        for _ in range(MAX_ROUNDS):
            raise_if_cancelled()
            if seen and self.max_seconds is not None and time.perf_counter() - started > self.max_seconds:
                break
            costs = (pipe_annuity * unit * m + e.source_price * loss_m) * length
            tree = _pcst_tree(pcst_fast, pairs, prizes, costs, index[start])
            if tree in seen:
                break
            seen.add(tree)
            if not tree:
                continue
            net = super()._network(
                G.edge_subgraph([edges[k][:2] for k in tree]), buildings, source, pipe_info, civil_layers, config
            )
            k = np.array([edge_of[line.coords[0], line.coords[-1]] for line in net.geometry])
            sized = _unit_costs(net, pipe_info).to_numpy(dtype=float)
            # a DN without costs in the catalogue keeps its last estimate
            unit[k] = np.where(np.isnan(sized), unit[k], sized)
            net_loss = net[cols.HEAT_LOSS].to_numpy(dtype=float)
            loss_m[k] = np.divide(net_loss, length[k], out=loss_m[k], where=length[k] > 0)
            invest = float(np.sum(unit[k] * length[k] * m[k]))
            profit = (
                sum(prizes[index[p]] for p in _endpoints(net))
                - pipe_annuity * invest
                - e.source_price * float(np.sum(net_loss))
            )
            if best_net is None or profit > best_profit:
                best_profit, best_net = profit, net
        if best_net is None:
            raise NetworkBackendError(
                "The PCST connects no building: none is worth its pipes. Raise the heat price "
                "or lower the source price.",
                code=EMPTY_NETWORK,
            )
        logger.info("PCST: %d tree(s), best profit %.0f €/a", len(seen), best_profit)
        return best_net


def _cheapest(pipe_info, column: str, first: int):
    """The catalogue row from ``first`` on with the lowest ``column``."""
    rows = pipe_info.iloc[first:]
    return rows.loc[pd.to_numeric(rows[column], errors="coerce").idxmin()]


def _pcst_tree(pcst_fast, pairs, prizes, costs, root) -> frozenset:
    """Indices of the edges of the PCST rooted at ``root``."""
    vertices, chosen = pcst_fast.pcst_fast(pairs, prizes, np.maximum(costs, MIN_EDGE_COST), root, 1, "strong", 0)
    if root not in vertices or len(set(chosen.tolist())) != len(chosen):
        # the manylinux wheels of pcst_fast 1.0.10 return garbage under numpy 2 (seen 2026-11-25, Python 3.12)
        raise NetworkBackendError(
            "pcst_fast returns an invalid tree; build it from source: "
            "pip install --no-binary pcst_fast --force-reinstall pcst_fast",
            code=PCST_UNAVAILABLE,
        )
    return frozenset(chosen.tolist())
