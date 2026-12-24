"""Built-in device providers. Resolve all choices before starting any monitors."""

from core.devices import DeviceContext, Provider, select_provider


def _wattpilot(context: DeviceContext):
    from .chargers.wattpilot import WattpilotMonitor

    return WattpilotMonitor(
        context.settings.get("WATTPILOT_IP"), context.settings.get("WATTPILOT_PASSWORD"),
        context.database, site_zone=context.database.site_zone,
        on_sample=context.on_charger_sample,
    )


def _polestar(context: DeviceContext):
    from .vehicles.polestar import PolestarMonitor

    return PolestarMonitor(
        context.settings.get("POLESTAR_EMAIL"), context.settings.get("POLESTAR_PASSWORD"),
        context.settings.get("POLESTAR_VIN"), sample_recorder=context.database.record_battery_sample,
    )


def _viessmann(context: DeviceContext):
    from .heating.viessmann import ViessmannMonitor

    return ViessmannMonitor(
        context.settings.get("VIESSMANN_CLIENT_ID"), context.settings.get("VIESSMANN_REDIRECT_URI"),
        context.instance_dir / "viessmann_tokens.json",
        sample_recorder=context.database.record_viessmann_sample, site_zone=context.database.site_zone,
    )


def _disabled(context):
    return None


CHARGERS = {
    "wattpilot": Provider("Wattpilot", _wattpilot, modes=("Eco", "Standard"), night_preview=True),
    "none": Provider("Charger", _disabled),
}
VEHICLES = {
    "polestar": Provider(
        "Polestar", _polestar, charge_limits=(50, 60, 70, 80, 90, 100), preheat=True, stop_preheat=True,
        limit_hint="Charge limit: selecting a limit switches the car to Custom charging.",
        verification_hint="Sign in at polestar.com and complete verification. The dashboard retries hourly.",
    ),
    "none": Provider("Vehicle", _disabled),
}
HEATING = {
    "viessmann": Provider("Viessmann", _viessmann, connect_path="/viessmann/connect"),
    "none": Provider("Heating", _disabled),
}
DEVICE_PROVIDERS = {
    "CHARGER_PROVIDER": (CHARGERS, "wattpilot"),
    "VEHICLE_PROVIDER": (VEHICLES, "polestar"),
    "HEATING_PROVIDER": (HEATING, "viessmann"),
}


def device_providers(settings):
    return {
        key: registry[select_provider(registry, key, settings.get(key), default)]
        for key, (registry, default) in DEVICE_PROVIDERS.items()
    }
