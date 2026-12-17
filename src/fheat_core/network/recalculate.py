"""A calculated net recalculated after a planner edited it.

An application may move, delete and restore pipes of a calculated net. This
module brings every value that follows from length and topology back in line
with the edited geometry, with the formulas of the network step:

* ``length`` from the geometry,
* buildings and power per edge from the paths source → house connection
  (as :func:`fheat_core.algorithms.network.compute_network`),
* GLF, volume flow, DN, velocity, heat losses and pipe costs.

A house connection is input: its ``thermal_power`` is the power of its
building and stays. Every other edge carries the sum of the house
connections behind it, for the nets of every backend; where several heat
sources feed the net, less what the sources behind it deliver
(:mod:`fheat_core.algorithms.dispatch`). A DN chosen by hand (``nominal_diameter_manual``) stays
while it carries the flow, else it is raised to the sized one. Pipes without
a connection to the source carry nothing and keep their DN.

Not done here: the civil works factor and ``length_under_buildings`` need
the civil works layers and the buildings; the application recalculates them
for the edited pipes (:func:`fheat_core.algorithms.civil_cost.civil_factors_for_lines`,
:func:`fheat_core.algorithms.under_buildings.mark_length_under_buildings`).
"""
from __future__ import annotations

import geopandas as gpd
import networkx as nx
import numpy as np
import pandas as pd
import shapely

from fheat_core import columns as cols
from fheat_core.algorithms.dispatch import Dispatch, by_price, source_powers
from fheat_core.algorithms.network import (
    calculate_glf,
    calculate_velocity_loss,
    calculate_volumeflow,
    pipe_index,
)
from fheat_core.algorithms.under_buildings import line_ends
from fheat_core.network.costs import annotate_network_costs

#: Distance [m] within which a pipe end that meets no other end joins the
#: nearest one: an edit in a web map moves an untouched end by millimetres
#: (projected → WGS84 → projected). Ends that meet exactly are never moved
#: apart or together: street vertices of a net can be millimetres apart.
NODE_TOLERANCE = 0.05
#: Distance [m] within which ends are the same point: the float noise of a
#: stored geometry (ends of a stored net may differ by nanometres).
SAME_POINT = 1e-6


