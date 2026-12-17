"""PCST: the prize-collecting Steiner tree heuristic (``network_mode`` "pcst").

pcst_fast picks a tree on fheat_solver's simplified street graph (same chains,
same building nodes) that collects the buildings' prizes for the pipes' costs;
a building is connected only when it pays for its way. No MILP solver.

* Prize of a building [€/a]: heat price · heat − source price · heat ·
  (1 + loss share) − the source investment annuity · power · GLF of all
  buildings. The loss share is the heat losses as a share of the heat delivered.
* Cost of a chain [€/a]: a price per metre times the chain's length, civil
  works multiplier and the pipe annuity; the power a pipe carries is not known
  before the tree. Three prices (``PRICES``), each searched on its own:
  1. every chain: the €/m of the pipe the catalogue picks for the smallest
     building's power (the smallest DN);
  2. every chain: the intercept b of one cost line over the planning area,
     fitted from the smallest building's power to the power of all buildings
     times their GLF;
  3. b for street pipes, the smallest DN for house connections.

Loss share search, for each price: a tree for every share of ``COARSE``, then
in steps of ``FINE_STEP`` up to ``FINE_SPAN`` around the share of the best one.
Every distinct tree is sized as every F|Heat net and its real profit evaluated
with fheat_solver's rule (sized pipes, real heat losses); the net with the
highest real profit of all prices is kept. Is that profit negative, PCST fails
with ``EMPTY_NETWORK``. The result does not depend on any start value.
"""
from __future__ import annotations

import dataclasses
import logging
import math
import time

import numpy as np

from fheat_core import columns as cols
from fheat_core.algorithms.network import calculate_glf
from fheat_core.config import OptimizationConfig
from fheat_core.cancel import raise_if_cancelled
from fheat_core.network.base import EMPTY_NETWORK, SOLVER_UNAVAILABLE, NetworkBackendError
from fheat_core.network.fheat_solver import FheatSolverBackend

logger = logging.getLogger(__name__)

COARSE = (0.05, 0.10, 0.15, 0.20, 0.25, 0.30)  # loss shares tried first
FINE_STEP, FINE_SPAN = 0.01, 0.04  # then around the best of them
PRICES = ("smallest DN", "intercept b", "intercept b, house connections smallest DN")  # €/m of a chain


class PcstBackend(FheatSolverBackend):
    """Pipe network from a prize-collecting Steiner tree (pcst_fast)."""

    name = "pcst"

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        if config.optimization is None:
            config = dataclasses.replace(config, optimization=OptimizationConfig())
        return super().build(buildings, streets, source, config, adapter, civil_layers)

    def _optimise(self, problem, G, ocfg):
        started = time.perf_counter()
        heat = _heat(problem)
        nets = {}  # built chains -> (net, connected, real profit, heat delivered, price, parts); sized once
        trees = 0

        def profit_at(share, price, per_m):
            nonlocal trees
            raise_if_cancelled()
            built, terminals = _tree(problem, share, heat, per_m)
            trees += 1
            key = frozenset(built)
            if key not in nets:
                net, connected, profit, parts = problem.evaluate(G, built, terminals)
                nets[key] = (net, connected, profit if connected.any() and not net.empty else -math.inf,
                             sum(heat[n] for n in terminals), price, parts)
                logger.info("PCST %s, loss share %.2f: %d buildings, profit %.0f €/a",
                            PRICES[price], share, int(connected.sum()), nets[key][2])
            return nets[key]

        steps = round(FINE_SPAN / FINE_STEP)
        for price, per_m in enumerate(_prices(problem)):
            coarse = {s: profit_at(s, price, per_m) for s in COARSE}
            best_share = max(coarse, key=lambda s: coarse[s][2])
            for k in range(-steps, steps + 1):
                if k:
                    profit_at(round(best_share + k * FINE_STEP, 2), price, per_m)
        net, connected, profit, delivered, price, parts = max(nets.values(), key=lambda r: r[2])
        if profit < 0:  # sized pipes and real losses cost more than the tree's prices: a tree may lose money
            raise NetworkBackendError("PCST found no profitable network: every tree loses money once sized.",
                                      code=EMPTY_NETWORK)
        self.analysis.update(
            iterations=trees, price=price + 1, solver_seconds=time.perf_counter() - started, profit=profit,
            heat_loss_share=float(net[cols.HEAT_LOSS].sum()) / delivered,  # measured, against this net's heat
            **parts,
        )
        return net, connected, None


def _heat(problem) -> dict:
    """Heat delivered [kWh/a] per building node."""
    heat = {}
    for c, q, flh in zip(problem.buildings[cols.CENTROID], problem.buildings[cols.THERMAL_POWER].astype(float),
                         problem.buildings[cols.FULL_LOAD_HOURS].astype(float)):
        heat[(c.x, c.y)] = heat.get((c.x, c.y), 0.0) + q * flh
    return heat


def _prices(problem) -> list[list[float]]:
    """€/m of every chain for each of ``PRICES``."""
    powers = [q for qs in problem.demand.values() for q in qs]
    smallest = problem._unit_cost(cols.EDGE_TYPE_STREET, min(powers))
    # shortcut: b comes from the street pipes' line, also for the other chains in price 2
    b, _ = problem._cost_line(cols.EDGE_TYPE_STREET, min(powers), sum(powers) * calculate_glf(len(powers)))
    house = [ch.kind == cols.EDGE_TYPE_HOUSE_CONNECTION for ch in problem.chains]
    return [[smallest] * len(house), [b] * len(house), [smallest if h else b for h in house]]


def run_pcst(edges, prizes, costs) -> tuple[set[int], set[int]]:
    """``(edges, vertices)`` of pcst_fast's tree rooted at vertex 0."""
    try:
        import pcst_fast
    except ImportError as exc:
        raise NetworkBackendError("The PCST method needs pcst_fast: pip install fheat[pcst].",
                                  code=SOLVER_UNAVAILABLE) from exc
    vertices, chosen = pcst_fast.pcst_fast(edges, prizes, costs, 0, 1, "strong", 0)
    if 0 not in vertices or len(set(chosen.tolist())) != len(chosen):
        # the manylinux wheels of pcst_fast 1.0.10 return garbage under numpy 2 (seen 2026-11-25, Python 3.12)
        raise NetworkBackendError(
            "pcst_fast returns an invalid tree; build it from source: "
            "pip install --no-binary pcst_fast --force-reinstall pcst_fast",
            code=SOLVER_UNAVAILABLE,
        )
    return {int(c) for c in chosen}, {int(v) for v in vertices}


def _tree(problem, loss_share, heat, per_m):
    """``(built chains, connected building nodes)`` of the PCST on ``problem``'s chains, priced ``per_m`` €/m."""
    ocfg = problem.config.optimization

    nodes = {problem.start: 0}
    for ch in problem.chains:
        for n in (ch.nodes[0], ch.nodes[-1]):
            nodes.setdefault(n, len(nodes))
    edges = np.array([[nodes[ch.nodes[0]], nodes[ch.nodes[-1]]] for ch in problem.chains], dtype=np.int64)
    costs = np.array([problem.ann_pipe * ch.cost_length * m for ch, m in zip(problem.chains, per_m)])

    prizes = np.zeros(len(nodes))
    for n, qs in problem.demand.items():
        value = (ocfg.heat_price * heat[n] - ocfg.source_price * heat[n] * (1 + loss_share)
                 - problem.ann_source * problem.glf_source * sum(qs))
        prizes[nodes[n]] = max(value, 0.0)

    chosen, inside = run_pcst(edges, prizes, costs)
    return chosen, {n for n in problem.demand if nodes[n] in inside}
