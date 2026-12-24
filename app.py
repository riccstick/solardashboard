import os
import sqlite3
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

from dotenv.main import DotEnv
from flask import Flask

import night_charging
from core.devices import Device, DeviceContext
from core.energy import DailyEnergyTracker
from core.monitor import SolarMonitor
from core.tariff import EnergyTariff, NightSchedule
from dashboard import DashboardConfig
from dashboard.controls import LOOPBACK_HOSTS, local_controls_allowed, register_controls
from dashboard.views import register_views
from integrations.devices import CHARGERS, HEATING, VEHICLES, device_providers
from integrations.heating.viessmann_web import authorization_routes
from integrations.inverters import SimulatedInverter, create_inverter
from integrations.simulation import SimulationMonitor
from power_history import simulated_power_history
from site_time import site_timezone
from storage.database import EnergyDatabase


def load_settings() -> dict[str, str]:
    """Read the repository .env without changing the environment for other apps."""
    if os.environ.get("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}:
        return dict(os.environ)
    # Match load_dotenv's environment-first interpolation without updating os.environ.
    values = DotEnv(Path(__file__).with_name(".env"), override=False).dict()
    return {**{k: v for k, v in values.items() if v is not None}, **os.environ}


def dashboard_config(settings: Mapping[str, str], *, simulation: bool) -> DashboardConfig:
    providers = device_providers({} if simulation else settings)
    schedule = NightSchedule.from_settings(settings)
    preheat = (settings.get("POLESTAR_PREHEAT_ENABLED", "").strip().lower() or "true") in {
        "1", "true", "yes", "on",
    }
    # Only public UI settings belong here, never credentials or device identifiers.
    # A new runtime invalidates old tabs, even when only the target device changed.
    version = uuid4().hex
    return DashboardConfig(
        vehicle=providers["VEHICLE_PROVIDER"], charger=providers["CHARGER_PROVIDER"],
        heating=providers["HEATING_PROVIDER"], schedule=schedule, simulation=simulation,
        version=version, preheat_enabled=preheat,
    )


def read_history(reader, **kwargs):
    """Distinguish a failed history read from a successful empty result."""
    try:
        return reader(**kwargs)
    except sqlite3.Error:
        return None


@dataclass
class DashboardRuntime:
    """Resources owned by one Flask application."""

    config: DashboardConfig
    database: EnergyDatabase
    monitor: SolarMonitor | SimulationMonitor
    charger: Device | None = None
    vehicle: Device | None = None
    heat_pump: Device | None = None
    _cleanup: ExitStack = field(default_factory=ExitStack, init=False, repr=False)

    def close(self):
        """Stop the site's monitors once, when the server shuts down."""
        self._cleanup.close()

    def snapshot(self):
        site = self.config
        d = dict(self.monitor.snapshot())
        if not site.simulation:
            local = local_controls_allowed(simulation=site.simulation)
            d["heating"] = self.heating_readings()
            preheat_allowed = local and site.vehicle.preheat and site.preheat_enabled
            d["vehicle"] = {
                **(self.vehicle.snapshot() if self.vehicle else {"configured": False}),
                "preheat_allowed": preheat_allowed,
                "stop_preheat_allowed": preheat_allowed and site.vehicle.stop_preheat,
                "charge_limit_allowed": local and bool(site.vehicle.charge_limits),
            }
            d["charger"] = {
                **(self.charger.snapshot() if self.charger else {"configured": False}),
                "mode_allowed": local and bool(site.charger.modes),
            }
        # Keep the original API keys for existing dashboards and history clients.
        if site.heating is HEATING["viessmann"]:
            d["viessmann"] = d.get("heating")
        if site.vehicle is VEHICLES["polestar"]:
            d["polestar"] = d.get("vehicle")
        if site.charger is CHARGERS["wattpilot"]:
            d["wattpilot"] = d.get("charger")
        d["night_preview"] = (
            night_charging.preview(d, datetime.now(self.database.site_zone), schedule=site.schedule)
            if site.charger.night_preview else None
        )
        return d

    def power_rows(self):
        if self.config.simulation:
            return simulated_power_history(self.database.site_zone)
        return read_history(self.database.power_history)

    def heating_hours(self):
        source = self.monitor if self.config.simulation else self.database
        return read_history(source.viessmann_hourly_history, count=169)

    def heating_readings(self):
        if self.config.simulation:
            return self.monitor.snapshot()["heating"]
        return self.heat_pump.snapshot() if self.heat_pump else {"configured": False}


def _start_runtime(settings: Mapping[str, str], instance_dir: Path, cleanup: ExitStack) -> DashboardRuntime:
    inverter = create_inverter(settings)
    site = dashboard_config(settings, simulation=isinstance(inverter, SimulatedInverter))
    if site.simulation:
        path = settings.get("SIMULATION_DATABASE_PATH", instance_dir / "simulation.db")
    else:
        path = settings.get("DATABASE_PATH", instance_dir / "solar_dashboard.db")
    database = EnergyDatabase(
        Path(path), site_zone=site_timezone(settings.get("SITE_TIMEZONE")),
        legacy_wattpilot_zone=site_timezone(settings.get("WATTPILOT_LEGACY_TIMEZONE")),
        tariff=EnergyTariff.from_settings(settings),
    )
    if site.simulation:
        monitor = SimulationMonitor(inverter, database.site_zone, database.tariff.currency)
        return DashboardRuntime(site, database, monitor)

    tracker = DailyEnergyTracker(database, instance_dir / "daily_energy.json")
    track_session = partial(night_charging.track_session, schedule=site.schedule)
    context = DeviceContext(
        settings, database, instance_dir,
        on_charger_sample=track_session if site.charger.night_preview else None,
    )

    def start_device(provider):
        device = provider.start(context)
        close = getattr(device, "close", None)
        if close is not None:
            cleanup.callback(close)
        return device

    charger = start_device(site.charger)
    vehicle = start_device(site.vehicle)
    heat_pump = start_device(site.heating)
    monitor = SolarMonitor(
        tracker, inverter=inverter, schedule=site.schedule,
        charger=charger if site.charger.night_preview else None,
    )
    cleanup.callback(monitor.close)
    return DashboardRuntime(site, database, monitor, charger=charger, vehicle=vehicle, heat_pump=heat_pump)


def create_app(
    settings: Mapping[str, str] | None = None, *, instance_path: str | Path | None = None,
) -> Flask:
    """Create one dashboard. Explicit settings replace both .env and process settings."""
    app = Flask(__name__, instance_path=str(Path(instance_path).resolve()) if instance_path else None)
    with ExitStack() as startup:
        runtime = _start_runtime(
            load_settings() if settings is None else dict(settings), Path(app.instance_path), startup,
        )
        app.extensions["solar_dashboard"] = runtime
        _register_routes(app, runtime)
        runtime._cleanup = startup.pop_all()
    return app


def _register_routes(app: Flask, runtime: DashboardRuntime):
    register_controls(
        app, config=lambda: runtime.config, get_vehicle=lambda: runtime.vehicle,
        get_charger=lambda: runtime.charger,
        legacy_vehicle=VEHICLES["polestar"], legacy_charger=CHARGERS["wattpilot"],
    )
    if runtime.config.heating is HEATING["viessmann"]:
        app.register_blueprint(authorization_routes(
            lambda: None if runtime.config.simulation else runtime.heat_pump,
        ))
    register_views(
        app, config=lambda: runtime.config, snapshot=runtime.snapshot, power_rows=runtime.power_rows,
        heating_hours=runtime.heating_hours, heating_readings=runtime.heating_readings,
        read_daily=lambda: read_history(runtime.database.daily_history),
        read_charging=lambda: read_history(runtime.database.charging_history),
    )


def main():
    settings = load_settings()
    host = settings.get("HOST", "127.0.0.1")
    port = int(settings.get("PORT", "8000"))
    app = create_app(settings)
    # External WSGI servers do not establish this local-only trust boundary.
    app.config["LOCAL_CONTROLS_LOOPBACK_BIND"] = host in LOOPBACK_HOSTS
    try:
        app.run(host=host, port=port, debug=True, use_reloader=False, load_dotenv=False)
    finally:
        app.extensions["solar_dashboard"].close()


if __name__ == "__main__":
    main()
