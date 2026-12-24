"""Local Fronius Solar API adapter."""

import requests

from core.inverter import InverterReading, numeric


class FroniusInverter:
    def __init__(self, host: str):
        self.base_url = f"http://{host}/solar_api/v1"

    def _data(self, endpoint):
        response = requests.get(f"{self.base_url}/{endpoint}", timeout=3)
        response.raise_for_status()
        return response.json()["Body"]["Data"]

    def read(self) -> InverterReading:
        """Fetch all available data without making Smart Meter data mandatory."""
        site = self._data("GetPowerFlowRealtimeData.fcgi")["Site"]
        # Fronius reports consumption as negative P_Load.
        load = numeric(site.get("P_Load"))
        soc = temperature = None
        try:
            storage = self._data("GetStorageRealtimeData.cgi")
            controller = next(iter(storage.values())).get("Controller", {})
            soc = numeric(controller.get("StateOfCharge_Relative"))
            temperature = numeric(controller.get("Temperature_Cell"))
        except (AttributeError, KeyError, StopIteration, TypeError, ValueError, requests.RequestException):
            pass

        return InverterReading(
            solar_w=numeric(site.get("P_PV")),
            load_w=-load if load is not None and load <= 0 else None,
            grid_w=numeric(site.get("P_Grid")),
            battery_w=numeric(site.get("P_Akku")),
            battery_soc_pct=soc,
            battery_temp_c=temperature,
            self_consumption_pct=numeric(site.get("rel_SelfConsumption")),
        )
