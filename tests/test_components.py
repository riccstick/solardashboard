"""Use the dashboard and storage independently, without importing app.py."""

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from flask import Flask

from core.devices import Provider
from core.energy import DailyEnergyTracker
from core.inverter import InverterReading
from core.monitor import SolarMonitor
from core.tariff import NightSchedule
from dashboard import DashboardConfig
from dashboard.controls import register_controls
from dashboard.views import register_views
from storage.database import EnergyDatabase


class ComponentTests(unittest.TestCase):
    def test_monitor_runs_without_flask_and_recovers_after_a_failed_read(self):
        tracker = Mock()
        tracker.update.return_value = {}
        tracker.database.rolling_summaries.return_value = {}
        inverter = Mock()
        inverter.read.side_effect = [
            InverterReading(solar_w=1500, grid_w=-500, battery_w=0),
            TimeoutError("offline"),
            InverterReading(solar_w=0, grid_w=900, battery_w=0),
        ]
        monitor = SolarMonitor(tracker, inverter=inverter, start_thread=False)
        inverter.read.assert_not_called()
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["p_load"], -1000)
        monitor.poll_once()
        self.assertTrue(monitor.snapshot()["stale"])
        self.assertEqual(monitor.snapshot()["p_load"], -1000)
        tracker.pause.assert_called_once()
        monitor.poll_once()
        self.assertFalse(monitor.snapshot()["stale"])
        self.assertEqual(monitor.snapshot()["p_load"], -900)
        self.assertEqual(tracker.update.call_count, 2)

    def test_control_routes_only_resolve_devices_after_permissions_and_capability_checks(self):
        app = Flask(__name__)
        app.testing = True
        app.config["LOCAL_CONTROLS_LOOPBACK_BIND"] = True
        site = DashboardConfig(
            vehicle=Provider("Demo EV", Mock(), charge_limits=(65, 75)),
            charger=Provider("Demo charger", Mock(), modes=("Solar", "Fast")),
            heating=Provider("Demo heating", Mock()), schedule=NightSchedule(),
            simulation=False, version="site-2",
        )
        car, charger = Mock(), Mock()
        car.request_charge_limit.return_value = ("Limit accepted", 202)
        charger.request_mode.return_value = ("Mode confirmed", 200)
        get_vehicle, get_charger = Mock(return_value=car), Mock(return_value=charger)
        register_controls(app, config=lambda: site, get_vehicle=get_vehicle, get_charger=get_charger)
        headers = {"Origin": "http://localhost", "X-Dashboard-Config": "site-2"}
        with app.test_client() as client:
            for path, body, status in (
                ("/wattpilot/mode", {"mode": "Solar"}, 404),
                ("/polestar/charge-limit", {"level": 65}, 404),
                ("/charger/mode", {"mode": "Eco"}, 400),
                ("/vehicle/charge-limit", {"level": 70}, 400),
                ("/vehicle/preheat", {}, 403),
            ):
                self.assertEqual(client.post(path, headers=headers, json=body).status_code, status)
            outdated = {**headers, "X-Dashboard-Config": "site-1"}
            self.assertEqual(client.post("/charger/mode", headers=outdated, json={"mode": "Fast"}).status_code, 403)
            get_vehicle.assert_not_called()
            get_charger.assert_not_called()
            self.assertEqual(client.post("/charger/mode", headers=headers, json={"mode": "Solar"}).status_code, 200)
            self.assertEqual(client.post("/vehicle/charge-limit", headers=headers, json={"level": 65}).status_code, 202)
            car.request_charge_limit.assert_called_once_with(65)
            charger.request_mode.assert_called_once_with("Solar")

    def test_views_render_cached_data_without_starting_devices_or_opening_a_database(self):
        app = Flask(__name__, root_path=str(Path(__file__).resolve().parents[1]))
        app.testing = True
        start = Mock(side_effect=AssertionError("Rendering must not start a device"))
        site = DashboardConfig(
            vehicle=Provider("Demo EV", start), charger=Provider("Demo charger", start),
            heating=Provider("Demo heating", start), schedule=NightSchedule(),
            simulation=False, version="site-1",
        )
        sample = {"p_pv": 2500, "p_load": -1200, "p_grid": -1300, "p_batt": 0}
        register_views(
            app, config=lambda: site, snapshot=lambda: sample, power_rows=list, heating_hours=list,
            heating_readings=dict, read_daily=list, read_charging=lambda: [{"energy_kwh": 4.2}],
        )
        with app.test_client() as client:
            self.assertIn(b"Demo EV", client.get("/").data)
            for _ in range(2):
                data = client.get("/data").get_json()
                self.assertEqual(data["p_load_w"], -1200)
                self.assertEqual(data["p_load"], "-1.20 kW")
                self.assertEqual(data["dashboard_version"], "site-1")
            self.assertEqual(sample["p_load"], -1200)
            self.assertNotIn("dashboard_version", sample)
            self.assertEqual(client.get("/history/daily").get_json(), [])
            self.assertEqual(client.get("/history/charging").get_json(), [{"energy_kwh": 4.2}])
            self.assertEqual(client.get("/history/viessmann").get_json()["hours"], [])
            self.assertEqual(client.get("/heating").status_code, 200)
            self.assertEqual(client.get("/history/power").status_code, 200)
            self.assertEqual(client.post("/vehicle/preheat").status_code, 404)
        start.assert_not_called()

    def test_reopening_existing_history_keeps_samples_and_does_not_count_downtime(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "energy.db"
            db = EnergyDatabase(path, site_zone=UTC)
            now = datetime.now(UTC).replace(hour=10, minute=0, second=0, microsecond=0)
            tracker = DailyEnergyTracker(db)
            for second in range(0, 31, 5):
                tracker.update(-3600, 3600, 0, 0, now=now + timedelta(seconds=second))
            db.record_battery_sample(now, home_soc=64, car_soc=82)
            reopened = EnergyDatabase(path, site_zone=UTC)
            self.assertEqual(reopened.daily_history(), db.daily_history())
            self.assertEqual(reopened.daily_history()[0]["used_wh"], 30)
            sample = reopened.power_history(now + timedelta(minutes=5))[-1]
            self.assertEqual((sample["home_soc"], sample["car_soc"]), (64, 82))
            resumed = DailyEnergyTracker(reopened).update(-3600, 3600, 0, 0, now=now + timedelta(seconds=35))
            self.assertEqual(resumed["energy_used_today_kwh"], 0.03)
