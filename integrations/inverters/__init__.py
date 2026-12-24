"""Select one built-in inverter without connecting to any hardware."""

from collections.abc import Mapping

from core.devices import select_provider
from core.inverter import Inverter

from .fronius import FroniusInverter
from .simulation import SimulatedInverter

LIVE_INVERTERS = {
    "fronius": lambda settings: FroniusInverter(settings.get("FRONIUS_IP", "192.168.1.142")),
}


def create_inverter(settings: Mapping[str, str]) -> Inverter:
    name = settings.get("INVERTER_PROVIDER", "").strip().lower() or "fronius"
    # The simulation launcher must never start live devices, even with a live .env.
    simulation = settings.get("SIMULATION_MODE", "").strip().lower() in {"1", "true", "yes", "on"}
    if simulation or name == "simulation":
        return SimulatedInverter()
    name = select_provider(LIVE_INVERTERS, "INVERTER_PROVIDER", name, "fronius")
    return LIVE_INVERTERS[name](settings)
