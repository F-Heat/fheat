"""Network analysis: GLF, volumeflow, pipe sizing, shortest-path network."""
from __future__ import annotations

import numpy as np
import geopandas as gpd
import networkx as nx
import pandas as pd
from shapely.geometry import LineString, Point

from fheat_core import columns as cols


def calculate_glf(n: int) -> float:
    a, b, c, d = 0.4497, 0.5512, 53.8483, 1.7627
    return a + (b / (1 + pow(n / c, d)))


def calculate_volumeflow(kw_glf: float, htemp: float, ltemp: float) -> float:
    t = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    d = [0.99984, 0.9997, 0.99821, 0.99565, 0.99222, 0.98803, 0.9832, 0.97778, 0.97182, 0.96535, 0.9584]
    c = [4.2176, 4.1921, 4.1818, 4.1784, 4.1785, 4.1806, 4.1843, 4.1895, 4.1963, 4.205, 4.2159]
    density = np.interp(htemp, t, d)
    cp = np.interp(htemp, t, c)
    return kw_glf / (density * cp * (htemp - ltemp))


def calculate_diameter_velocity_loss(
    volumeflow: float,
    htemp: float,
    ltemp: float,
    length: float,
    pipe_info: pd.DataFrame,
    edge_type: str,
) -> tuple[float, float, float, float]:
    return calculate_velocity_loss(volumeflow, htemp, ltemp, length, pipe_info.iloc[pipe_index(volumeflow, pipe_info, edge_type)])


#: row of the pipe catalogue from which route pipes start; house connections may use every row
MAIN_PIPE_START = 2


def pipe_index(volumeflow: float, pipe_info: pd.DataFrame, edge_type: str) -> int:
    """Row of the smallest pipe in ``pipe_info`` that carries ``volumeflow``.

    House connections may use every pipe, other edges start at the third one.
    Beyond the largest pipe it is the largest.
    """
    start_index = 0 if edge_type == cols.EDGE_TYPE_HOUSE_CONNECTION else MAIN_PIPE_START
    idx = pipe_info["max_volumeFlow"][start_index:].searchsorted(volumeflow, side="right") + start_index
    return int(min(idx, len(pipe_info) - 1))


def heat_loss_line(pipe_info: pd.DataFrame, htemp: float, ltemp: float) -> dict:
    """Heat loss of a pipe per metre [kW/m] as a line over its largest power P [kW]: ``a·P + b``.

    Fitted to the route pipes of the catalogue (from ``MAIN_PIPE_START``): P
    from ``max_volumeFlow``, the loss from the U-value as
    :func:`calculate_velocity_loss` computes it. A pipe then carries what flows
    behind it plus ``(a·P_in + b)·length``; every network method sizes its net
    with it, topotherm also optimises with it.
    """
    pipes = pipe_info.iloc[MAIN_PIPE_START:]
    power = pipes["max_volumeFlow"].to_numpy(float) / calculate_volumeflow(1.0, htemp, ltemp)
    loss = np.array([calculate_velocity_loss(0.0, htemp, ltemp, 1.0, pipe)[2] / 8760 for _, pipe in pipes.iterrows()])
    return fit_line(power, loss)


def fit_line(x, y) -> dict:
    """Least-squares line ``y ≈ a·x + b`` with its coefficient of determination ``r2``."""
    a, b = np.polyfit(x, y, 1)
    r2 = 1 - np.sum((y - (a * x + b)) ** 2) / np.sum((y - np.mean(y)) ** 2)
    return {"a": float(a), "b": float(b), "r2": float(r2)}


def calculate_velocity_loss(
    volumeflow: float,
    htemp: float,
    ltemp: float,
    length: float,
    pipe: pd.Series,
) -> tuple[float, float, float, float]:
    """DN, velocity and heat losses of an edge in the pipe ``pipe`` (a row of the pipe catalogue)."""
    r = pipe["di"] / 2
    velocity = volumeflow * 1000 / (np.pi * pow(r, 2))
    mtemp = (htemp + ltemp) / 2
    K = mtemp - 10
    loss = 8760 * 2 * (pipe["U-Value"] * K * length) / 1000
    loss_extra = 8760 * 2 * (pipe["U-Value_extra_insulation"] * K * length) / 1000
    return pipe["DN"], velocity, loss, loss_extra


#: Pieces of one street whose ends are closer than this [m] are joined (float
#: noise in the data); larger gaps have no street and stay open.
PIECE_GAP_TOLERANCE = 0.01


