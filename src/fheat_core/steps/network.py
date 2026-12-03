"""Step NETWORK: dispatch to the configured network backend.

The step no longer contains an algorithm. It prepares the input frames
(filtering + CRS), hands them to the backend selected by
``config.network_mode``, validates the result against ``NetSchema``, writes
how far each house connection runs under other buildings, the civil works
factors and pipe costs onto the net (the same for every backend) and merges
a backend-decided connection status back into the full buildings frame.
"""
from __future__ import annotations

import logging
import time

from fheat_core import columns as cols
from fheat_core.algorithms.under_buildings import mark_length_under_buildings
from fheat_core.cancel import raise_if_cancelled
from fheat_core.errors import NO_BUILDINGS, PipelineInputError
from fheat_core.network import get_backend
from fheat_core.algorithms.network import calculate_glf, heat_loss_line
from fheat_core.config import NetworkMode
from fheat_core.network.base import EMPTY_NETWORK, NetworkBackendError
from fheat_core.network.costs import annotate_network_costs, annual_profit, civil_layers
from fheat_core.network.recalculate import size_net
from fheat_core.resources import resolve_pipe_info
from fheat_core.schemas import NetSchema
from fheat_core.selection import connected_mask
from fheat_core.state import Phase, PipelineState

logger = logging.getLogger(__name__)


def run(state: PipelineState, config, adapter) -> PipelineState:
    if state.source_gdf is None or state.source_gdf.empty:
        raise PipelineInputError(
            "The NETWORK step needs a heat source. Set PipelineState.source_gdf "
            "or let the adapter provide one (fetch_source)."
        )

    buildings_all = state.buildings_gdf
    # All routable streets are kept, also outside the planning area: the heat
    # source may lie outside and the route to it must follow the streets.
    streets = state.streets_gdf.copy()
    source = state.source_gdf.copy()

    # restrict to connectable routes and buildings with heat connection
    if cols.ROUTABLE in streets.columns:
        streets = streets[streets[cols.ROUTABLE] == 1]

    buildings = buildings_all[connected_mask(buildings_all, state.planning_area_gdf)].copy()
    if buildings.empty:
        raise PipelineInputError(
            "No building to connect: no building with connect == 1 lies in the planning area.",
            code=NO_BUILDINGS,
        )

    # CRS: source to buildings CRS
    if source.crs != buildings.crs:
        source = source.to_crs(buildings.crs)

    if state.landuse_gdf is None and state.osm_surface_gdf is None:
        # A state resumed from STATUS (as fheat-web does) has no layers yet.
        state.landuse_gdf = adapter.fetch_landuse()
        raise_if_cancelled()
        state.osm_surface_gdf = adapter.fetch_osm_surface()
    layers = civil_layers(state)
    raise_if_cancelled()

    backend = get_backend(config.network_mode)
    logger.info("NETWORK phase using backend '%s' for %d building(s)", backend.name, len(buildings))
    started = time.perf_counter()
    net_gdf, buildings_out = backend.build(
        buildings, streets, source, config, adapter, civil_layers=layers
    )
    seconds = time.perf_counter() - started
    raise_if_cancelled()
    state.time_limit_solution = backend.time_limit_solution
    state.network_analysis = {"seconds": seconds, **(backend.analysis or {})}

    NetSchema.validate(net_gdf)
    # every method's net is sized the same way: each pipe carries what flows behind it plus the heat losses
    pipe_info = resolve_pipe_info(adapter)
    net_gdf, _ = size_net(
        net_gdf, source.geometry.iloc[0], pipe_info, config.supply_temperature, config.return_temperature,
        heat_losses=heat_loss_line(pipe_info, config.supply_temperature, config.return_temperature),
    )
    net_gdf = mark_length_under_buildings(net_gdf, buildings, buildings_all)
    net_gdf = annotate_network_costs(net_gdf, layers, pipe_info, config.civil_cost_share)
    if _economic(config):
        _require_profit(net_gdf, buildings_out, config.economics)

    state.net_gdf = net_gdf
    state.buildings_gdf = _merge_connect(buildings_all, buildings_out)
    state.phase = Phase.NETWORK
    return state


def _economic(config) -> bool:
    """The backend connects only the buildings worth it (PCST, topotherm "economic")."""
    if config.network_mode == NetworkMode.PCST.value:
        return True
    return config.network_mode == NetworkMode.EXPERT.value and config.topotherm.optimization_mode == "economic"


def _require_profit(net_gdf, buildings, economics) -> None:
    """An economic net must earn something: the profit of the RESULTS step (:func:`annual_profit`) must be positive.

    Its backend chose the buildings with a simpler model; a net that does not
    pay off by the full rule is reported as empty (``EMPTY_NETWORK``), before
    the state changes. Without pipe costs there is no judgement.
    """
    if cols.PIPE_COST not in net_gdf.columns or net_gdf[cols.PIPE_COST].isna().any():
        return
    connected = buildings[buildings[cols.CONNECT] == 1] if cols.CONNECT in buildings.columns else buildings
    profit = annual_profit(
        economics,
        float(connected[cols.HEAT_DEMAND].sum()),
        float(net_gdf[cols.HEAT_LOSS].sum()),
        float(net_gdf[cols.PIPE_COST].sum()),
        float(net_gdf[cols.THERMAL_POWER].max()) * calculate_glf(len(connected)),
    )
    if profit <= 0:
        raise NetworkBackendError(
            f"No economic network: the best net found makes {profit:,.0f} €/a. Raise the heat price "
            "or lower the production price, the interest rates or the source investment.",
            code=EMPTY_NETWORK,
        )


def _merge_connect(buildings_all, buildings_out):
    """Write a backend-decided ``connect`` flag back onto the full frame.

    Only the ``connect`` column travels back — helper columns a backend may
    have added (centroid, connection_point) must not leak into the export.
    Buildings that were already excluded before the step keep ``connect = 0``.
    """
    if cols.CONNECT not in buildings_all.columns or cols.CONNECT not in buildings_out.columns:
        return buildings_all
    if buildings_out[cols.CONNECT].equals(
        buildings_all.loc[buildings_out.index, cols.CONNECT]
    ):
        return buildings_all  # unchanged (Phase 0) — keep the original object

    merged = buildings_all.copy()
    # Replace the whole column rather than setting a slice: the adapter's
    # ``connect`` may be int32, and an int64 slice assignment into it is a
    # dtype-incompatible setitem (a FutureWarning today, an error later).
    connect = merged[cols.CONNECT].astype("int64")
    connect.loc[buildings_out.index] = (
        buildings_out[cols.CONNECT].astype("int64").to_numpy()
    )
    merged[cols.CONNECT] = connect
    n_dropped = int(
        (buildings_all[cols.CONNECT] == 1).sum() - (merged[cols.CONNECT] == 1).sum()
    )
    if n_dropped:
        logger.info("Backend left %d building(s) unconnected; connect set to 0.", n_dropped)
    return merged
