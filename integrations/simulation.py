"""Companion device and history fixtures for the simulated inverter."""

from datetime import UTC, datetime

from integrations.heating.viessmann import next_hot_water_window
from integrations.inverters.simulation import SimulatedInverter
from site_time import hourly_bounds


class SimulationMonitor:
    """Generate a repeating set of realistic live dashboard scenarios."""

    def __init__(self, inverter: SimulatedInverter, site_zone, currency_symbol):
        self.inverter = inverter
        self.site_zone = site_zone
        self.currency_symbol = currency_symbol

    @staticmethod
    def _period(used, exported, imported, solar, direct):
        self_sufficiency = 100 * (1 - imported / used) if used else None
        solar_local = max(0, solar - exported)
        self_consumption = 100 * solar_local / solar if solar else None
        return {
            "energy_used_kwh": used,
            "energy_exported_kwh": exported,
            "energy_imported_kwh": imported,
            "solar_generated_kwh": solar,
            "direct_solar_kwh": direct,
            "self_sufficiency_pct": round(self_sufficiency, 1) if self_sufficiency is not None else None,
            "self_consumption_pct": round(self_consumption, 1) if self_consumption is not None else None,
            "estimated_value": 0,
        }

    def viessmann_hourly_history(self, count=24):
        hours = []
        for start, _ in hourly_bounds(datetime.now(UTC), count, self.site_zone):
            hour = start.astimezone(self.site_zone)
            solar = max(0, 4.0 - abs(hour.hour - 13) * 0.6)
            compressor_active = 8 if hour.hour in (5, 6, 11, 12, 18, 19) else 2
            hot_water_active = 6 if hour.hour in (6, 12) else 0
            imported = 1.8 if hour.hour == 6 else max(0, 0.8 - solar)
            charged = 5.2 if hour.hour in (6, 17) else None
            hours.append({
                "hour": hour.isoformat(), "solar_kwh": round(solar, 2),
                "exported_kwh": round(max(0, solar - 2.1), 2), "solar_buckets": 12,
                "imported_kwh": round(imported, 2), "charged_kwh": charged,
                "average_power_w": round(compressor_active / 12 * 2400),
                "power_samples": 12,
                "compressor_samples": 12, "compressor_active_samples": compressor_active,
                "hot_water_samples": 12, "hot_water_active_samples": hot_water_active,
                "space_heating_samples": 12,
                "space_heating_active_samples": max(0, compressor_active - hot_water_active),
            })
        return hours

    def snapshot(self):
        reading = self.inverter.read()
        phase, car = reading.phase, reading.car_w
        heat_pump_power = 800 if phase < 16 else 1800 if phase < 32 else 900 if phase < 56 else 0
        charging = car > 0
        charge_progress = max(0, min(1, (phase - 32) / 24)) if charging else 0
        car_soc = 61 + 7 * charge_progress
        return {
            **reading.as_snapshot(),
            "simulation": True,
            "simulation_scenario": reading.scenario,
            "currency_symbol": self.currency_symbol,
            "rolling_24h": self._period(18.4, 9.2, 4.1, 26.8, 12.7),
            "rolling_7d": self._period(126.7, 58.3, 31.2, 181.5, 86.0),
            "rolling_30d": self._period(524.1, 211.6, 166.2, 735.0, 354.8),
            "charger": {
                "configured": True,
                "connected": True,
                "name": "Simulated Wattpilot",
                "status": "Charging" if charging else "Ready",
                "mode": "Eco",
                "power_w": car,
                "energy_today_kwh": round(4.2 + charge_progress * 3.1, 2),
                "energy_7d_kwh": 47.8,
                "session_energy_kwh": round(charge_progress * 3.1, 2),
            },
            "vehicle": {
                "configured": True,
                "connected": True,
                "soc": round(car_soc),
                "charge_limit": 80,
                "range_km": round(285 + charge_progress * 34),
                "charging_status": "Charging" if charging else "Idle",
                "updated_at": datetime.now().isoformat(),
                "vin_suffix": "2022",
            },
            "heating": {
                "configured": True,
                "connected": True,
                "authorization_required": False,
                "message": "Simulated",
                "model": "Simulated heat pump",
                "updated_at": datetime.now(UTC).isoformat(),
                "outside_temp_c": 8.4,
                "hot_water_temp_c": 47.2,
                "hot_water_target_c": 50.0,
                "hot_water_next_window": next_hot_water_window(
                    {day: [{"start": "12:00", "end": "14:00"}]
                     for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")},
                    datetime.now(UTC), self.site_zone,
                ),
                "compressor_starts": 1843,
                "compressor_hours": 3167.5,
                "supply_temp_c": 33.1,
                "room_temp_c": 21.0,
                "heating_mode": "dhwAndHeating",
                "compressor_active": heat_pump_power > 0,
                "hot_water_charging": phase < 16,
                "power_w": heat_pump_power,
                "energy_today_kwh": 4.6,
                "heating_today_kwh": 3.1,
                "hot_water_today_kwh": 1.5,
                "compressor_heating_week_kwh": 15.4,
                "compressor_hot_water_week_kwh": 8.2,
            },
        }