def build_street_graph(streets_gdf: gpd.GeoDataFrame, crs) -> nx.Graph:
    G = nx.Graph()
    for _, row in streets_gdf.iterrows():
        line = row["geometry"]
        pieces = list(line.geoms) if line.geom_type == "MultiLineString" else [line]
        prev_end = None
        for piece in pieces:
            coords = list(piece.coords)
            for i in range(len(coords)):
                G.add_node(coords[i])
                if i > 0:
                    G.add_edge(coords[i - 1], coords[i], **{cols.TYPE: cols.EDGE_TYPE_STREET})
            if (
                prev_end is not None
                and prev_end != coords[0]
                and Point(prev_end).distance(Point(coords[0])) < PIECE_GAP_TOLERANCE
            ):
                G.add_edge(prev_end, coords[0], **{cols.TYPE: cols.EDGE_TYPE_STREET})
            prev_end = coords[-1]
    return G


def connect_buildings_to_graph(G: nx.Graph, buildings_gdf: gpd.GeoDataFrame) -> nx.Graph:
    for _, row in buildings_gdf.iterrows():
        centroid = row[cols.CENTROID]
        cp = row.get(cols.CONNECTION_POINT)
        if cp is not None and not (hasattr(cp, "__class__") and cp.__class__.__name__ == "float"):
            G.add_edge(centroid.coords[0], (cp.x, cp.y), **{cols.TYPE: cols.EDGE_TYPE_HOUSE_CONNECTION})
    return G


def connect_source_to_graph(G: nx.Graph, source_gdf: gpd.GeoDataFrame) -> nx.Graph:
    for _, row in source_gdf.iterrows():
        src = row["geometry"]
        cp = row.get(cols.CONNECTION_POINT)
        if cp is not None and not (hasattr(cp, "__class__") and cp.__class__.__name__ == "float"):
            G.add_edge(src.coords[0], (cp.x, cp.y), **{cols.TYPE: "Quellenanschluss"})
    return G


def add_edge_lengths(G: nx.Graph) -> nx.Graph:
    for u, v in G.edges():
        G.edges[u, v][cols.LENGTH] = LineString([u, v]).length
    return G


def compute_network(
    G: nx.Graph,
    buildings_gdf: gpd.GeoDataFrame,
    source_gdf: gpd.GeoDataFrame,
    pipe_info: pd.DataFrame,
    power_att: str,
    htemp: float,
    ltemp: float,
    crs,
) -> gpd.GeoDataFrame:
    """Union of the shortest paths from the source to every building.

    One Dijkstra search from the source serves all buildings: much faster on
    large towns than one search per building, and among equally short routes
    it always picks the same one, so the net is a tree without loops.
    """
    net = nx.Graph()
    start = (source_gdf["geometry"].iloc[0].x, source_gdf["geometry"].iloc[0].y)
    paths = nx.single_source_dijkstra_path(G, start, weight=cols.LENGTH) if start in G else {}

    for _, row in buildings_gdf.iterrows():
        end = (row[cols.CENTROID].x, row[cols.CENTROID].y)
        power = row[power_att]
        path = paths.get(end)
        if path is None:  # building not reachable from the source
            continue
        for i in range(len(path) - 1):
            u, v = path[i], path[i + 1]
            net.add_edge(u, v, **G.edges[u, v])
            _update(net, u, v, power, cols.THERMAL_POWER)
            _update(net, u, v, 1, cols.N_BUILDINGS)

    # add GLF, diameter, velocity, loss attributes (canonical column names)
    for u, v, data in net.edges(data=True):
        n = data.get(cols.N_BUILDINGS, 1)
        p = data.get(cols.THERMAL_POWER, 0.0)
        length = data.get(cols.LENGTH, 0.0)
        edge_type = data.get(cols.TYPE, cols.EDGE_TYPE_STREET)
        glf = calculate_glf(n)
        p_glf = p * glf
        vf = calculate_volumeflow(p_glf, htemp, ltemp)
        dn, vel, loss, loss_extra = calculate_diameter_velocity_loss(vf, htemp, ltemp, length, pipe_info, edge_type)
        data.update({
            cols.GLF: glf,
            cols.THERMAL_POWER_GLF: p_glf,
            cols.VOLUME_FLOW: vf,
            cols.NOMINAL_DIAMETER: dn,
            cols.VELOCITY: vel,
            cols.HEAT_LOSS: loss,
            cols.HEAT_LOSS_EXTRA_INSULATION: loss_extra,
        })

    geometries, attrs = [], {}
    for u, v, data in net.edges(data=True):
        geometries.append(LineString([u, v]))
        for k, val in data.items():
            attrs.setdefault(k, []).append(val)

    return gpd.GeoDataFrame(attrs, geometry=geometries, crs=crs)


def _update(G: nx.Graph, u, v, val, name: str) -> None:
    if name in G.edges[u, v]:
        G.edges[u, v][name] += val
    else:
        G.edges[u, v][name] = val
