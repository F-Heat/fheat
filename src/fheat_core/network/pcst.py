"""PCST: the prize-collecting Steiner tree heuristic (``network_mode`` "pcst").

pcst_fast picks a tree on fheat_solver's simplified street graph (same chains,
same building nodes) that collects the buildings' prizes for the pipes' costs;
a building is connected only when it pays for its way. No MILP solver.

* Prize of a building [€/a]: heat price · heat − source price · heat ·
  (1 + ``heat_loss_share``) − the source investment annuity · power · GLF of
  all buildings. The heat losses are an estimated share of the heat delivered.
* Cost of a chain [€/a]: one cost line over the pipe catalogue for the whole
  planning area, fitted from the smallest building's power to the power of
  all buildings times their GLF. Only its intercept (the costs at a power
  towards 0) is used, times the chain's length, civil works multiplier and
  the pipe annuity: the power a pipe carries is not known before the tree.

The tree is then sized as every F|Heat net and its real profit evaluated with
fheat_solver's rule (sized pipes, real heat losses).
"""
from __future__ import annotations

import dataclasses
import time

import numpy as np

from fheat_core import columns as cols
from fheat_core.algorithms.network import calculate_glf
from fheat_core.config import TopothermConfig
from fheat_core.network.base import EMPTY_NETWORK, SOLVER_UNAVAILABLE, NetworkBackendError
from fheat_core.network.fheat_solver import FheatSolverBackend


class PcstBackend(FheatSolverBackend):
    """Pipe network from a prize-collecting Steiner tree (pcst_fast)."""

    name = "pcst"

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        if config.topotherm is None:
            config = dataclasses.replace(config, topotherm=TopothermConfig())
        return super().build(buildings, streets, source, config, adapter, civil_layers)

    def _optimise(self, problem, G, tcfg):
        started = time.perf_counter()
        built, terminals = _tree(problem, tcfg.heat_loss_share)
        net, connected, profit = problem.evaluate(G, built, terminals)
        if not connected.any():
            raise NetworkBackendError("PCST built an empty network: no connection was profitable.",
                                      code=EMPTY_NETWORK)
        self.analysis.update(solver_seconds=time.perf_counter() - started, profit=profit)
        return net, connected, None


def _tree(problem, loss_share):
    """``(built chains, connected building nodes)`` of the PCST on ``problem``'s chains."""
    try:
        import pcst_fast
    except ImportError as exc:
        raise NetworkBackendError("The PCST method needs pcst_fast: pip install fheat[pcst].",
                                  code=SOLVER_UNAVAILABLE) from exc
    tcfg = problem.config.topotherm
    powers = [q for qs in problem.demand.values() for q in qs]
    # shortcut: house connections are priced on the street line too; their own DN range is not used
    intercept, _ = problem._cost_line(cols.EDGE_TYPE_STREET, min(powers), sum(powers) * calculate_glf(len(powers)))

    nodes = {problem.start: 0}
    for ch in problem.chains:
        for n in (ch.nodes[0], ch.nodes[-1]):
            nodes.setdefault(n, len(nodes))
    edges = np.array([[nodes[ch.nodes[0]], nodes[ch.nodes[-1]]] for ch in problem.chains], dtype=np.int64)
    costs = np.array([problem.ann_pipe * ch.cost_length * intercept for ch in problem.chains])

    heat = {}  # kWh/a per building node
    for c, q, flh in zip(problem.buildings[cols.CENTROID], problem.buildings[cols.THERMAL_POWER].astype(float),
                         problem.buildings[cols.FULL_LOAD_HOURS].astype(float)):
        heat[(c.x, c.y)] = heat.get((c.x, c.y), 0.0) + q * flh
    prizes = np.zeros(len(nodes))
    for n, qs in problem.demand.items():
        value = (tcfg.heat_price * heat[n] - tcfg.source_price * heat[n] * (1 + loss_share)
                 - problem.ann_source * problem.glf_source * sum(qs))
        prizes[nodes[n]] = max(value, 0.0)

    vertices, chosen = pcst_fast.pcst_fast(edges, prizes, costs, 0, 1, "strong", 0)
    if 0 not in vertices or len(set(chosen.tolist())) != len(chosen):
        # the manylinux wheels of pcst_fast 1.0.10 return garbage under numpy 2 (seen 2026-11-25, Python 3.12)
        raise NetworkBackendError(
            "pcst_fast returns an invalid tree; build it from source: "
            "pip install --no-binary pcst_fast --force-reinstall pcst_fast",
            code=SOLVER_UNAVAILABLE,
        )
    inside = {int(v) for v in vertices}
    return {int(c) for c in chosen}, {n for n in problem.demand if nodes[n] in inside}
