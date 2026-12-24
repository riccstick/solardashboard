"""Shared dashboard configuration for read-only pages and optional device controls."""

from dataclasses import dataclass

from core.devices import Provider
from core.tariff import NightSchedule


@dataclass(frozen=True)
class DashboardConfig:
    vehicle: Provider
    charger: Provider
    heating: Provider
    schedule: NightSchedule
    simulation: bool
    version: str
    preheat_enabled: bool = False
