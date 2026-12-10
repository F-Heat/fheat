"""Phase-0 backend: the original shortest-path (Dijkstra) network generation.

This is the historical fheat_core behaviour, moved verbatim out of
``steps/network.py`` so that the step itself only dispatches.
"""
from __future__ import annotations

import networkx as nx

from fheat_core import columns as cols
from fheat_core.algorithms.geometry import (
    add_centroids,
    closest_points_to_streets,
    insert_connection_points,
)
from fheat_core.algorithms.network import (
    add_edge_lengths,
    build_street_graph,
    compute_network,
    connect_buildings_to_graph,
    connect_source_to_graph,
)
from fheat_core.cancel import raise_if_cancelled
from fheat_core.network.base import NetworkBackend
from fheat_core.resources import resolve_pipe_info


class DijkstraBackend(NetworkBackend):
    """Shortest path from the source to every building along the street graph."""

    name = "phase0"

    def build(self, buildings, streets, source, config, adapter, civil_layers=None):
        # civil_layers is not used: the topology stays length-based and the
        # step writes the civil works factors onto the finished net.
        pipe_info = resolve_pipe_info(adapter)
        G, buildings, source = self._graph(buildings, streets, source)
        buildings = self._mark_unreachable(G, buildings, source)
        connected = buildings[buildings[cols.CONNECT] == 1]
        return self._network(G, connected, source, pipe_info, civil_layers, config), buildings

    @staticmethod
    def _mark_unreachable(G, buildings, source):
        start = (source.geometry.iloc[0].x, source.geometry.iloc[0].y)
        reachable = nx.node_connected_component(G, start) if start in G else set()
        unreachable = [
            index for index, point in buildings[cols.CENTROID].items()
            if (point.x, point.y) not in reachable
        ]
        if not unreachable:
            return buildings
        buildings = buildings.copy()
        buildings.loc[unreachable, cols.CONNECT] = 0
        return buildings

    @staticmethod
    def _graph(buildings, streets, source):
        """``(G, buildings, source)``: the street graph with house and source connections.

        ``buildings`` and ``source`` come back with their centroid and connection point.
        """
        buildings = add_centroids(buildings)
        buildings = closest_points_to_streets(buildings, streets, centroid_col="centroid")

        source = source.copy()
        source[cols.CENTROID] = source.geometry
        source = closest_points_to_streets(source, streets, centroid_col=cols.CENTROID)

        streets = insert_connection_points(streets, buildings)
        streets = insert_connection_points(streets, source)
        raise_if_cancelled()

        G = build_street_graph(streets, buildings.crs)
        G = connect_buildings_to_graph(G, buildings)
        G = connect_source_to_graph(G, source)
        G = add_edge_lengths(G)
        raise_if_cancelled()
        return G, buildings, source

    def _network(self, G, buildings, source, pipe_info, civil_layers, config):
        """The sized net on the street graph ``G``; subclasses choose its routes."""
        return compute_network(
            G,
            buildings,
            source,
            pipe_info,
            power_att=cols.THERMAL_POWER,
            htemp=config.supply_temperature,
            ltemp=config.return_temperature,
            crs=buildings.crs,
        )
