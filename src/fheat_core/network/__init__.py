"""Network-generation backends and their registry."""
from __future__ import annotations

from fheat_core.network.base import NetworkBackend, NetworkBackendError
from fheat_core.network.dijkstra import DijkstraBackend
from fheat_core.network.steiner import SteinerBackend

__all__ = ["NetworkBackend", "NetworkBackendError", "DijkstraBackend", "SteinerBackend", "get_backend"]


def get_backend(mode: str) -> NetworkBackend:
    """Return the backend for ``mode``.

    fheat_solver and PCST are imported lazily so that Phase 0 keeps working
    without Pyomo or pcst_fast installed.
    """
    if mode == DijkstraBackend.name:
        return DijkstraBackend()
    if mode == SteinerBackend.name:
        return SteinerBackend()
    if mode == "expert":
        from fheat_core.network.fheat_solver import FheatSolverBackend

        return FheatSolverBackend()
    if mode == "pcst":
        from fheat_core.network.pcst import PcstBackend

        return PcstBackend()
    if mode == "multi":
        from fheat_core.network.multi import MultiBackend

        return MultiBackend()
    raise ValueError(
        f"Unknown network_mode {mode!r}. Allowed: 'phase0', 'steiner', 'expert', 'pcst', 'multi'."
    )
