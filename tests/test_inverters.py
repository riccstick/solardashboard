import unittest
from datetime import UTC
from unittest.mock import Mock, patch

import requests

from core.inverter import InverterReading
from integrations.inverters import FroniusInverter, SimulatedInverter, create_inverter
from integrations.simulation import SimulationMonitor


def response(data):
    result = Mock()
    result.json.return_value = {"Body": {"Data": data}}
    return result


class InverterTests(unittest.TestCase):
    def test_existing_settings_and_explicit_provider(self):
        for settings in ({"FRONIUS_IP": "solar.local"},
                         {"INVERTER_PROVIDER": " Fronius ", "FRONIUS_IP": "solar.local"}):
            provider = create_inverter(settings)
            self.assertIsInstance(provider, FroniusInverter)
            self.assertEqual(provider.base_url, "http://solar.local/solar_api/v1")
        with self.assertRaisesRegex(ValueError, "INVERTER_PROVIDER"):
            create_inverter({"INVERTER_PROVIDER": "unknown"})

    def test_simulation_override_never_contacts_inverter(self):
        with patch("requests.get") as get:
            for settings in ({"SIMULATION_MODE": "true", "INVERTER_PROVIDER": "fronius"},
                             {"INVERTER_PROVIDER": "simulation", "SIMULATION_MODE": "false"}):
                provider = create_inverter(settings)
                self.assertIsInstance(provider, SimulatedInverter)
                self.assertIsInstance(provider.read(), InverterReading)
            get.assert_not_called()

    def test_same_site_produces_identical_dashboard_fields(self):
        flow = response({"Site": {
            "P_PV": 5600, "P_Load": -1100, "P_Grid": -2100, "P_Akku": -2400,
            "rel_SelfConsumption": 78,
        }})
        storage = response({"0": {"Controller": {
            "StateOfCharge_Relative": 72, "Temperature_Cell": 24.6,
        }}})
        with patch("requests.get", side_effect=[flow, storage]):
            actual = FroniusInverter("solar.local").read()
        self.assertEqual(actual.load_w, 1100)
        simulated = SimulatedInverter(clock=lambda: 0).read()
        self.assertEqual(actual.as_snapshot(), simulated.as_snapshot())
        self.assertEqual(actual.as_snapshot()["p_load"], -1100)

    def test_missing_meter_keeps_battery_power_but_does_not_assume_isolation(self):
        flow = response({"Site": {
            "P_PV": 650.25, "P_Akku": 410.4, "P_Grid": float("nan"), "P_Load": None,
        }})
        with patch("requests.get", side_effect=[flow, requests.Timeout()]):
            snapshot = FroniusInverter("solar.local").read().as_snapshot()
        self.assertIsNone(snapshot["p_load"])
        self.assertFalse(snapshot["load_derived"])
        self.assertEqual(snapshot["p_batt"], 410)
        self.assertFalse(snapshot["grid_available"])
        self.assertFalse(snapshot["storage_available"])
        self.assertTrue(snapshot["battery_power_available"])
        self.assertIsNone(snapshot["soc"])

    def test_load_requires_measurement_or_complete_power_balance(self):
        for reading in (InverterReading(solar_w=4500),
                        InverterReading(solar_w=4500, grid_w=-1500),
                        InverterReading(solar_w=4500, battery_w=0)):
            self.assertIsNone(reading.as_snapshot()["p_load"])
            self.assertFalse(reading.as_snapshot()["load_available"])
        complete = InverterReading(solar_w=4500, grid_w=-1500, battery_w=-500).as_snapshot()
        self.assertEqual(complete["p_load"], -2500)
        self.assertTrue(complete["load_derived"])

    def test_missing_solar_prevents_derivation_but_keeps_measured_load(self):
        for raw_load, expected in ((None, None), (-800, -800)):
            site = {"P_Load": raw_load, "P_Grid": 300, "P_Akku": 0}
            with patch("requests.get", side_effect=[response({"Site": site}), response({})]):
                snapshot = FroniusInverter("solar.local").read().as_snapshot()
            self.assertIsNone(snapshot["p_pv"])
            self.assertFalse(snapshot["solar_available"])
            self.assertEqual(snapshot["p_load"], expected)
            self.assertFalse(snapshot["load_derived"])

    def test_unexpected_positive_fronius_load_is_not_flipped(self):
        for site, expected in (({"P_PV": 500, "P_Load": 150}, None),
                               ({"P_PV": 500, "P_Load": 150, "P_Grid": -100, "P_Akku": 0}, -400)):
            with patch("requests.get", side_effect=[response({"Site": site}), response({})]):
                reading = FroniusInverter("solar.local").read()
            self.assertIsNone(reading.load_w)
            self.assertEqual(reading.as_snapshot()["p_load"], expected)

    def test_zero_is_not_an_unavailable_measurement(self):
        zero = InverterReading(solar_w=0, grid_w=0, battery_w=0, battery_soc_pct=0, load_w=0)
        missing = InverterReading(solar_w=0)
        for flag in ("grid_available", "battery_power_available", "storage_available"):
            self.assertTrue(zero.as_snapshot()[flag])
            self.assertFalse(missing.as_snapshot()[flag])
        self.assertFalse(zero.as_snapshot()["load_derived"])
        self.assertIsNone(missing.as_snapshot()["soc"])

    def test_simulated_devices_and_flows_stay_in_sync_across_cycle(self):
        clock = Mock(return_value=0)
        monitor = SimulationMonitor(SimulatedInverter(clock), UTC, "€")
        for phase, grid, battery, load, car in (
            (0, -2100, -2400, 1100, 0), (16, 650, 1800, 3300, 0),
            (32, 2700, 1200, 8800, 7400), (56, -2850, -3000, 1350, 0),
            (68, None, 820, 820, 0), (80, -2100, -2400, 1100, 0),
        ):
            with self.subTest(phase=phase):
                clock.return_value = phase
                data = monitor.snapshot()
                self.assertTrue(data["simulation"])
                self.assertEqual(data["grid_available"], grid is not None)
                self.assertEqual(data["p_grid"], grid or 0)
                self.assertEqual(data["p_batt"], battery)
                self.assertEqual(data["p_load"], -load)
                self.assertEqual(data["charger"]["power_w"], car)
                self.assertEqual(data["vehicle"]["charging_status"], "Charging" if car else "Idle")
