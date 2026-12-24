"""Shared inverter readings and the existing dashboard wire format."""

import math
from dataclasses import dataclass
from typing import Protocol


def numeric(value, default=None):
    """Return a finite number, accepting that devices may send null values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value) if math.isfinite(value) else default


@dataclass(frozen=True, kw_only=True)
class InverterReading:
    """Instantaneous site power in watts. None is unavailable, not measured zero.

    Production and consumption are positive. Load includes all consumers, including
    the car charger. Grid import and battery discharge are positive; export and
    battery charging are negative.
    """

    solar_w: float | None
    load_w: float | None = None
    grid_w: float | None = None
    battery_w: float | None = None
    battery_soc_pct: float | None = None
    battery_temp_c: float | None = None
    self_consumption_pct: float | None = None

    def as_snapshot(self) -> dict:
        """Preserve signed dashboard watts and flags for unavailable readings."""
        grid = self.grid_w or 0
        battery = self.battery_w or 0
        load = self.load_w
        if load is None and self.solar_w is not None and self.grid_w is not None and self.battery_w is not None:
            load = max(0, self.solar_w + self.battery_w + self.grid_w)
        return {
            "p_pv": round(self.solar_w) if self.solar_w is not None else None,
            "p_load": -round(load) if load is not None else None,
            "p_grid": round(grid),
            "p_batt": round(battery),
            "soc": round(self.battery_soc_pct, 1) if self.battery_soc_pct is not None else None,
            "temp": round(self.battery_temp_c, 1) if self.battery_temp_c is not None else None,
            "self_use": round(self.self_consumption_pct, 1) if self.self_consumption_pct is not None else None,
            "battery_power_available": self.battery_w is not None,
            "solar_available": self.solar_w is not None,
            "grid_available": self.grid_w is not None,
            "load_available": load is not None,
            "load_derived": self.load_w is None and load is not None,
            "storage_available": self.battery_soc_pct is not None,
        }


class Inverter(Protocol):
    def read(self) -> InverterReading:
        """Read one site sample. Raise on failure; omit unavailable optional data."""
        ...
