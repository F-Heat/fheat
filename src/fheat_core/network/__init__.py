"""Network-generation backends and their registry."""
from __future__ import annotations

from fheat_core.network.base import NetworkBackend, NetworkBackendError
from fheat_core.network.dijkstra import DijkstraBackend
from fheat_core.network.steiner import SteinerBackend

__all__ = ["NetworkBackend", "NetworkBackendError", "DijkstraBackend", "SteinerBackend", "get_backend"]


def get_backend(mode: str) -> NetworkBackend:
    """Return the backend for ``mode``.

    fheat_solver is imported lazily so that Phase 0 keeps working without
    Pyomo installed.
    """
    if mode == DijkstraBackend.name:
        return DijkstraBackend()
    if mode == SteinerBackend.name:
        return SteinerBackend()
    if mode == "expert":
        from fheat_core.network.fheat_solver import FheatSolverBackend

        return FheatSolverBackend()
    raise ValueError(
        f"Unknown network_mode {mode!r}. Allowed: 'phase0', 'steiner', 'expert'."
    )
