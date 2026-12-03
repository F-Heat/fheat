"""Start solution for topotherm: the net of the heuristic of the same mode.

"forced" starts with the Steiner tree (``steiner_path_weight`` 0), "economic"
with the PCST; both run on F|Heat's street graph. Their pipes are matched to
topotherm's candidate edges by position: a candidate edge counts as built when
its start, middle and end lie within ``MATCH_TOLERANCE`` of the net (so a short
house connection next to a pipe does not count). Directed away from the source
they become topotherm's ``lambda_``
(see :mod:`fheat_core.network.topotherm_backend`).
"""
from __future__ import annotations

from collections import deque
from dataclasses import replace

import numpy as np
import shapely

from fheat_core.network.pcst import PcstBackend
from fheat_core.network.steiner import SteinerBackend

#: m — the two graphs split the streets at slightly different points
MATCH_TOLERANCE = 1.0
#: share of topotherm's time limit the PCST may take for its further trees
PCST_TIME_SHARE = 0.25


def heuristic_net(buildings, streets, source, config, adapter, civil_layers):
    """Net of the heuristic of ``config.topotherm.optimization_mode``."""
    if config.topotherm.optimization_mode == "forced":
        return SteinerBackend().build(
            buildings, streets, source, replace(config, steiner_path_weight=0.0), adapter, civil_layers
        )[0]
    pcst = PcstBackend(max_seconds=PCST_TIME_SHARE * config.topotherm.time_limit)
    return pcst.build(buildings, streets, source, config, adapter, civil_layers)[0]


def candidate_lambda(net, gdf_edges, mat):
    """``(lambda_ij, lambda_ji)`` of the candidate edges ``net`` covers, or None when it covers none.

    Only edges reachable from a source are kept, each once, so the result is a
    tree directed away from the sources. ``gdf_edges`` is aligned with ``mat``.
    """
    a_i = np.asarray(mat["a_i"])
    n_nodes, n_edges = a_i.shape
    start = np.argmax(a_i == 1, axis=0)
    end = np.argmax(a_i == -1, axis=0)
    lines = gdf_edges.geometry.to_numpy()
    # a spatial index over the net: a buffered union of a town's net took minutes (19,146 pipes, 2026-12-02)
    tree = shapely.STRtree(net.geometry.to_numpy())
    on_net = shapely.length(lines) > 0
    for share in (0.0, 0.5, 1.0):
        points = shapely.line_interpolate_point(lines, share, normalized=True)
        near = np.zeros(len(lines), dtype=bool)
        near[tree.query(points, predicate="dwithin", distance=MATCH_TOLERANCE)[0]] = True
        on_net &= near
    covered = np.flatnonzero(on_net)

    neighbours: dict[int, list[tuple[int, int]]] = {}
    for k in covered:
        neighbours.setdefault(int(start[k]), []).append((int(end[k]), int(k)))
        neighbours.setdefault(int(end[k]), []).append((int(start[k]), int(k)))
    sources = np.flatnonzero(np.asarray(mat["a_p"]).any(axis=1)).tolist()
    lam_ij, lam_ji = np.zeros(n_edges), np.zeros(n_edges)
    seen, queue = set(sources), deque(sources)
    while queue:
        u = queue.popleft()
        for v, k in neighbours.get(u, ()):
            if v in seen:
                continue
            seen.add(v)
            queue.append(v)
            (lam_ij if start[k] == u else lam_ji)[k] = 1
    if not lam_ij.any() and not lam_ji.any():
        return None
    return lam_ij, lam_ji