def recalculate_net(
    net: gpd.GeoDataFrame,
    source,
    pipe_info: pd.DataFrame,
    supply_temperature: float,
    return_temperature: float,
    civil_cost_share: float,
) -> tuple[gpd.GeoDataFrame, dict]:
    """``net`` with length, flows, DN, losses and costs following its geometry.

    ``source`` is the heat source (a shapely point in the CRS of the net); the
    net starts at the pipe ends on it (``NODE_TOLERANCE``), without one every
    pipe is disconnected. For a net of ``network_mode`` "multi" it is the frame
    of its heat sources: the net starts at the cheapest one on a pipe end, and
    the sources connected to it feed it. Rows keep their order and index.
    The report counts the pipes without a connection to the source
    (``disconnected``) and the DN chosen by hand that had to be raised
    (``raised_manual``).
    """
    out = net.copy()
    report = {"disconnected": 0, "raised_manual": 0}
    if out.empty:
        return out, report

    lines = out.geometry.to_numpy(dtype=object)
    length = shapely.length(lines)
    powers = None
    if isinstance(source, gpd.GeoDataFrame):
        source = by_price(source)
        powers = source_powers(source)
    points = [source] if powers is None else list(source.geometry)
    a, b, at_source = _nodes(lines, points)
    root = next((node for node in at_source if node is not None), None)
    is_house = (out[cols.TYPE] == cols.EDGE_TYPE_HOUSE_CONNECTION).to_numpy()

    graph = nx.Graph()
    for row in np.argsort(length, kind="stable"):  # parallel pipes: the shorter one carries the flow
        if a[row] != b[row] and not graph.has_edge(a[row], b[row]):
            graph.add_edge(a[row], b[row], row=row, length=length[row])
    distance, paths = nx.single_source_dijkstra(graph, root, weight="length") if root in graph else ({}, {})

    n_buildings = np.zeros(len(out), dtype=int)
    power = np.zeros(len(out))
    stored_power = pd.to_numeric(out[cols.THERMAL_POWER], errors="coerce").fillna(0.0).to_numpy()
    connected = np.array([a[row] in distance for row in range(len(out))])
    for row in np.flatnonzero(is_house & connected):
        near = a[row] if distance[a[row]] <= distance.get(b[row], np.inf) else b[row]
        path = paths[near]
        for u, v in zip(path, path[1:]):
            edge = graph.edges[u, v]["row"]
            n_buildings[edge] += 1
            power[edge] += stored_power[row]
    n_buildings[is_house] = 1
    power[is_house] = stored_power[is_house]
    dispatch, sources = None, np.zeros(len(out), dtype=int)  # per pipe the sources behind it, as a bit mask
    if powers is not None:
        fed = [(node, kw) for node, kw in zip(at_source, powers) if node in distance]
        for i, (node, _) in enumerate(fed):
            for u, v in zip(paths[node], paths[node][1:]):
                sources[graph.edges[u, v]["row"]] |= 1 << i
        served = is_house & connected
        if fed and served.any():
            dispatch = Dispatch([kw for _, kw in fed], int(served.sum()), float(power[served].sum()))

    catalogue = list(pipe_info["DN"])
    manual = (
        out[cols.NOMINAL_DIAMETER_MANUAL].eq(True).to_numpy(copy=True)  # written below; read-only under copy-on-write
        if cols.NOMINAL_DIAMETER_MANUAL in out.columns else np.zeros(len(out), dtype=bool)
    )
    values, raised = [], []
    for row in range(len(out)):
        glf = calculate_glf(int(n_buildings[row]))
        power_glf = power[row] * glf if connected[row] else 0.0
        if dispatch and connected[row]:
            power_glf = dispatch.pipe_power(int(n_buildings[row]), float(power[row]), int(sources[row]))
        flow = calculate_volumeflow(power_glf, supply_temperature, return_temperature)
        dn = out[cols.NOMINAL_DIAMETER].iloc[row]
        current = catalogue.index(dn) if dn in catalogue else None
        if connected[row] or current is None:
            sized = pipe_index(flow, pipe_info, out[cols.TYPE].iloc[row])
            if connected[row] and manual[row] and current is not None and current < sized:
                raised.append(row)
                manual[row] = False
            if not (manual[row] and current is not None):
                current = sized
        _, velocity, loss, loss_extra = calculate_velocity_loss(
            flow, supply_temperature, return_temperature, float(length[row]), pipe_info.iloc[current]
        )
        values.append((glf, power_glf, flow, pipe_info["DN"].iloc[current], velocity, loss, loss_extra))

    report["disconnected"] = int((~connected).sum())
    report["raised_manual"] = len(raised)
    out[cols.LENGTH] = length
    out[cols.N_BUILDINGS] = n_buildings
    out[cols.THERMAL_POWER] = power
    for k, column in enumerate((
        cols.GLF, cols.THERMAL_POWER_GLF, cols.VOLUME_FLOW, cols.NOMINAL_DIAMETER,
        cols.VELOCITY, cols.HEAT_LOSS, cols.HEAT_LOSS_EXTRA_INSULATION,
    )):
        out[column] = [v[k] for v in values]
    if raised:  # only the raised pipes lose the mark; pipes without one stay without
        out.loc[out.index[raised], cols.NOMINAL_DIAMETER_MANUAL] = False
    return annotate_network_costs(out, None, pipe_info, civil_cost_share), report


def _nodes(lines, points) -> tuple[np.ndarray, np.ndarray, list[int | None]]:
    """Node of the first and last end of each line, and the node at every source point (None: no end there).

    Ends at the same point (``SAME_POINT``) are one node; an end that meets
    no other joins the nearest end within ``NODE_TOLERANCE``.
    """
    first, last = line_ends(lines)
    ends = np.concatenate([first, last])
    same = nx.Graph()
    same.add_nodes_from(range(len(ends)))
    same.add_edges_from(zip(*shapely.STRtree(ends).query(ends, predicate="dwithin", distance=SAME_POINT)))
    exact = np.empty(len(ends), dtype=int)
    for k, members in enumerate(nx.connected_components(same)):
        exact[list(members)] = k
    count = np.bincount(exact)
    joined = nx.Graph()
    joined.add_nodes_from(range(len(count)))
    alone = np.flatnonzero(count[exact] == 1)
    if len(alone):
        hit, other = shapely.STRtree(ends).query_nearest(
            ends[alone], max_distance=NODE_TOLERANCE, exclusive=True, all_matches=False
        )
        joined.add_edges_from(zip(exact[alone[hit]].tolist(), exact[other].tolist()))
    merged = np.empty(len(count), dtype=int)
    for k, members in enumerate(nx.connected_components(joined)):
        merged[list(members)] = k
    node = merged[exact]
    at_source = []
    for point in points:
        distance = shapely.distance(ends, point)
        nearest = int(np.argmin(distance))
        at_source.append(int(node[nearest]) if distance[nearest] <= NODE_TOLERANCE else None)
    return node[: len(lines)], node[len(lines):], at_source
