"""Several heat sources feeding one common net: who delivers what, and what a pipe has to carry.

The sources run in the order of their heat price: the cheapest delivers first,
the next one only what is missing. One source may have no power: it covers the
rest, runs last and gets the power the others lack. A pipe splits the net (a tree) into two
sides, each with n buildings, P kW and some of the sources. At the load level
x (0 … 1) all sources together deliver x · Q with Q = P_all · GLF(n_all); a
side needs x · P · GLF(n) and gets what its own sources deliver at that level.
The pipe carries the rest: its design power is the largest rest over every
load level and both sides. Behind a pipe without a source that is P · GLF(n),
the rule of every F|Heat net.
"""
from __future__ import annotations

from functools import lru_cache

import geopandas as gpd
import numpy as np
import pandas as pd

from fheat_core import columns as cols
from fheat_core.algorithms.network import calculate_glf

glf = lru_cache(maxsize=None)(calculate_glf)


def by_price(sources: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """``sources`` in the order they run: by price, the one covering the rest last; equal prices keep their order."""
    return sources.iloc[run_order(sources)].reset_index(drop=True)


def run_order(sources: gpd.GeoDataFrame) -> np.ndarray:
    """Positions of ``sources`` in the order they run."""
    return np.lexsort((sources[cols.SOURCE_PRICE].astype(float), sources[cols.SOURCE_POWER].isna()))


def source_powers(sources: gpd.GeoDataFrame) -> list[float]:
    """Power [kW] of every source; infinite for the one covering the rest."""
    return sources[cols.SOURCE_POWER].astype(float).fillna(np.inf).tolist()


def fill_rest(powers, needed: float) -> list[float]:
    """``powers`` with what the others lack of ``needed`` [kW] for the source covering the rest."""
    rest = max(needed - sum(p for p in powers if np.isfinite(p)), 0.0)
    return [p if np.isfinite(p) else rest for p in powers]


class Dispatch:
    """Sources of ``powers`` [kW], in the order they run, for ``n`` buildings of together ``power`` [kW].

    A set of sources is a bit mask: bit i is source i.
    """

    def __init__(self, powers, n: int, power: float):
        self.n, self.power = n, power
        self.peak = power * glf(n)
        self.all = (1 << len(powers)) - 1
        # the rests are linear between the levels at which a source reaches its power
        levels = [level / self.peak for level in np.cumsum(powers) if level < self.peak] + [1.0]
        self._levels = []  # (level, kW of every source)
        for x in levels:
            left, delivered = x * self.peak, []
            for p in powers:
                delivered.append(min(left, p))
                left -= delivered[-1]
            self._levels.append((x, delivered))
        self._of_set = {}  # set of sources -> (level, kW they deliver)

    def _delivered(self, sources: int) -> list:
        if sources not in self._of_set:
            self._of_set[sources] = [
                (x, sum(kw for i, kw in enumerate(delivered) if sources >> i & 1)) for x, delivered in self._levels
            ]
        return self._of_set[sources]

    def pipe_power(self, n: int, power: float, sources: int) -> float:
        """Design power [kW] of a pipe with ``n`` buildings of together ``power`` and ``sources`` behind it."""
        behind = power * glf(n)
        if not sources:
            return behind
        rest = max(x * behind - kw for x, kw in self._delivered(sources))
        if self.n > n:
            before = (self.power - power) * glf(self.n - n)
            rest = max(rest, max(x * before - kw for x, kw in self._delivered(self.all & ~sources)))
        return max(rest, 0.0)


def split_load(hourly: np.ndarray, powers) -> list[np.ndarray]:
    """What every source delivers of the hourly load [kW]; the last one takes what is left."""
    out, left = [], hourly
    for i, power in enumerate(powers):
        delivered = left if i == len(powers) - 1 else np.minimum(left, power)
        out.append(delivered)
        left = left - delivered
    return out


def validate_sources(sources: gpd.GeoDataFrame) -> None:
    """Raise ValueError unless every source has a power > 0, a price and an investment >= 0 and its own place.

    One source may have no power (NaN): it covers the rest.
    """
    missing = {cols.SOURCE_POWER, cols.SOURCE_PRICE, cols.SOURCE_INVESTMENT} - set(sources.columns)
    if missing:
        raise ValueError(f"The heat sources have no column {', '.join(sorted(missing))}.")
    if sources[cols.SOURCE_POWER].isna().sum() > 1:
        raise ValueError("Only one heat source can cover the rest (no power).")
    values = sources[[cols.SOURCE_POWER, cols.SOURCE_PRICE, cols.SOURCE_INVESTMENT]].apply(pd.to_numeric, errors="coerce")
    values.loc[sources[cols.SOURCE_POWER].isna(), cols.SOURCE_POWER] = 1.0  # worked out with the net
    if not np.isfinite(values.to_numpy(dtype=float)).all() or (values < 0).any(axis=None) or (values[cols.SOURCE_POWER] <= 0).any():
        raise ValueError("Every heat source needs a power > 0 and a price and an investment >= 0.")
    if sources.geometry.to_wkb().duplicated().any():
        raise ValueError("Two heat sources lie at the same place.")
