"""Contract for network-generation backends.

A backend turns the prepared input frames (buildings, streets, source) into a
NetSchema-compliant ``net_gdf``. Which backend runs is decided by
``FHeatConfig.network_mode`` — the step itself contains no algorithm.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional, Tuple

import geopandas as gpd


class NetworkBackend(ABC):
    """Strategy interface for the NETWORK phase."""

    #: registry key, must match a NetworkMode value
    name: str = ""

    #: set by ``build`` when the solver stopped at its time limit and the net is
    #: its best solution so far: ``{"gap": relative gap to the best bound, or None}``
    time_limit_solution: Optional[dict] = None

    #: analysis values ``build`` adds to the step's network generation time
    #: (see ``PipelineState.network_analysis``); None for none
    analysis: Optional[dict] = None

    @abstractmethod
    def build(
        self,
        buildings: gpd.GeoDataFrame,
        streets: gpd.GeoDataFrame,
        source: gpd.GeoDataFrame,
        config,
        adapter,
        civil_layers: Optional[list] = None,
    ) -> Tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
        """Return ``(net_gdf, buildings)``.

        ``net_gdf`` must satisfy :data:`fheat_core.schemas.NetSchema`.
        ``buildings`` is returned so a backend that decides which buildings are
        connected (fheat_solver's ``economic`` mode) can write ``connect`` back.
        Backends that do not change it return it unchanged.

        ``civil_layers`` are the civil works layers (land use, road surface;
        entries may be None). A backend that optimises costs may weigh its
        candidate routes with them and write ``civil_cost_factor`` (and
        ``road_surface``) onto the net; the step adds the factors and pipe
        costs for every backend that does not.
        """
        ...


# Codes of NetworkBackendError: stable identifiers an application can turn
# into its own message (the exception text is meant for developers).
EMPTY_NETWORK = "empty_network"                  # no building connected: none profitable or none reachable
TIME_LIMIT = "time_limit"                        # solver reached its time limit before the optimum
NO_OPTIMAL_SOLUTION = "no_optimal_solution"      # solver ended without an optimal solution
NO_ROUTABLE_STREETS = "no_routable_streets"      # no street may carry a pipe
SOLVER_UNAVAILABLE = "solver_unavailable"        # MILP solver not installed
SOURCE_POWER_TOO_LOW = "source_power_too_low"    # the heat sources together cannot supply the buildings
SOURCES_NOT_CONNECTED = "sources_not_connected"  # no street connects a heat source to the others


class NetworkBackendError(RuntimeError):
    """Raised when a backend cannot produce a network.

    ``code`` is one of the constants above, or None for an unexpected failure.
    """

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code
