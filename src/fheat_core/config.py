from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from enum import Enum
from typing import ClassVar, Optional


class NetworkMode(str, Enum):
    """Which algorithm generates the pipe network in the NETWORK phase."""

    PHASE0 = "phase0"   # shortest path (Dijkstra) — historical default
    STEINER = "steiner"  # Steiner tree / shortest path trade-off (steiner_path_weight)
    PCST = "pcst"       # prize-collecting Steiner tree: only buildings worth their pipes (FHeatConfig.economics)
    EXPERT = "expert"   # topotherm single-time-step MILP


def annuity(rate: float, years: float) -> float:
    """Annuity factor [1/a] of an investment over ``years`` at interest ``rate``."""
    return 1 / years if rate == 0 else rate / (1 - (1 + rate) ** -years)


@dataclass
class EconomicsConfig:
    """Prices and annuity parameters of the economic network modes.

    Read by ``NetworkMode.PCST``, by topotherm (``NetworkMode.EXPERT``) and by
    the RESULTS step for the annual profit of every network.
    """

    heat_price: float = 120e-3      # €/kWh (revenue)
    source_price: float = 80e-3     # €/kWh (variable production cost)
    source_c_inv: float = 0.0       # €/kW  (source investment)
    source_c_irr: float = 0.08      # interest rate, sources
    source_lifetime: float = 40.0   # years
    pipes_c_irr: float = 0.08       # interest rate, piping
    pipes_lifetime: float = 40.0    # years

    def __post_init__(self) -> None:
        for name in ("heat_price", "source_price", "source_c_inv", "source_c_irr", "pipes_c_irr"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0.")
        for name in ("source_lifetime", "pipes_lifetime"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be > 0.")


@dataclass
class TopothermConfig:
    """Parameters for the expert mode (topotherm STS).

    Only relevant when ``FHeatConfig.network_mode == NetworkMode.EXPERT``.
    Supply/return temperature are NOT repeated here — they are taken from
    :class:`FHeatConfig` so there is exactly one source of truth.
    """

    # --- what to optimise -------------------------------------------------
    optimization_mode: str = "economic"   # "economic" | "forced"
    start_solution: str = "heuristic"     # "heuristic" | "none"
    """"heuristic": the net of the heuristic of the same mode ("forced": Steiner
    tree with steiner_path_weight 0, "economic": PCST) is evaluated with
    topotherm's model and handed to the solver as its first solution (upper
    bound). The start is passed to HiGHS and SCIP only."""

    # --- solver -----------------------------------------------------------
    solver: str = "scip_persistent"       # Pyomo name, e.g. "scip_persistent" | "highs" | "gurobi"
    mip_gap: float = 1e-4
    time_limit: int = 10_000
    threads: Optional[int] = None
    """Threads the solver may use; None keeps the solver's own default.
    Set it when several calculations share one machine."""

    # pipe capacities, costs and heat losses: F|Heat's pipe catalogue (topotherm_backend.pipe_regressions)

    # --- geometry preprocessing ------------------------------------------
    connection_buffer: Optional[float] = None
    """Deprecated and ignored. It merged nearby connection nodes, which pulled
    the house connections to a shared node at an angle; buildings are now
    always connected at right angles to the street."""

    # --- economics: FHeatConfig.economics; only the source's power bound is topotherm's own
    source_max_power: float = 1e6   # kW

    # --- escape hatch -----------------------------------------------------
    settings_yaml: Optional[str] = None
    """Path to a native topotherm ``config.yaml``. Loaded first; the fields
    above then override it. Use only for parameters not exposed here."""

    _ALLOWED_MODES: ClassVar[frozenset] = frozenset({"economic", "forced"})
    _ALLOWED_STARTS: ClassVar[frozenset] = frozenset({"none", "heuristic"})

    def __post_init__(self) -> None:
        if self.optimization_mode not in self._ALLOWED_MODES:
            raise ValueError(
                f"optimization_mode '{self.optimization_mode}' is not allowed. "
                f"Allowed values: {sorted(self._ALLOWED_MODES)}"
            )
        if self.start_solution not in self._ALLOWED_STARTS:
            raise ValueError(
                f"start_solution '{self.start_solution}' is not allowed. "
                f"Allowed values: {sorted(self._ALLOWED_STARTS)}"
            )
        if self.mip_gap < 0:
            raise ValueError("mip_gap must be >= 0.")
        if self.time_limit <= 0:
            raise ValueError("time_limit must be > 0.")
        if self.threads is not None and self.threads < 1:
            raise ValueError("threads must be >= 1 or None.")
        if self.connection_buffer is not None:
            warnings.warn(
                "TopothermConfig.connection_buffer is ignored: buildings are always "
                "connected at right angles to the street.",
                DeprecationWarning,
                stacklevel=3,
            )


@dataclass
class FHeatConfig:
    """Pipeline parameters.

    Contains only calculation parameters, NOT data-source parameters.
    Data-source-specific configuration (paths, column mappings, regional
    parameters such as municipality name) belongs in the adapter constructor.
    """

    # Network parameters
    supply_temperature: float = 80.0
    return_temperature: float = 50.0

    # Which algorithm builds the network
    network_mode: str = NetworkMode.PHASE0.value
    topotherm: Optional[TopothermConfig] = None
    # Prices of the economic modes (PCST, topotherm)
    economics: EconomicsConfig = field(default_factory=EconomicsConfig)
    # Steiner mode only: weight of the route from the source when a building
    # is attached. 0 = least total network (Steiner tree), 1 = every building
    # on its shortest route (as Phase 0); in between trades network length
    # against the larger pipes long routes need. None = try 0, 0.1, …, 1 and
    # keep the net with the lowest pipe costs.
    steiner_path_weight: Optional[float] = None

    # WLD / suitability polygons
    wld_threshold: float = 500.0
    buffer_distance: float = 50.0

    # Which heat demand of the buildings the pipeline uses, when the adapter
    # provides both: "dataset" (the value of the data source, for NRW the
    # LANUV RW_WW, as in the QGIS plugin) or "calculated" (floor area ×
    # specific demand of the age class, the data source value where none can
    # be calculated).
    heat_demand_basis: str = "dataset"

    # Share of the standardised pipe costs that is civil works (trench,
    # backfill, surface restoration). Only this share is multiplied by the
    # civil works factor of the road surface; 0 = the surface has no effect.
    civil_cost_share: float = 0.60

    # BDEW SLP parameters (German standard load profile)
    building_class: int = 3      # NRW default per BGW 2006
    wind_class: int = 1
    year: int = 2022

    # Outdoor temperatures of the load profile (RESULTS only), when the
    # adapter provides none: "example" (fixed example year, place and year
    # unknown) or "dwd" (measured DWD year ``year`` at the planning area,
    # needs the [dwd] extra and a finished year). A calculation parameter
    # like heat_demand_basis: the place comes from the state, not from the
    # adapter. With temperature_fallback a failed DWD request falls back to
    # the example year with a warning instead of stopping the step.
    temperature_source: str = "example"
    temperature_fallback: bool = True

    # Output
    output_dir: str = "./output"
    output_format: str = "gpkg"
    output_language: str = "de"  # "de" = German column labels, "raw" = canonical IDs
    # Result tables (summary, pipes per DN, buildings per load profile, load
    # profile): None = not written, "csv" = one file each, "xlsx" = one workbook
    # (needs the [excel] extra).
    table_format: Optional[str] = None
    # Load profile charts (hourly and sorted, normal and extra insulation):
    # None = not drawn, "png" / "svg" = one file each (needs the [plots]
    # extra). With table_format="xlsx" they are also embedded in the workbook.
    plot_format: Optional[str] = None

    _ALLOWED_FORMATS: ClassVar[frozenset] = frozenset({"gpkg", "fgb", "geojson", "gml"})
    _ALLOWED_LANGUAGES: ClassVar[frozenset] = frozenset({"de", "raw"})
    _ALLOWED_TABLE_FORMATS: ClassVar[frozenset] = frozenset({None, "csv", "xlsx"})
    _ALLOWED_PLOT_FORMATS: ClassVar[frozenset] = frozenset({None, "png", "svg"})
    _ALLOWED_HEAT_DEMAND_BASES: ClassVar[frozenset] = frozenset({"calculated", "dataset"})
    _ALLOWED_TEMPERATURE_SOURCES: ClassVar[frozenset] = frozenset({"example", "dwd"})

    def __post_init__(self) -> None:
        if self.supply_temperature <= self.return_temperature:
            raise ValueError(
                f"supply_temperature ({self.supply_temperature} °C) must be greater than "
                f"return_temperature ({self.return_temperature} °C)."
            )
        if self.output_format not in self._ALLOWED_FORMATS:
            raise ValueError(
                f"output_format '{self.output_format}' is not allowed. "
                f"Allowed formats: {sorted(self._ALLOWED_FORMATS)}"
            )
        if self.output_language not in self._ALLOWED_LANGUAGES:
            raise ValueError(
                f"output_language '{self.output_language}' is not allowed. "
                f"Allowed values: {sorted(self._ALLOWED_LANGUAGES)}"
            )
        if self.table_format not in self._ALLOWED_TABLE_FORMATS:
            raise ValueError(
                f"table_format '{self.table_format}' is not allowed. "
                "Allowed values: None, 'csv', 'xlsx'"
            )
        if self.plot_format not in self._ALLOWED_PLOT_FORMATS:
            raise ValueError(
                f"plot_format '{self.plot_format}' is not allowed. "
                "Allowed values: None, 'png', 'svg'"
            )
        if self.heat_demand_basis not in self._ALLOWED_HEAT_DEMAND_BASES:
            raise ValueError(
                f"heat_demand_basis '{self.heat_demand_basis}' is not allowed. "
                f"Allowed values: {sorted(self._ALLOWED_HEAT_DEMAND_BASES)}"
            )
        if self.temperature_source not in self._ALLOWED_TEMPERATURE_SOURCES:
            raise ValueError(
                f"temperature_source '{self.temperature_source}' is not allowed. "
                f"Allowed values: {sorted(self._ALLOWED_TEMPERATURE_SOURCES)}"
            )

        if not 0.0 <= self.civil_cost_share <= 1.0:
            raise ValueError(
                f"civil_cost_share ({self.civil_cost_share}) must be between 0 and 1."
            )
        if self.steiner_path_weight is not None and not 0.0 <= self.steiner_path_weight <= 1.0:
            raise ValueError(
                f"steiner_path_weight ({self.steiner_path_weight}) must be between 0 and 1."
            )

        allowed_modes = {m.value for m in NetworkMode}
        if self.network_mode not in allowed_modes:
            raise ValueError(
                f"network_mode '{self.network_mode}' is not allowed. "
                f"Allowed values: {sorted(allowed_modes)}"
            )
        if self.network_mode == NetworkMode.EXPERT.value and self.topotherm is None:
            self.topotherm = TopothermConfig()
