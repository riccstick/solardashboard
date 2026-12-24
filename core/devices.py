"""Device roles used by the dashboard. Controls are opt-in per provider."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Protocol


class Device(Protocol):
    def snapshot(self) -> dict:
        """Return cached configured/connected flags and readings without doing network I/O."""
        ...


class DeviceHistory(Protocol):
    """Existing SQLite storage hooks available to integrations."""

    site_zone: tzinfo

    def record_battery_sample(self, now: datetime, *, car_soc: float) -> None: ...
    def record_viessmann_sample(self, snapshot: dict, now: datetime) -> None: ...
    def record_charging(self, snapshot: dict, now: datetime) -> None: ...
    def add_wattpilot_energy(self, energy_wh: float, now: datetime) -> None: ...
    def wattpilot_energy_summary(self) -> dict: ...


@dataclass(frozen=True)
class DeviceContext:
    settings: Mapping[str, str]
    database: DeviceHistory
    instance_dir: Path
    on_charger_sample: Callable[[dict, dict, datetime], None] | None = None


@dataclass(frozen=True)
class Provider:
    label: str
    start: Callable[[DeviceContext], Device | None]
    charge_limits: tuple[int, ...] = ()
    limit_hint: str = "Charge limit"
    preheat: bool = False
    verification_hint: str = "Complete verification in the vehicle app."
    connect_path: str = ""
    modes: tuple[str, ...] = ()
    night_preview: bool = False
    stop_preheat: bool = False


def select_provider(registry, key, name, default):
    name = (name or "").strip().lower() or default
    if name not in registry:
        raise ValueError(f"Unknown {key} {name!r}. Expected one of: {', '.join(registry)}.")
    return name
