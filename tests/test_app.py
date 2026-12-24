import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from polestar_api.exceptions import MfaRequiredError
from polestar_api.models.battery import Battery
from polestar_api.models.charging import ChargeTargetLevelSettingType, TargetSocResponse
from polestar_api.models.climate import ClimatizationInfo, ClimatizationRunningStatus
from polestar_api.models.climatization import (
    ClimatizationResponse,
    ClimatizationStartRequest,
    ClimatizationStopRequest,
)
from polestar_api.models.common import ChronosStatus, ResponseStatus, ResponseStatusCode
from polestar_api.models.invocation import InvocationResponse, InvocationStatus
from wattpilot_api.models import LoadMode
from websockets.exceptions import ConnectionClosedError

import night_charging
from app import dashboard_config
from core.devices import DeviceContext, Provider
from core.energy import DailyEnergyTracker
from core.inverter import InverterReading
from core.monitor import ENERGY_SUMMARY_KEYS, SolarMonitor, fetch_data
from core.tariff import EnergyTariff, NightSchedule
from dashboard.views import format_power
from integrations.chargers.wattpilot import WattpilotMonitor
from integrations.devices import VEHICLES, device_providers
from integrations.inverters import FroniusInverter
from integrations.vehicles import polestar
from integrations.vehicles.polestar import PolestarMonitor
from scripts import configure as config_wizard  # noqa: E402
from storage.database import EnergyDatabase
from tests.dashboard_fixture import DashboardMixin


class EnergyDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = EnergyDatabase(
            Path(self.temp_dir.name) / "energy.db"
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_summary_calculates_energy_percentages_and_value(self):
        values = {
            "used_wh": 10_000,
            "exported_wh": 2_000,
            "imported_wh": 2_500,
            "solar_generated_wh": 9_000,
            "solar_local_wh": 7_000,
            "direct_solar_wh": 5_500,
        }

        summary = self.database._summary(values)

        self.assertEqual(summary["energy_used_kwh"], 10.0)
        self.assertEqual(summary["energy_exported_kwh"], 2.0)
        self.assertEqual(summary["self_sufficiency_pct"], 75.0)
        self.assertEqual(summary["self_consumption_pct"], 77.8)
        self.assertEqual(summary["estimated_value"], 2.26)

    def test_intervals_are_bucketed_accumulated_and_rolled_up(self):
        now = datetime(2026, 7, 25, 12, 4, 30)
        values = {
            "used_wh": 100,
            "exported_wh": 20,
            "imported_wh": 10,
            "solar_generated_wh": 120,
            "solar_local_wh": 100,
            "direct_solar_wh": 80,
        }
        self.database.add_interval(values, now)
        self.database.add_interval(values, now + timedelta(seconds=20))

        period_24h = self.database.rolling_summaries(
            now=datetime(2026, 7, 25, 12, 5)
        )["rolling_24h"]

        self.assertEqual(period_24h["energy_used_kwh"], 0.2)
        self.assertEqual(period_24h["solar_generated_kwh"], 0.24)
        self.assertEqual(period_24h["self_sufficiency_pct"], 90.0)

    def test_empty_energy_windows_differ_from_measured_zero(self):
        now = datetime(2026, 12, 5, 12, tzinfo=UTC)
        self.assertEqual(self.database.rolling_summaries(now), {
            "rolling_24h": None, "rolling_7d": None, "rolling_30d": None,
        })
        values = dict.fromkeys(("used_wh", "exported_wh", "imported_wh", "solar_generated_wh",
                                "solar_local_wh", "direct_solar_wh"), 0)
        self.database.add_interval(values, now)
        day = now.astimezone(self.database.site_zone).date().isoformat()
        self.database.save_day({"day": day, **values}, now)

        for summary in self.database.rolling_summaries(now).values():
            self.assertEqual(summary["solar_generated_kwh"], 0.0)
            self.assertEqual(summary["energy_used_kwh"], 0.0)
            self.assertIsNone(summary["self_sufficiency_pct"])

    def test_week_and_month_sum_only_days_in_each_site_calendar_window(self):
        zone = ZoneInfo("Europe/Vienna")
        database = EnergyDatabase(Path(self.temp_dir.name) / "vienna.db", site_zone=zone)
        now = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)
        today = now.astimezone(zone).date()
        for days_ago, used_wh, imported_wh in (
            (0, 1000, 100), (6, 3000, 1200), (7, 2000, 600), (29, 6000, 2600),
            (30, 30_000, 0), (-1, 50_000, 0),
        ):
            database.save_day({
                "day": (today - timedelta(days=days_ago)).isoformat(),
                "used_wh": used_wh, "imported_wh": imported_wh, "exported_wh": used_wh / 4,
                "solar_generated_wh": used_wh / 2, "solar_local_wh": used_wh / 4,
                "direct_solar_wh": used_wh / 5,
            }, now)

        summaries = database.rolling_summaries(now)

        week = summaries["rolling_7d"]
        month = summaries["rolling_30d"]
        self.assertEqual(week["energy_used_kwh"], 4.0)
        self.assertEqual(week["self_sufficiency_pct"], 67.5)
        self.assertEqual(month["energy_used_kwh"], 12.0)
        self.assertEqual(month["solar_generated_kwh"], 6.0)
        self.assertEqual(month["energy_imported_kwh"], 4.5)
        self.assertEqual(month["energy_exported_kwh"], 3.0)
        self.assertEqual(month["direct_solar_kwh"], 2.4)
        self.assertEqual(month["self_sufficiency_pct"], 62.5)

    def test_power_history_uses_only_completed_intervals_and_keeps_gaps(self):
        end = datetime(2026, 12, 19, 10, tzinfo=UTC)
        first = end - timedelta(hours=24)
        values = {
            "solar_generated_wh": 250, "used_wh": 500, "imported_wh": 100,
            "exported_wh": 0, "solar_local_wh": 250, "direct_solar_wh": 250,
        }
        for stamp in (first - timedelta(minutes=5), first, end):
            self.database.add_interval(values, stamp)
        self.database.add_wattpilot_energy(300, first)
        self.database.add_wattpilot_energy(125, end - timedelta(minutes=1))
        with self.database.connect() as connection:
            connection.execute("UPDATE wattpilot_energy_intervals SET ambiguous_wh = 50 WHERE energy_wh = 300")
        rows = self.database.power_history(end + timedelta(minutes=3))
        self.assertEqual(len(rows), 288)
        self.assertEqual(datetime.fromisoformat(rows[0]["time"]), first)
        self.assertEqual(rows[0], {"time": rows[0]["time"], "solar": 3, "load": 6,
                                   "import": 1.2, "export": 0, "car": 3})
        self.assertTrue(all(set(row) == {"time"} for row in rows[1:-1]))
        self.assertEqual(rows[-1], {"time": rows[-1]["time"], "car": 1.5})

    def test_power_history_keeps_independent_battery_samples_and_repeated_hours(self):
        db = EnergyDatabase(self.database.path, site_zone=ZoneInfo("Europe/Vienna"))
        start = datetime(2026, 10, 25, 0, tzinfo=UTC)
        db.record_battery_sample(start, car_soc=60)
        db.record_battery_sample(start + timedelta(seconds=30), battery_w=-2000, home_soc=0)
        db.record_battery_sample(start + timedelta(minutes=1), battery_w=-1000, home_soc=2)
        db.record_battery_sample(start + timedelta(hours=1), battery_w=1000)
        rows = db.power_history(start + timedelta(hours=24))
        self.assertEqual(rows[0], {"time": "2026-10-25T02:00:00+02:00", "home_soc": 1,
                                   "car_soc": 60, "battery": -1.5})
        self.assertEqual(rows[12], {"time": "2026-10-25T02:00:00+01:00", "battery": 1})
        self.assertEqual(len(rows), 288)

    def test_wattpilot_retries_only_uncommitted_energy_in_original_buckets(self):
        monitor = WattpilotMonitor(None, None, self.database)
        start = datetime(2026, 12, 19, 10, 4, 48, tzinfo=UTC)
        charging = {"status": "Charging", "power_w": 3600}
        write = self.database.add_wattpilot_energy
        attempts = 0

        def intermittent_write(wh, stamp):
            nonlocal attempts
            attempts += 1
            if attempts in (1, 2, 4):
                raise sqlite3.OperationalError("locked")
            write(wh, stamp)

        # Two missed intervals, then only the first bucket commits before another lock.
        with patch.object(self.database, "add_wattpilot_energy", side_effect=intermittent_write):
            results = [monitor._record_history(charging, start + timedelta(seconds=seconds))
                       for seconds in (0, 5, 10, 15, 20, 25)]
        self.assertEqual(results, [True, False, False, False, True, True])
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT bucket_start, energy_wh FROM wattpilot_energy_intervals ORDER BY bucket_start"
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ("2026-12-19T10:00:00+00:00", 10.0),
            ("2026-12-19T10:05:00+00:00", 15.0),
        ])

    def test_wattpilot_replays_session_boundaries_and_peaks_in_order(self):
        monitor = WattpilotMonitor(None, None, self.database)
        start = datetime(2026, 12, 19, 10, tzinfo=UTC)
        first = {"status": "Charging", "power_w": 3600, "session_energy_kwh": 8.0}
        second = {"status": "Charging", "power_w": 7200, "session_energy_kwh": 0.1}
        stopped = {"status": "Ready", "power_w": 0}
        self.assertTrue(monitor._record_history(first, start))
        with patch.object(self.database, "record_charging", side_effect=sqlite3.OperationalError("locked")):
            for seconds, sample in [(1, stopped), (2, stopped), (3, second),
                                    (4, {**second, "power_w": 3000, "session_energy_kwh": 0.2})]:
                self.assertFalse(monitor._record_history(sample, start + timedelta(seconds=seconds)))
        self.assertTrue(monitor._record_history(stopped, start + timedelta(seconds=5)))
        self.assertTrue(monitor._record_history(stopped, start + timedelta(seconds=6)))
        latest, earliest = self.database.charging_history()
        local = start.astimezone().replace(tzinfo=None)
        self.assertEqual(earliest["ended_at"], (local + timedelta(seconds=1)).isoformat())
        self.assertEqual(earliest["energy_kwh"], 8.0)
        self.assertEqual(latest["started_at"], (local + timedelta(seconds=3)).isoformat())
        self.assertEqual(latest["ended_at"], (local + timedelta(seconds=5)).isoformat())
        self.assertEqual(latest["max_power_w"], 7200)
        self.assertEqual(latest["energy_kwh"], 0.2)

    def test_charging_session_tracks_peak_and_closes(self):
        started = datetime(2026, 7, 25, 10)
        self.database.record_charging(
            {
                "status": "Charging",
                "session_energy_kwh": 0.2,
                "power_w": 3_600,
                "mode": "Eco",
                "name": "Garage",
            },
            started,
        )
        self.database.record_charging(
            {
                "status": "Charging",
                "session_energy_kwh": 1.4,
                "power_w": 7_200,
                "mode": "Eco",
                "name": "Garage",
            },
            started + timedelta(minutes=10),
        )
        self.database.record_charging(
            {"status": "Complete", "session_energy_kwh": 1.4, "power_w": 0},
            started + timedelta(minutes=20),
        )

        sessions = self.database.charging_history()

        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["energy_kwh"], 1.4)
        self.assertEqual(sessions[0]["max_power_w"], 7_200)
        self.assertEqual(
            sessions[0]["ended_at"],
            (started + timedelta(minutes=20)).isoformat(),
        )


class DailyEnergyTrackerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = EnergyDatabase(
            Path(self.temp_dir.name) / "tracker.db"
        )
        self.tracker = DailyEnergyTracker(self.database)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_update_integrates_two_samples_with_trapezoidal_rule(self):
        start = datetime(2026, 7, 25, 12)
        self.tracker.update(-3_600, -1_800, 7_200, -1_800, now=start)

        result = self.tracker.update(
            -3_600, -1_800, 7_200, -1_800, now=start + timedelta(seconds=1)
        )

        self.assertEqual(result["energy_used_today_kwh"], 0.001)
        self.assertEqual(result["energy_exported_today_kwh"], 0.001)
        self.assertEqual(result["solar_generated_today_kwh"], 0.002)
        self.assertEqual(result["direct_solar_today_kwh"], 0.001)
        self.assertEqual(result["self_sufficiency_today_pct"], 100.0)

    def test_short_outage_is_not_integrated_after_pause(self):
        start = datetime(2026, 7, 25, 12)
        self.tracker.update(-3600, 3600, 0, 0, now=start)
        self.tracker.pause()
        resumed = self.tracker.update(-3600, 3600, 0, 0, now=start + timedelta(seconds=4))
        self.assertEqual(resumed["energy_used_today_kwh"], 0)
        next_reading = self.tracker.update(-3600, 3600, 0, 0, now=start + timedelta(seconds=6))
        self.assertEqual(next_reading["energy_used_today_kwh"], 0.002)

    def test_daily_and_rolling_values_use_the_site_tariff(self):
        self.database.tariff = EnergyTariff.from_settings({
            "ELECTRICITY_PRICE_PER_KWH": "0.50", "FEED_IN_TARIFF_PER_KWH": "0.10", "CURRENCY_SYMBOL": "£",
        })
        self.tracker.solar_local_wh = 2000
        self.tracker.exported_wh = 1000
        today = self.tracker.update(0, 0, 0, 0)
        summary = self.database._summary({"solar_local_wh": 2000, "exported_wh": 1000})
        self.assertEqual(today["estimated_value_today"], 1.10)
        self.assertEqual(today["currency_symbol"], "£")
        self.assertEqual(summary["estimated_value"], today["estimated_value_today"])

    def test_update_does_not_estimate_across_long_sample_gap(self):
        start = datetime(2026, 7, 25, 12)
        self.tracker.update(-2_000, 500, 1_500, 0, now=start)

        result = self.tracker.update(
            -2_000, 500, 1_500, 0, now=start + timedelta(seconds=11)
        )

        self.assertEqual(result["energy_used_today_kwh"], 0.0)
        self.assertEqual(result["energy_imported_today_kwh"], 0.0)


class NightChargingPreviewTests(DashboardMixin, unittest.TestCase):
    def setUp(self):
        self.zone = ZoneInfo("Europe/Vienna")
        self.midnight = datetime(2026, 12, 19, 0, tzinfo=self.zone)
        self.charger = {}

    def observe(self, now, status="Charging", power=7200):
        reading = {"configured": True, "connected": True, "status": status, "power_w": power}
        night_charging.track_session(self.charger, reading, now)
        self.charger = reading
        return night_charging.preview({"wattpilot": reading}, now)["action"]

    def test_custom_window_wraps_midnight_and_preserves_a_continuing_session(self):
        schedule = NightSchedule.from_settings({
            "NIGHT_CHARGING_START": "22:45", "NIGHT_CHARGING_END": "01:15", "NIGHT_CHARGING_MIN_W": "2100",
        })
        self.assertEqual(schedule.label, "22:45–01:15 minimum charge of 2.1 kW")
        with self.site_config(schedule=schedule), self.app.test_client() as client:
            html = client.get("/").get_data(as_text=True)
            self.assertIn(schedule.label, html)
            self.assertIn("01:30 · Still charging from overnight", html)
        for offset, expected in ((-76, "Normal operation"), (-75, "Hold home battery"),
                                 (0, "Hold home battery"), (74, "Hold home battery"),
                                 (75, "Block discharge"), (76, "Normal operation")):
            now = self.midnight + timedelta(minutes=offset)
            if offset == 74:
                now += timedelta(seconds=59)
            reading = {"configured": True, "connected": True, "status": "Charging", "power_w": 7200}
            night_charging.track_session(self.charger, reading, now, schedule=schedule)
            self.charger = reading
            preview = night_charging.preview({"charger": reading}, now, schedule=schedule)
            self.assertEqual(preview["action"], expected, now)

    def test_invalid_schedule_rejected(self):
        for settings in ({"NIGHT_CHARGING_END": "00:00"}, {"NIGHT_CHARGING_START": "24:00"},
                         {"NIGHT_CHARGING_END": "04:60"}, {"NIGHT_CHARGING_MIN_W": "-1"},
                         {"NIGHT_CHARGING_MIN_W": "3.75"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                NightSchedule.from_settings(settings)

    def test_midnight_and_early_finish(self):
        self.assertEqual(self.observe(self.midnight - timedelta(seconds=1)), "Normal operation")
        self.assertEqual(self.observe(self.midnight), "Hold home battery")
        for status in ("Complete", "Ready", "Not connected"):
            self.assertEqual(self.observe(self.midnight, status, 0), "Allow scheduled charging")

    def test_only_continuous_night_charge_blocks_discharge_after_four(self):
        four = self.midnight + timedelta(hours=4)
        self.assertEqual(self.observe(four - timedelta(seconds=1)), "Hold home battery")
        self.assertEqual(self.observe(four), "Block discharge")
        self.assertEqual(self.observe(four + timedelta(seconds=1)), "Block discharge")
        self.assertEqual(self.observe(four + timedelta(seconds=2), "Complete", 0), "Normal operation")
        self.assertEqual(self.observe(four + timedelta(seconds=3)), "Normal operation")

    def test_conflicts_do_not_end_or_indefinitely_extend_overnight_charge(self):
        four = self.midnight + timedelta(hours=4)
        self.observe(four - timedelta(seconds=1))
        self.assertEqual(self.observe(four, power=0), "No recommendation")
        self.assertEqual(self.observe(four + timedelta(seconds=1)), "Block discharge")
        for seconds in (3, 8, 11):
            self.assertEqual(self.observe(four + timedelta(seconds=seconds), power=None), "No recommendation")
        self.assertEqual(self.observe(four + timedelta(seconds=12)), "Normal operation")

    def test_disconnected_stale_or_conflicting_readings_do_not_recommend_charging(self):
        now = self.midnight + timedelta(hours=2)
        for status, watts in (("Unknown", 0), ("Charging", 0), ("Ready", 500), ("Ready", None)):
            self.assertEqual(self.observe(now, status, watts), "No recommendation")
        self.observe(now, "Ready", 0)
        for data in ({"wattpilot": {**self.charger, "connected": False}},
                     {"wattpilot": self.charger, "stale": True},
                     {"wattpilot": self.charger, "error": "offline"}):
            self.assertEqual(night_charging.preview(data, now)["action"], "No recommendation")
        later = now + timedelta(seconds=11)
        preview = night_charging.preview({"wattpilot": self.charger}, later)
        self.assertEqual(preview["action"], "No recommendation")

    def test_dashboard_preview_and_examples_are_read_only(self):
        self.observe(self.midnight)
        solar = Mock()
        solar.snapshot.return_value = {"p_pv": 0, "p_grid": 8000, "p_load": -8000, "p_batt": 0}
        charger = Mock()
        charger.snapshot.return_value = self.charger
        with (self.site_config(simulation=False),
              patch.object(self.runtime.database, "site_zone", self.zone),
              patch.object(self.runtime, "monitor", solar),
              patch.object(self.runtime, "charger", charger),
              patch.object(self.runtime, "heat_pump", Mock(snapshot=Mock(return_value={}))),
              patch("app.datetime") as clock,
              self.app.test_client() as client):
            clock.now.side_effect = lambda zone: self.midnight.astimezone(zone)
            html = client.get("/").get_data(as_text=True)
            self.assertIn("Preview only", html)
            self.assertIn("04:15 · Still charging from overnight", html)
            preview = client.get("/data").get_json()["night_preview"]
            self.assertEqual((preview["time"], preview["action"]), ("00:00", "Hold home battery"))
            self.assertEqual(charger.method_calls, [call.snapshot()])
            self.assertEqual(solar.method_calls, [call.snapshot()])


class WattpilotModeTests(DashboardMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.charger = Mock(connected=True, mode=LoadMode.ECO, set_mode=AsyncMock())
        self.monitor = WattpilotMonitor(None, None, Mock())
        self.monitor.database.wattpilot_energy_summary.return_value = {}
        self.monitor.connection = (asyncio.get_running_loop(), self.charger)
        self.monitor.data = {"configured": True, "connected": True, "mode": "Eco"}

    async def test_switch_waits_for_feedback_and_rejects_concurrent_requests(self):
        sent = asyncio.Event()
        self.charger.set_mode.side_effect = lambda mode: sent.set()
        change = asyncio.create_task(asyncio.to_thread(self.monitor.request_mode, "Standard"))
        await asyncio.wait_for(sent.wait(), 1)
        self.assertTrue(self.monitor.snapshot()["mode_pending"])
        self.assertEqual(self.monitor.snapshot()["mode"], "Eco")
        self.assertFalse(change.done())
        self.assertEqual(self.monitor.request_mode("Eco")[1], 409)
        self.charger.mode = LoadMode.DEFAULT
        self.assertEqual((await change)[1], 200)
        self.assertFalse(self.monitor.snapshot()["mode_pending"])
        self.assertEqual(self.monitor.snapshot()["mode"], "Standard")
        self.charger.set_mode.assert_awaited_once_with(LoadMode.DEFAULT)

        self.charger.set_mode.side_effect = lambda mode: setattr(self.charger, "mode", mode)
        self.assertEqual((await asyncio.to_thread(self.monitor.request_mode, "Eco"))[1], 200)
        self.charger.set_mode.assert_awaited_with(LoadMode.ECO)
        self.assertEqual(self.monitor.snapshot()["mode"], "Eco")

    async def test_no_write_for_unchanged_next_trip_or_disconnected_modes(self):
        self.assertEqual((await asyncio.to_thread(self.monitor.request_mode, "Eco"))[1], 200)
        for mode in (LoadMode.NEXTTRIP, None):
            self.charger.mode = mode
            self.assertEqual((await asyncio.to_thread(self.monitor.request_mode, "Eco"))[1], 409)
        self.charger.connected = False
        self.assertEqual((await asyncio.to_thread(self.monitor.request_mode, "Eco"))[1], 503)
        self.monitor.connection = None
        self.assertEqual(self.monitor.request_mode("Eco")[1], 503)
        self.charger.set_mode.assert_not_awaited()

    async def test_unconfirmed_mode_does_not_change_readings_or_retry(self):
        self.monitor.MODE_TIMEOUT = 0.1
        result = await asyncio.to_thread(self.monitor.request_mode, "Standard")
        self.assertEqual(result[1], 504)
        self.assertEqual(self.monitor.snapshot()["mode"], "Eco")
        self.assertFalse(self.monitor.snapshot()["mode_pending"])
        self.charger.set_mode.assert_awaited_once()

    async def test_disconnect_after_sending_leaves_mode_unconfirmed(self):
        self.charger.set_mode.side_effect = lambda mode: setattr(self.charger, "connected", False)
        result = await asyncio.to_thread(self.monitor.request_mode, "Standard")
        self.assertEqual(result, ("Wattpilot mode not confirmed.", 504))
        self.charger.set_mode.assert_awaited_once_with(LoadMode.DEFAULT)

    async def test_connection_lost_during_send_never_retries_or_assumes_success(self):
        for error in (ConnectionResetError(), ConnectionClosedError(None, None)):
            with self.subTest(error=type(error).__name__):
                async def lost_reply(mode):
                    self.charger.mode = mode
                    raise error

                self.charger.mode = LoadMode.ECO
                self.charger.set_mode = AsyncMock(side_effect=lost_reply)
                result = await asyncio.to_thread(self.monitor.request_mode, "Standard")
                self.assertEqual(result, ("Wattpilot mode not confirmed.", 504))
                self.assertFalse(self.monitor.snapshot()["mode_pending"])
                self.assertEqual(self.monitor.snapshot()["mode"], "Eco")
                self.charger.set_mode.assert_awaited_once_with(LoadMode.DEFAULT)

    async def test_only_websocket_power_updates_refresh_night_telemetry(self):
        start = datetime(2026, 12, 19, 1, tzinfo=UTC)
        self.charger.configure_mock(
            connect=AsyncMock(), disconnect=AsyncMock(), car_connected=2, power=3.6,
            energy_counter_since_start=0, energy_counter_total=0, amps1=16, amps2=0, amps3=0,
        )
        actions = []

        async def sample(delay):
            self.assertEqual(delay, 1)
            data = {"wattpilot": self.monitor.telemetry()}
            actions.append(night_charging.preview(data, clock.now.return_value)["action"])
            if len(actions) == 4:
                raise asyncio.CancelledError
            seconds, name = [(0, "nrg"), (11, "lmo"), (12, "nrg")][len(actions) - 1]
            clock.now.return_value = start + timedelta(seconds=seconds)
            callback = self.charger.on_property_change.call_args.args[0]
            callback(name, None)

        with (patch("wattpilot_api.Wattpilot", return_value=self.charger),
              patch("integrations.chargers.wattpilot.datetime") as clock,
              patch("integrations.chargers.wattpilot.asyncio.sleep", side_effect=sample),
              self.assertRaises(asyncio.CancelledError)):
            clock.now.return_value = start
            await self.monitor._connection_loop()
        self.assertEqual(actions, ["No recommendation", "Hold home battery",
                                   "No recommendation", "Hold home battery"])

    async def test_history_write_errors_do_not_disconnect_the_live_charger(self):
        self.charger.configure_mock(
            connect=AsyncMock(), disconnect=AsyncMock(), car_connected=2, power=3.6,
            energy_counter_since_start=0, energy_counter_total=0, amps1=16, amps2=0, amps3=0,
        )
        start = datetime(2026, 12, 19, 10, tzinfo=UTC)
        self.monitor.last_energy_sample_at = start
        db = self.monitor.database
        db.add_wattpilot_energy.side_effect = [sqlite3.OperationalError("locked"), None, None]
        db.record_charging.side_effect = [None, sqlite3.OperationalError("locked"), None]
        readings = []

        async def sample(delay):
            self.assertEqual(delay, 1)
            readings.append(self.monitor.snapshot())
            if len(readings) == 3:
                raise asyncio.CancelledError
            self.charger.power += 1

        with (patch("wattpilot_api.Wattpilot", return_value=self.charger),
              patch("integrations.chargers.wattpilot.datetime") as clock,
              patch("integrations.chargers.wattpilot.asyncio.sleep", side_effect=sample),
              self.assertRaises(asyncio.CancelledError)):
            clock.now.side_effect = [start + timedelta(seconds=i) for i in (1, 2, 3)]
            await self.monitor._connection_loop()
        self.assertEqual([r["power_w"] for r in readings], [3600, 4600, 5600])
        self.assertTrue(all(r["connected"] for r in readings))
        self.assertEqual([r.get("history_stale", False) for r in readings], [True, True, False])
        self.assertEqual(db.record_charging.call_count, 3)
        self.assertEqual(db.add_wattpilot_energy.call_count, 3)
        self.charger.connect.assert_awaited_once()

    def test_data_keeps_live_readings_when_wattpilot_history_is_locked(self):
        totals = {"energy_today_kwh": 2.5, "energy_7d_kwh": 18.0}
        self.monitor.database.wattpilot_energy_summary.side_effect = [
            sqlite3.OperationalError("database is locked"), totals,
        ]
        solar = Mock(snapshot=Mock(side_effect=lambda: dict(p_pv=900, p_grid=0, p_load=-900, p_batt=0)))
        with (self.site_config(simulation=False),
              patch.object(self.runtime, "charger", self.monitor),
              patch.object(self.runtime, "monitor", solar),
              patch.object(self.runtime, "heat_pump", Mock(snapshot=Mock(return_value={"connected": True}))),
              self.app.test_client() as client):
            response = client.get("/data")
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertEqual(data["p_pv_w"], 900)
            self.assertTrue(data["viessmann"]["connected"])
            self.assertEqual(data["wattpilot"]["mode"], "Eco")
            self.assertTrue(data["wattpilot"]["history_stale"])
            recovered = client.get("/data").get_json()["wattpilot"]
            self.assertFalse(recovered.get("history_stale"))
            for key, value in totals.items():
                self.assertNotIn(key, data["wattpilot"])
                self.assertEqual(recovered[key], value)

    def test_only_local_same_origin_requests_can_set_eco_or_standard(self):
        monitor = Mock()
        monitor.request_mode.return_value = ("Mode confirmed.", 200)
        monitor.snapshot.return_value = self.monitor.snapshot()
        solar = Mock()
        solar.snapshot.side_effect = lambda: {"error": "Inverter unavailable"}
        origin = self.control_headers()
        path = "/wattpilot/mode"
        with (patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": True}),
              self.site_config(simulation=False, preheat_enabled=False),
              patch.object(self.runtime, "charger", monitor),
              patch.object(self.runtime, "monitor", solar),
              patch.object(self.runtime, "heat_pump", Mock(snapshot=Mock(return_value={}))),
              self.app.test_client() as client):
            self.assertTrue(client.get("/data").get_json()["wattpilot"]["mode_allowed"])
            self.assertEqual(client.get(path).status_code, 405)
            for body in ({}, [], {"mode": 4}, {"mode": "Next trip"}, {"mode": ["Eco"]}):
                self.assertEqual(client.post(path, headers=origin, json=body).status_code, 400)
            for headers in ({}, self.control_headers("https://example.org"), {**origin, "Via": "proxy"}):
                self.assertEqual(client.post(path, headers=headers, json={"mode": "Eco"}).status_code, 403)
            remote = {"REMOTE_ADDR": "192.0.2.1"}
            self.assertFalse(client.get("/data", environ_base=remote).get_json()["wattpilot"]["mode_allowed"])
            self.assertEqual(client.post(path, headers=origin, json={"mode": "Eco"},
                                         environ_base=remote).status_code, 403)
            with self.site_config(simulation=True):
                self.assertEqual(client.post(path, headers=origin, json={"mode": "Eco"}).status_code, 403)
            with patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": False}):
                self.assertEqual(client.post(path, headers=origin, json={"mode": "Eco"}).status_code, 403)
            monitor.request_mode.assert_not_called()
            for mode in ("Eco", "Standard"):
                self.assertEqual(client.post(path, headers=origin, json={"mode": mode}).status_code, 200)
                monitor.request_mode.assert_called_with(mode)


class PolestarMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_preheat_transport_does_not_retry_after_lost_acknowledgment(self):
        stream = AsyncMock()
        stream.__aenter__.return_value = stream
        stream.__aiter__.side_effect = OSError("Disconnected after send")
        connection = Mock(
            backend=Mock(invocation_svc="/test"),
            channel=Mock(request=Mock(return_value=stream)),
            get_metadata=AsyncMock(return_value={"vin": "TEST-VIN"}),
        )
        with patch("polestar_api.grpc._retry_delay", return_value=0):
            with self.assertRaises(OSError):
                await polestar.start_climate_once(Mock(_connection=connection), "TEST-VIN")

        connection.channel.request.assert_called_once()
        self.assertEqual(connection.channel.request.call_args.args[0], "/test/ClimatizationStart")
        stream.send_message.assert_awaited_once()
        message = ClimatizationStartRequest.from_bytes(stream.send_message.await_args.args[0])
        self.assertTrue(message.start)
        self.assertEqual(message.request.vin, "TEST-VIN")

    async def test_preheat_transport_keeps_the_final_invocation_status(self):
        stream = AsyncMock()
        stream.__aenter__.return_value = stream
        stream.__aiter__.return_value = [
            ClimatizationResponse(response=InvocationResponse(status=status)).to_bytes()
            for status in (InvocationStatus.SENT, InvocationStatus.SUCCESS)
        ]
        connection = Mock(
            backend=Mock(invocation_svc="/test"),
            channel=Mock(request=Mock(return_value=stream)),
            get_metadata=AsyncMock(return_value={"vin": "TEST-VIN"}),
        )
        result = await polestar.start_climate_once(Mock(_connection=connection), "TEST-VIN")
        self.assertEqual(result.response.status, InvocationStatus.SUCCESS)
        stream.send_message.assert_awaited_once()

    async def test_preheat_targets_only_the_selected_car_and_distinguishes_pending(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused", vin="selected")
        idle = ClimatizationInfo(running_status=ClimatizationRunningStatus.IDLE)
        car = Mock(vin="SELECTED", get_climate=AsyncMock(return_value=idle))
        api = Mock(get_vehicles=AsyncMock(return_value=[Mock(vin="OTHER"), car]))
        with (patch("polestar_api.PolestarApi") as client,
              patch.object(polestar, "start_climate_once", new_callable=AsyncMock) as send):
            client.return_value.__aenter__.return_value = api
            send.return_value = ClimatizationResponse(
                response=InvocationResponse(status=InvocationStatus.DELIVERED),
            )
            message, status = await monitor._send_preheat()
        self.assertEqual(status, 202)
        self.assertIn("for confirmation", message)
        send.assert_awaited_once_with(api, "SELECTED", on_dispatch=None)

    async def test_preheat_does_not_send_without_verified_climate_status(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        for reply in (None, TimeoutError("Climate read timed out")):
            with (self.subTest(reply=reply), patch("polestar_api.PolestarApi") as client,
                  patch.object(polestar, "start_climate_once", new_callable=AsyncMock) as send):
                car = Mock(vin="TEST-VIN", get_climate=AsyncMock(side_effect=[reply]))
                client.return_value.__aenter__.return_value = Mock(get_vehicles=AsyncMock(return_value=[car]))
                message, status = await monitor._send_preheat()
                self.assertEqual(status, 503)
                self.assertIn("Cannot verify cabin climate status", message)
                send.assert_not_awaited()

    async def test_preheat_does_not_send_if_parking_climate_is_already_running(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        climate = ClimatizationInfo(running_status=ClimatizationRunningStatus.ACTIVE)
        car = Mock(vin="TEST-VIN", get_climate=AsyncMock(return_value=climate))
        with (patch("polestar_api.PolestarApi") as client,
              patch.object(polestar, "start_climate_once", new_callable=AsyncMock) as send):
            client.return_value.__aenter__.return_value = Mock(get_vehicles=AsyncMock(return_value=[car]))
            _, status = await monitor._send_preheat()
        self.assertEqual(status, 409)
        self.assertEqual(monitor.snapshot()["preheat_state"], "running")
        send.assert_not_awaited()

    async def test_cached_active_reads_do_not_extend_the_preheat_lock(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        start = 100
        deadline = start + monitor.PREHEAT_STATUS_EXPIRY_SECONDS
        with patch.object(polestar.time, "monotonic", return_value=start):
            monitor._record_preheat_state("running")
        with patch.object(polestar.time, "monotonic", return_value=deadline - 1):
            monitor._record_preheat_state("running")
            self.assertEqual(monitor.snapshot()["preheat_state"], "running")
        climate = ClimatizationInfo(running_status=ClimatizationRunningStatus.ACTIVE)
        car = Mock(vin="TEST-VIN", get_climate=AsyncMock(return_value=climate))
        with (patch.object(polestar.time, "monotonic", return_value=deadline + 1),
              patch("polestar_api.PolestarApi") as client,
              patch.object(polestar, "start_climate_once", new_callable=AsyncMock) as send):
            client.return_value.__aenter__.return_value = Mock(get_vehicles=AsyncMock(return_value=[car]))
            self.assertEqual(monitor.snapshot()["preheat_state"], "unknown")
            message, status = await monitor._send_preheat()
            self.assertEqual(status, 409)
            self.assertIn("stale", message)
            self.assertEqual(monitor.snapshot()["preheat_state"], "unknown")
            send.assert_not_awaited()

            monitor._record_preheat_state("idle")
            monitor._record_preheat_state("running")
            self.assertEqual(monitor.snapshot()["preheat_state"], "running")

    async def test_preheat_never_falls_back_to_another_vehicle(self):
        first = Mock(vin="FIRST")
        second = Mock(vin="SECOND")
        for vin, vehicles in (("WRONG", [first]), (None, [first, second])):
            with (self.subTest(vin=vin), patch.object(polestar.threading.Thread, "start"),
                  patch("polestar_api.PolestarApi") as client,
                  patch.object(polestar, "start_climate_once", new_callable=AsyncMock) as send):
                monitor = PolestarMonitor("driver@example.invalid", "unused", vin=vin)
                client.return_value.__aenter__.return_value = Mock(
                    get_vehicles=AsyncMock(return_value=vehicles),
                )
                _, status = await monitor._send_preheat()
                self.assertEqual(status, 409)
                send.assert_not_awaited()

    async def test_stalled_battery_rpc_releases_the_cloud_lock(self):
        class StopPolling(Exception):
            pass

        async def stalled_read():
            await asyncio.Event().wait()

        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        climate = ClimatizationInfo(running_status=ClimatizationRunningStatus.ACTIVE)
        car = Mock(vin="TEST-VIN", get_battery=AsyncMock(side_effect=stalled_read),
                   get_climate=AsyncMock(return_value=climate))
        api = Mock(get_vehicles=AsyncMock(return_value=[car]))
        with (patch("polestar_api.PolestarApi") as client,
              patch.object(monitor, "POLL_TIMEOUT_SECONDS", 0.01),
              patch.object(monitor, "_wait_for_poll", side_effect=StopPolling)):
            client.return_value.__aenter__.return_value = api
            async with asyncio.timeout(1):
                with self.assertRaises(StopPolling):
                    await monitor._poll_loop()

        self.assertFalse(monitor.cloud_lock.locked())
        self.assertFalse(monitor.snapshot()["connected"])
        self.assertEqual(monitor.snapshot()["error"], "Polestar battery poll timed out.")
        self.assertEqual(monitor.snapshot()["preheat_state"], "running")
        car.get_battery.assert_awaited_once()

    async def test_preheat_polls_faster_until_climate_reports_idle(self):
        class StopPolling(Exception):
            pass

        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        monitor._record_preheat_state("starting", requested=True)
        idle = ClimatizationInfo(running_status=ClimatizationRunningStatus.IDLE)
        active = ClimatizationInfo(running_status=ClimatizationRunningStatus.ACTIVE)
        car = Mock(vin="TEST-VIN", get_battery=AsyncMock(return_value=Battery(charge_level=57)),
                   get_climate=AsyncMock(side_effect=[idle, active, OSError("Unavailable"), idle]))
        readings = []

        async def record_poll(delay):
            snapshot = monitor.snapshot()
            readings.append((delay, snapshot["preheat_state"], snapshot["soc"]))
            if len(readings) == 4:
                raise StopPolling

        with (patch("polestar_api.PolestarApi") as client,
              patch.object(monitor, "_wait_for_poll", side_effect=record_poll)):
            client.return_value.__aenter__.return_value = Mock(get_vehicles=AsyncMock(return_value=[car]))
            with self.assertRaises(StopPolling):
                await monitor._poll_loop()
        self.assertEqual(readings, [
            (30, "starting", 57), (30, "running", 57), (30, "running", 57), (600, "idle", 57),
        ])

    async def test_verification_backs_off_until_a_successful_poll(self):
        class StopPolling(Exception):
            pass

        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        car = Mock(vin="test-car", get_battery=AsyncMock(return_value=Battery(charge_level=57)),
                   get_climate=AsyncMock(return_value=None))
        connected_api = Mock(get_vehicles=AsyncMock(return_value=[car]))
        snapshots = []

        async def record_poll(_delay):
            snapshots.append(monitor.snapshot())
            if len(snapshots) == 4:
                raise StopPolling

        with (patch("polestar_api.PolestarApi") as client,
              patch.object(monitor, "_wait_for_poll", side_effect=record_poll) as sleep):
            client.return_value.__aenter__.side_effect = [
                OSError("Temporary network failure"),
                MfaRequiredError("Provider details"),
                OSError("Temporary network failure"),
                connected_api,
            ]
            with self.assertRaises(StopPolling):
                await monitor._poll_loop()

        self.assertEqual(sleep.await_args_list, [call(600), call(3600), call(3600), call(600)])
        self.assertFalse(snapshots[0].get("verification_required"))
        self.assertTrue(snapshots[1]["verification_required"])
        self.assertFalse(snapshots[1]["connected"])
        self.assertNotIn("error", snapshots[1])
        self.assertTrue(snapshots[2]["verification_required"])
        self.assertFalse(snapshots[3].get("verification_required"))
        self.assertTrue(snapshots[3]["connected"])
        self.assertEqual(snapshots[3]["soc"], 57)


class PolestarChargeLimitTests(DashboardMixin, unittest.TestCase):
    def setUp(self):
        with patch.object(polestar.threading.Thread, "start"):
            self.monitor = PolestarMonitor("driver@example.invalid", "unused", vin="selected")
        self.car = Mock(
            vin="SELECTED", get_battery=AsyncMock(return_value=Battery(charge_level=57)),
            get_climate=AsyncMock(return_value=None),
            get_target_soc=AsyncMock(return_value=TargetSocResponse(target_level=100)),
            set_target_soc=AsyncMock(return_value=TargetSocResponse(response_status=ResponseStatus(
                status=ResponseStatusCode.SUCCESS, status_code=ChronosStatus.SENT,
            ))),
        )
        self.other = Mock(vin="OTHER", set_target_soc=AsyncMock())
        api = self.enterContext(patch("polestar_api.PolestarApi"))
        self.vehicles = AsyncMock(return_value=[self.other, self.car])
        api.return_value.__aenter__.return_value = Mock(get_vehicles=self.vehicles)
        self.poll_once()

    def poll_once(self):
        with (patch.object(self.monitor, "_wait_for_poll", side_effect=asyncio.CancelledError),
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(self.monitor._poll_loop())

    def test_only_fresh_selected_vehicle_soc_is_recorded(self):
        recorder = self.monitor.sample_recorder = Mock(side_effect=sqlite3.OperationalError("locked"))
        self.poll_once()
        self.assertTrue(self.monitor.snapshot()["connected"])
        self.vehicles.return_value = [self.other]
        self.poll_once()
        self.vehicles.side_effect = OSError("offline")
        self.poll_once()
        recorder.assert_called_once()
        self.assertEqual(recorder.call_args.kwargs, {"car_soc": 57})

    def test_only_confirmed_target_is_displayed_and_polling_returns_to_normal(self):
        self.assertEqual(self.monitor.snapshot()["charge_limit"], 100)
        self.assertEqual(self.monitor.request_charge_limit(70)[1], 202)
        self.assertEqual(self.monitor.request_charge_limit(60)[1], 409)
        self.car.set_target_soc.assert_awaited_once_with(70, ChargeTargetLevelSettingType.CUSTOM)
        self.other.set_target_soc.assert_not_awaited()
        self.assertEqual(self.monitor.snapshot()["charge_limit"], 100)
        self.assertEqual(self.monitor.snapshot()["charge_limit_requested"], 70)
        self.car.get_target_soc.side_effect = [
            TargetSocResponse(target_level=100), TargetSocResponse(target_level=70),
        ]
        with (patch.object(self.monitor, "_wait_for_poll", side_effect=[None, asyncio.CancelledError]) as wait,
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(self.monitor._poll_loop())
        self.assertEqual(wait.await_args_list, [call(15), call(600)])
        self.assertEqual(self.monitor.snapshot()["charge_limit"], 70)
        self.assertIsNone(self.monitor.snapshot()["charge_limit_requested"])
        self.assertEqual(self.monitor.request_charge_limit(70)[1], 200)
        self.car.set_target_soc.assert_awaited_once()

    def test_no_write_to_wrong_or_ambiguous_car(self):
        for vehicles in ([self.other], [self.car, self.car]):
            self.vehicles.return_value = vehicles
            self.assertEqual(self.monitor.request_charge_limit(80)[1], 409)
        self.car.set_target_soc.assert_not_awaited()
        self.other.set_target_soc.assert_not_awaited()

    def test_only_the_requested_vehicle_can_confirm_the_limit(self):
        self.monitor.vin = None
        self.vehicles.return_value = [self.car]
        self.assertEqual(self.monitor.request_charge_limit(70)[1], 202)
        self.other.vin = "OTHER-CTED"  # Same display suffix as SELECTED.
        self.other.get_battery = AsyncMock(return_value=Battery(charge_level=42))
        self.other.get_climate = AsyncMock(return_value=None)
        self.other.get_target_soc = AsyncMock(return_value=TargetSocResponse(target_level=70))
        self.vehicles.return_value = [self.other]
        self.poll_once()
        other = self.monitor.snapshot()
        self.assertEqual(other["charge_limit"], 70)
        self.assertIsNone(other["charge_limit_requested"])
        self.assertFalse(other["charge_limit_pending"])
        self.assertNotIn(self.other.vin, str(other))
        self.vehicles.return_value = [self.car]
        self.poll_once()
        self.assertEqual(self.monitor.snapshot()["charge_limit_requested"], 70)
        self.car.get_target_soc.return_value = TargetSocResponse(target_level=70)
        self.poll_once()
        self.assertIsNone(self.monitor.snapshot()["charge_limit_requested"])

    def test_only_new_dispatch_wakes_poller_even_after_expiry(self):
        with patch.object(self.monitor, "_wake_poller") as wake:
            with patch.object(self.monitor, "LIMIT_CHECK_SECONDS", 0):
                self.assertEqual(self.monitor.request_charge_limit(70)[1], 202)
            wake.assert_called_once()
            wake.reset_mock()
            self.assertEqual(self.monitor.request_charge_limit(100)[1], 200)
            self.vehicles.side_effect = MfaRequiredError("Verification required")
            self.assertEqual(self.monitor.request_charge_limit(60)[1], 409)
            self.assertEqual(self.monitor.request_charge_limit(60)[1], 503)
            wake.assert_not_called()
            self.car.set_target_soc.assert_awaited_once()

    def test_lost_reply_still_wakes_poller_for_confirmation(self):
        self.car.set_target_soc.side_effect = TimeoutError()
        with patch.object(self.monitor, "_wake_poller") as wake:
            self.assertEqual(self.monitor.request_charge_limit(70)[1], 502)
            wake.assert_called_once()
        self.assertTrue(self.monitor.snapshot()["charge_limit_pending"])

    def test_unavailable_limit_does_not_hide_battery_or_enable_writes(self):
        for failure in (TargetSocResponse(), OSError("no target")):
            self.car.get_target_soc.side_effect = [failure]
            self.poll_once()
            self.assertEqual(self.monitor.snapshot()["soc"], 57)
            self.assertIsNone(self.monitor.snapshot()["charge_limit"])
            self.assertEqual(self.monitor.request_charge_limit(60)[1], 503)
        self.car.set_target_soc.assert_not_awaited()

    def test_offline_response_does_not_change_reported_limit(self):
        self.car.set_target_soc.return_value = TargetSocResponse(response_status=ResponseStatus(
            status=ResponseStatusCode.ERROR, status_code=ChronosStatus.CAR_OFFLINE,
        ))
        self.assertEqual(self.monitor.request_charge_limit(90)[1], 409)
        self.assertFalse(self.monitor.snapshot()["charge_limit_pending"])
        self.assertEqual(self.monitor.snapshot()["charge_limit"], 100)

    def test_local_route_matches_the_six_selectable_limits(self):
        path = "/polestar/charge-limit"
        origin = self.control_headers()
        with (patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": True}),
              self.site_config(simulation=False),
              patch.object(self.runtime, "vehicle", self.monitor),
              patch.object(self.monitor, "request_charge_limit", return_value=("Requested", 202)) as send,
              self.app.test_client() as client):
            self.assertEqual(client.get(path).status_code, 405)
            self.assertEqual(client.post(path, json={"level": 80}).status_code, 403)
            self.assertEqual(client.post(path, headers=origin, json={"level": 80},
                                         environ_base={"REMOTE_ADDR": "192.0.2.1"}).status_code, 403)
            with self.site_config(simulation=True):
                self.assertEqual(client.post(path, headers=origin, json={"level": 80}).status_code, 403)
            for value in (None, True, 40, 55, 110, "80", 80.0, [80]):
                self.assertEqual(client.post(path, headers=origin, json={"level": value}).status_code, 400)
            send.assert_not_called()
            for value in (50, 60, 70, 80, 90, 100):
                self.assertEqual(client.post(path, headers=origin, json={"level": value}).status_code, 202)
                send.assert_called_with(value)


class PolestarPreheatTests(DashboardMixin, unittest.TestCase):
    def setUp(self):
        local_bind = patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": True})
        local_bind.start()
        self.addCleanup(local_bind.stop)

    def test_preheat_availability_is_local_even_without_an_inverter_reading(self):
        monitor = Mock()
        monitor.snapshot.return_value = {
            "configured": True, "connected": True, "preheat_state": "idle", "preheat_pending": True,
            "preheat_instance_id": "test-run", "preheat_revision": 23, "verification_required": False,
        }
        viessmann = Mock()
        viessmann.snapshot.return_value = {"configured": False}
        solar = Mock()
        solar.snapshot.side_effect = lambda: {"error": "Inverter unavailable"}
        with (self.site_config(simulation=False, preheat_enabled=True),
              patch.object(self.runtime, "vehicle", monitor),
              patch.object(self.runtime, "heat_pump", viessmann),
              patch.object(self.runtime, "monitor", solar), self.app.test_client() as client):
            local = client.get("/data", base_url="http://127.0.0.1").get_json()
            remote = client.get("/data", base_url="http://127.0.0.1",
                                environ_base={"REMOTE_ADDR": "192.0.2.1"}).get_json()
        self.assertTrue(local["polestar"]["preheat_allowed"])
        self.assertTrue(local["vehicle"]["stop_preheat_allowed"])
        self.assertFalse(remote["vehicle"]["stop_preheat_allowed"])
        self.assertTrue(local["polestar"]["preheat_pending"])
        self.assertEqual(local["polestar"]["preheat_instance_id"], "test-run")
        self.assertEqual(local["polestar"]["preheat_revision"], 23)
        self.assertFalse(remote["polestar"]["preheat_allowed"])
        monitor.request_preheat.assert_not_called()

    def test_stop_requires_current_local_dashboard_and_never_calls_start(self):
        monitor = Mock()
        monitor.request_stop_preheat.return_value = ("Stop requested.", 202)
        monitor.snapshot.return_value = {"preheat_state": "stopping", "preheat_revision": 5}
        path = "/vehicle/preheat/stop"
        with (self.site_config(simulation=False), patch.object(self.runtime, "vehicle", monitor),
              self.app.test_client() as client):
            headers = self.control_headers()
            self.assertEqual(client.get(path).status_code, 405)
            for invalid in (self.control_headers("https://elsewhere.invalid"),
                            {**headers, "X-Dashboard-Config": "old"}, {**headers, "Via": "proxy"}):
                self.assertEqual(client.post(path, headers=invalid).status_code, 403)
            for disabled in ({"simulation": True}, {"preheat_enabled": False}):
                with self.site_config(**disabled):
                    self.assertEqual(client.post(path, headers=headers).status_code, 403)
            with self.site_config(vehicle=Provider("Start only", Mock(), preheat=True)):
                self.assertEqual(client.post(path, headers=headers).status_code, 404)
            self.assertEqual(client.post(path, headers=headers).status_code, 409)
            monitor.request_stop_preheat.assert_not_called()
            result = client.post(path, headers={**headers, "X-Preheat-Run": "run-1"})
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.get_json()["preheat_state"], "stopping")
            monitor.request_stop_preheat.assert_called_once_with("run-1")
            monitor.request_preheat.assert_not_called()

    def test_stop_checks_vehicle_and_climate_again_before_dispatch(self):
        with (patch.object(polestar.threading.Thread, "start"),
              patch("polestar_api.PolestarApi") as client,
              patch.object(polestar, "start_climate_once") as start,
              patch.object(polestar, "stop_climate_once") as stop):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
            api = client.return_value.__aenter__.return_value
            self.assertEqual(monitor.request_stop_preheat("old-run")[1], 409)
            client.assert_not_called()
            for vin, state, expected in (
                ("OTHER", ClimatizationRunningStatus.ACTIVE, 409),
                ("CAR", ClimatizationRunningStatus.UNDEFINED, 503),
                ("CAR", ClimatizationRunningStatus.START_ATTEMPT, 409),
                ("CAR", ClimatizationRunningStatus.IDLE, 409),
            ):
                monitor._record_preheat_state("running", vin="CAR")
                climate = ClimatizationInfo(running_status=state)
                car = Mock(vin=vin, get_climate=AsyncMock(return_value=climate))
                api.get_vehicles = AsyncMock(return_value=[car])
                run_id = monitor.snapshot()["preheat_run_id"]
                self.assertEqual(monitor.request_stop_preheat(run_id)[1], expected)
            self.assertEqual(monitor.snapshot()["preheat_state"], "idle")
            start.assert_not_awaited()
            stop.assert_not_awaited()

    def test_stop_rejects_replaced_car_and_session_before_cloud_access(self):
        with (patch.object(polestar.threading.Thread, "start"),
              patch("polestar_api.PolestarApi") as client):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
            monitor._record_preheat_state("running", vin="CAR-A1234")
            first = monitor.snapshot()["preheat_run_id"]
            self.assertTrue(first)
            monitor._record_preheat_state("running", vin="car-a1234")
            self.assertEqual(monitor.snapshot()["preheat_run_id"], first)

            monitor._record_preheat_state("running", vin="CAR-B1234")
            second = monitor.snapshot()["preheat_run_id"]
            self.assertTrue(second)
            self.assertNotEqual(first, second)
            self.assertEqual(monitor.request_stop_preheat(first)[1], 409)

            monitor._record_preheat_state("idle", vin="CAR-B1234")
            monitor._record_preheat_state("running", vin="CAR-B1234")
            self.assertNotEqual(monitor.snapshot()["preheat_run_id"], second)
            self.assertEqual(monitor.request_stop_preheat(second)[1], 409)
            client.assert_not_called()

    def test_stop_grace_outlasts_original_run_expiry(self):
        for confirmed, expected in ((True, "stopping"), (False, "stop_unconfirmed")):
            with (self.subTest(confirmed=confirmed), patch.object(polestar.threading.Thread, "start"),
                  patch.object(polestar.time, "monotonic", return_value=100.0) as clock):
                monitor = PolestarMonitor("driver@example.invalid", "unused")
                monitor._record_preheat_state("running", vin="CAR")
                clock.return_value += monitor.PREHEAT_STATUS_EXPIRY_SECONDS - 1
                monitor._await_preheat_stop(confirmed=confirmed)
                clock.return_value += monitor.PREHEAT_STATUS_GRACE_SECONDS - 1
                monitor._record_preheat_state("running", vin="CAR")
                snapshot = monitor.snapshot()
                self.assertEqual(snapshot["preheat_state"], expected)
                self.assertIsNone(snapshot["preheat_run_id"])
                clock.return_value += 1
                self.assertEqual(monitor.snapshot()["preheat_state"], "unknown")

    def test_stop_sends_once_even_during_start_cooldown_and_waits_for_idle(self):
        for lost_reply in (False, True):
            with (self.subTest(lost_reply=lost_reply), patch.object(polestar.threading.Thread, "start"),
                  patch("polestar_api.PolestarApi") as client):
                monitor = PolestarMonitor("driver@example.invalid", "unused", vin="CAR")
                monitor._record_preheat_state("running", vin="CAR")
                monitor.preheat_retry_at = polestar.time.monotonic() + 60
                climate = ClimatizationInfo(running_status=ClimatizationRunningStatus.ACTIVE)
                car = Mock(vin="CAR", get_climate=AsyncMock(return_value=climate))
                stream = AsyncMock()
                stream.__aenter__.return_value = stream
                if lost_reply:
                    stream.__aiter__.side_effect = OSError("Lost reply")
                else:
                    success = InvocationResponse(status=InvocationStatus.SUCCESS)
                    stream.__aiter__.return_value = [ClimatizationResponse(response=success).to_bytes()]
                connection = Mock(backend=Mock(invocation_svc="/test"), get_metadata=AsyncMock(return_value={}),
                                  channel=Mock(request=Mock(return_value=stream)))
                client.return_value.__aenter__.return_value = Mock(
                    _connection=connection, get_vehicles=AsyncMock(return_value=[Mock(vin="OTHER"), car]),
                )
                run_id = monitor.snapshot()["preheat_run_id"]
                with patch.object(monitor, "_wake_poller") as wake:
                    message, status = monitor.request_stop_preheat(run_id)
                    self.assertEqual(status, 502 if lost_reply else 202)
                    if lost_reply:
                        self.assertIn("Stop not confirmed", message)
                    wake.assert_called_once()
                monitor._record_preheat_state("running", vin="CAR")
                state = "stop_unconfirmed" if lost_reply else "stopping"
                self.assertEqual(monitor.snapshot()["preheat_state"], state)
                self.assertEqual(monitor.request_stop_preheat(run_id)[1], 409)
                self.assertEqual(monitor.request_preheat()[1], 409)
                connection.channel.request.assert_called_once()
                self.assertEqual(connection.channel.request.call_args.args[0], "/test/ClimatizationStop")
                stream.send_message.assert_awaited_once()
                request = ClimatizationStopRequest.from_bytes(stream.send_message.await_args.args[0])
                self.assertEqual(request.request.vin, "CAR")
                monitor._record_preheat_state("idle")
                self.assertEqual(monitor.snapshot()["preheat_state"], "idle")
                self.assertEqual(monitor.preheat_retry_at, 0)

    def test_controls_require_local_same_origin_post(self):
        monitor = Mock()
        monitor.request_preheat.return_value = ("Cabin preheating started.", 200)
        monitor.snapshot.return_value = {
            "preheat_state": "starting", "preheat_pending": False, "preheat_revision": 24,
            "preheat_instance_id": "test-run", "verification_required": False,
        }
        with (self.site_config(simulation=False, preheat_enabled=True),
              patch.object(self.runtime, "vehicle", monitor), self.app.test_client() as client):
            route = "/polestar/preheat"
            self.assertEqual(client.get(route).status_code, 405)
            for base, origin, addr in (
                ("http://localhost", "https://another.invalid", "127.0.0.1"),
                ("http://localhost", None, "127.0.0.1"),
                ("http://elsewhere.invalid", "http://elsewhere.invalid", "127.0.0.1"),
                ("http://localhost", "http://localhost", "192.0.2.1"),
            ):
                with self.subTest(base=base, origin=origin, addr=addr):
                    headers = self.control_headers(origin)
                    if not origin:
                        del headers["Origin"]
                    response = client.post(route, base_url=base, headers=headers,
                                           environ_base={"REMOTE_ADDR": addr})
                    self.assertEqual(response.status_code, 403)
            monitor.request_preheat.assert_not_called()
            base_url = "http://localhost:8000"
            headers = self.control_headers(base_url)
            self.assertEqual(client.post(route + "/authorize", base_url=base_url, headers=headers).status_code, 404)
            response = client.post(route, base_url=base_url, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["message"], "Cabin preheating started.")
            self.assertEqual(response.get_json()["preheat_state"], "starting")
            self.assertFalse(response.get_json()["preheat_pending"])
            self.assertEqual(response.get_json()["preheat_instance_id"], "test-run")
            self.assertEqual(response.get_json()["preheat_revision"], 24)
            self.assertFalse(response.get_json()["verification_required"])
            monitor.request_preheat.assert_called_once_with()

    def test_preheat_post_and_data_share_order_and_verification_status(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        viessmann = Mock(snapshot=Mock(return_value={"configured": False}))
        solar = Mock(snapshot=Mock(side_effect=lambda: {"error": "Inverter unavailable"}))
        with (self.site_config(simulation=False, preheat_enabled=True),
              patch.object(self.runtime, "vehicle", monitor),
              patch.object(self.runtime, "heat_pump", viessmann),
              patch.object(self.runtime, "monitor", solar),
              patch.object(monitor, "_send_preheat", side_effect=MfaRequiredError("Private detail")),
              self.app.test_client() as client):
            before = client.get("/data").get_json()["polestar"]
            post = client.post("/polestar/preheat", headers=self.control_headers())
            after = client.get("/data").get_json()["polestar"]

        self.assertEqual(post.status_code, 409)
        reply = post.get_json()
        self.assertFalse(before["verification_required"])
        self.assertTrue(reply["verification_required"])
        self.assertTrue(after["verification_required"])
        self.assertEqual(reply["preheat_instance_id"], before["preheat_instance_id"])
        self.assertEqual(reply["preheat_instance_id"], after["preheat_instance_id"])
        self.assertLess(before["preheat_revision"], reply["preheat_revision"])
        self.assertLess(reply["preheat_revision"], after["preheat_revision"])

    def test_simulation_and_explicit_disable_do_not_send_commands(self):
        monitor = Mock()
        for simulation, enabled in ((True, True), (False, False)):
            with (self.subTest(simulation=simulation, enabled=enabled),
                  self.site_config(simulation=simulation, preheat_enabled=enabled),
                  patch.object(self.runtime, "vehicle", monitor), self.app.test_client() as client):
                response = client.post("/polestar/preheat", headers=self.control_headers())
                self.assertEqual(response.status_code, 403)
        monitor.request_preheat.assert_not_called()

    def test_preheat_rejects_forwarded_requests_and_unknown_or_nonlocal_bind(self):
        monitor = Mock()
        with (self.site_config(simulation=False, preheat_enabled=True),
              patch.object(self.runtime, "vehicle", monitor),
              self.app.test_client() as client):
            route = "/polestar/preheat"
            headers = self.control_headers()
            for name in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Proto", "X-Real-IP", "Via"):
                with self.subTest(header=name):
                    self.assertEqual(client.post(route, headers={**headers, name: "test"}).status_code, 403)
            with patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": False}):
                self.assertEqual(client.post(route, headers=headers).status_code, 403)
        monitor.request_preheat.assert_not_called()

    def test_preheat_reports_mfa_without_retrying_or_starting_cooldown(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        with patch.object(monitor, "_send_preheat", new_callable=AsyncMock) as start:
            start.side_effect = MfaRequiredError("Private provider details")
            message, status = monitor.request_preheat()
            self.assertEqual(status, 409)
            self.assertNotIn("Private", message)
            self.assertTrue(monitor.snapshot()["verification_required"])
            self.assertEqual(monitor.request_preheat()[1], 409)
            self.assertEqual(monitor.preheat_retry_at, 0)
            self.assertFalse(monitor.snapshot()["preheat_pending"])
            start.assert_awaited_once()

    def test_only_dispatched_preheat_attempts_consume_cooldown(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        idle = ClimatizationInfo(running_status=ClimatizationRunningStatus.IDLE)
        car = Mock(vin="TEST-VIN", get_climate=AsyncMock(side_effect=[TimeoutError, idle]))

        async def send_offline(_api, _vin, *, on_dispatch):
            on_dispatch()
            return ClimatizationResponse(response=InvocationResponse(status=InvocationStatus.CAR_OFFLINE))

        with (patch("polestar_api.PolestarApi") as client,
              patch.object(polestar, "start_climate_once", side_effect=send_offline) as send):
            client.return_value.__aenter__.return_value = Mock(get_vehicles=AsyncMock(return_value=[car]))
            self.assertEqual(monitor.request_preheat()[1], 503)
            self.assertEqual(monitor.preheat_retry_at, 0)
            send.assert_not_awaited()
            self.assertEqual(monitor.request_preheat(), ("Polestar reports the car is offline.", 409))
            self.assertEqual(monitor.request_preheat()[1], 429)
            send.assert_awaited_once()

    def test_preheat_reports_pending_until_accepted_then_wakes_the_poller(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        monitor._record_preheat_state("idle")
        replies = []

        async def accept(*, stop, on_dispatch):
            self.assertFalse(stop)
            replies.append(monitor.snapshot())
            on_dispatch()
            replies.append(monitor.snapshot())
            return "Requested.", 202

        with (patch.object(monitor, "_send_preheat", new_callable=AsyncMock) as start,
              patch.object(monitor, "_wake_poller") as wake):
            start.side_effect = accept
            self.assertEqual(monitor.request_preheat()[1], 202)
            self.assertEqual([(r["preheat_pending"], r["preheat_state"]) for r in replies],
                             [(True, "idle"), (True, "idle")])
            self.assertFalse(monitor.snapshot()["preheat_pending"])
            self.assertEqual(monitor.snapshot()["preheat_state"], "starting")
            wake.assert_called_once()
            self.assertEqual(monitor.request_preheat()[1], 409)
            start.assert_awaited_once()

        with patch.object(polestar.time, "monotonic", return_value=monitor.preheat_start_until + 1):
            self.assertEqual(monitor.snapshot()["preheat_state"], "unconfirmed")
        expired = monitor.preheat_started_at + monitor.PREHEAT_STATUS_EXPIRY_SECONDS + 1
        with patch.object(polestar.time, "monotonic", return_value=expired):
            self.assertEqual(monitor.snapshot()["preheat_state"], "unknown")
            monitor._record_preheat_state("idle")
            self.assertEqual(monitor.snapshot()["preheat_state"], "idle")

    def test_preheat_revision_restarts_with_a_new_instance_after_clock_moves_back(self):
        with (patch.object(polestar.threading.Thread, "start"),
              patch.object(polestar.time, "time_ns", return_value=2_000_000) as clock):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
            first = monitor.snapshot()
            clock.return_value = 1_000_000
            second = monitor.snapshot()
            restarted = PolestarMonitor("driver@example.invalid", "unused").snapshot()
        self.assertEqual([first["preheat_revision"], second["preheat_revision"], restarted["preheat_revision"]],
                         [1, 2, 1])
        self.assertEqual(first["preheat_instance_id"], second["preheat_instance_id"])
        self.assertNotEqual(first["preheat_instance_id"], restarted["preheat_instance_id"])

    def test_preheat_lost_ack_keeps_control_locked_but_failure_before_send_does_not(self):
        for failed_at, error, expected_status in (
            ("metadata", TimeoutError, 504), ("stream", TimeoutError, 504), ("stream", OSError, 502),
        ):
            with (self.subTest(failed_at=failed_at, error=error), patch.object(polestar.threading.Thread, "start"),
                  patch("polestar_api.PolestarApi") as client):
                monitor = PolestarMonitor("driver@example.invalid", "unused")
                idle = ClimatizationInfo(running_status=ClimatizationRunningStatus.IDLE)
                car = Mock(vin="TEST-VIN", get_climate=AsyncMock(return_value=idle))
                stream = AsyncMock()
                stream.__aenter__.return_value = stream
                stream.__aiter__.side_effect = error("Reply lost")
                connection = Mock(
                    backend=Mock(invocation_svc="/test"),
                    channel=Mock(request=Mock(return_value=stream)),
                    get_metadata=AsyncMock(return_value={"vin": "TEST-VIN"}),
                )
                if failed_at == "metadata":
                    connection.get_metadata.side_effect = error("Failed before dispatch")
                client.return_value.__aenter__.return_value = Mock(
                    _connection=connection, get_vehicles=AsyncMock(return_value=[car]),
                )
                with patch.object(monitor, "_wake_poller") as wake:
                    self.assertEqual(monitor.request_preheat()[1], expected_status)
                    self.assertFalse(monitor.snapshot()["preheat_pending"])
                    if failed_at == "metadata":
                        self.assertEqual(monitor.snapshot()["preheat_state"], "idle")
                        self.assertEqual(monitor.preheat_retry_at, 0)
                        wake.assert_not_called()
                        connection.channel.request.assert_not_called()
                    else:
                        wake.assert_called_once()
                        monitor._record_preheat_state("idle")
                        self.assertEqual(monitor.snapshot()["preheat_state"], "unconfirmed")
                        self.assertEqual(monitor.request_preheat()[1], 409)
                        connection.channel.request.assert_called_once()

    def test_confirmed_early_end_clears_preheat_cooldown(self):
        with patch.object(polestar.threading.Thread, "start"):
            monitor = PolestarMonitor("driver@example.invalid", "unused")
        async def accept(*, stop, on_dispatch):
            self.assertFalse(stop)
            on_dispatch()
            return "Requested.", 202

        with patch.object(monitor, "_send_preheat", side_effect=accept) as start:
            self.assertEqual(monitor.request_preheat()[1], 202)
            self.assertGreater(monitor.preheat_retry_at, polestar.time.monotonic())
            monitor._record_preheat_state("running")
            monitor._record_preheat_state("idle")
            self.assertEqual(monitor.snapshot()["preheat_state"], "idle")
            self.assertEqual(monitor.request_preheat()[1], 202)
            self.assertEqual(start.await_count, 2)


class NightRecordingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = EnergyDatabase(Path(directory.name) / "night.db",
                                           site_zone=ZoneInfo("Europe/Vienna"))
        self.start = datetime(2026, 12, 18, 23, tzinfo=UTC)
        self.charger = WattpilotMonitor(None, None, self.db)
        self.charger.data = {"configured": True, "connected": True, "status": "Charging",
                             "power_w": 7200, "observed_at": self.start.timestamp()}
        self.solar = {"p_grid": 11000, "grid_available": True, "soc": 42,
                      "battery_power_available": True, "p_batt": -3750, "p_pv": 0, "p_load": -7250}
        self.monitor = self.restart()

    def restart(self):
        return SolarMonitor(Mock(database=self.db, update=Mock(return_value={})),
                            inverter=Mock(), charger=self.charger, start_thread=False)

    def samples(self):
        with self.db.connect() as connection:
            return connection.execute("SELECT * FROM night_charging_samples ORDER BY sample_at").fetchall()

    def test_recording_uses_custom_site_window(self):
        self.monitor.schedule = NightSchedule.from_settings({"NIGHT_CHARGING_START": "00:30"})
        self.monitor._record_night(self.solar, self.start)
        self.assertEqual(self.samples()[0]["action"], "Normal operation")

    def test_charger_failure_keeps_solar_live_and_retries_within_the_minute(self):
        self.monitor.inverter.read.return_value = InverterReading(
            solar_w=500, grid_w=7000, battery_w=0, battery_soc_pct=42,
        )
        with (patch("core.monitor.datetime", wraps=datetime) as clock,
              patch.object(self.charger, "telemetry", side_effect=[TimeoutError("offline"), self.charger.data])):
            clock.now.return_value = self.start
            self.monitor.poll_once()
            self.assertEqual(self.monitor.snapshot()["p_pv"], 500)
            self.assertFalse(self.monitor.snapshot()["stale"])
            self.monitor.tracker.update.assert_called_once()
            self.assertEqual(self.samples(), [])
            clock.now.return_value += timedelta(seconds=2)
            self.monitor.poll_once()
        self.assertEqual(self.monitor.tracker.update.call_count, 2)
        sample, = self.samples()
        self.assertEqual(sample["car_w"], 7200)
        self.assertEqual(sample["action"], "Hold home battery")

    def test_background_records_before_display_fallback_without_browser(self):
        later = self.start + timedelta(minutes=1)

        self.monitor.inverter.read.side_effect = [
            InverterReading(solar_w=0, load_w=7250, grid_w=11000, battery_w=-3750, battery_soc_pct=42),
            TimeoutError("offline"),
        ]
        with patch("core.monitor.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.start
            self.monitor.poll_once()
            clock.now.return_value = later
            self.monitor.poll_once()
        first, second = self.samples()
        self.monitor.tracker.pause.assert_called_once()
        self.assertEqual(tuple(first), (int(self.start.timestamp()), 11000, -3750, 42,
                                        7200, "Charging", *night_charging.decision(0, "charging")))
        self.assertEqual(tuple(second)[1:6], (None,) * 5)
        self.assertEqual(second["action"], "No recommendation")
        self.assertEqual(self.monitor.snapshot()["soc"], 42)
        self.assertIn("2026-12-19 00:01", self.monitor.snapshot()["night_recording"])

    def test_retry_deduplication_and_five_day_cutoff_survive_restart(self):
        with patch.object(self.db, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.monitor._record_night(self.solar, self.start)
        self.assertIn("Retrying", self.monitor.night_recording)
        self.monitor._record_night(self.solar, self.start + timedelta(seconds=2))
        monitor = self.restart()
        monitor._record_night({"error": "offline"}, self.start + timedelta(seconds=4))
        end = self.start + timedelta(days=5)
        monitor._record_night(self.solar, end - timedelta(minutes=1))
        monitor._record_night(self.solar, end)
        self.assertIn("complete", monitor.night_recording)
        first, last = self.samples()
        self.assertEqual(first["grid_import_w"], 11000)
        self.assertEqual(last["sample_at"], int(end.timestamp()) - 60)

    def test_locked_minutes_keep_original_readings_and_flush_once(self):
        later = self.start + timedelta(minutes=1)
        with patch.object(self.db, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.monitor._record_night(self.solar, self.start)
            self.monitor._record_night({"error": "offline"}, self.start + timedelta(seconds=30))
            self.charger.data.update(status="Ready", power_w=0, observed_at=later.timestamp())
            self.monitor._record_night({**self.solar, "soc": 55}, later)
        self.monitor._record_night({"error": "offline"}, later + timedelta(seconds=2))
        self.assertFalse(self.monitor.pending_night_samples)
        first, second = self.samples()
        self.assertEqual((first["sample_at"], first["home_soc"], first["car_w"], first["action"]),
                         (int(self.start.timestamp()), 42, 7200, "Hold home battery"))
        self.assertEqual((second["sample_at"], second["home_soc"], second["car_w"], second["action"]),
                         (int(later.timestamp()), 55, 0, "Allow scheduled charging"))

    def test_recovery_after_cutoff_only_saves_samples_inside_trial(self):
        self.monitor._record_night(self.solar, self.start)
        end = self.start + timedelta(days=5)
        with patch.object(self.db, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.monitor._record_night(self.solar, end - timedelta(minutes=1))
        self.monitor._record_night(self.solar, end)
        self.assertIn("complete", self.monitor.night_recording)
        self.assertEqual([row["sample_at"] for row in self.samples()],
                         [int(self.start.timestamp()), int(end.timestamp()) - 60])

    def test_missing_power_is_not_zero_or_idle(self):
        self.charger.data.update(status="Ready", power_w=0, power_available=False)
        self.monitor._record_night({"grid_available": False, "p_grid": 0, "p_batt": 0}, self.start)
        later = self.start + timedelta(minutes=1)
        self.charger.data.update(power_available=True, observed_at=later.timestamp())
        self.monitor._record_night({**self.solar, "p_grid": -350, "p_batt": 0, "soc": 0}, later)
        missing, idle = self.samples()
        self.assertEqual(tuple(missing)[1:7], (None, None, None, None, "Ready", "No recommendation"))
        self.assertEqual(tuple(idle)[1:7], (0, 0, 0, 0, "Ready", "Allow scheduled charging"))

    def test_unconfigured_wattpilot_skips_trial(self):
        self.charger.data = {"configured": False}
        self.monitor._record_night(self.solar, self.start)
        self.assertEqual(self.samples(), [])


class SolarMonitorTests(unittest.TestCase):
    def test_battery_sample_retries_after_sqlite_lock_then_stops_for_the_minute(self):
        tracker = Mock()
        write = tracker.database.record_battery_sample
        write.side_effect = [sqlite3.OperationalError("locked"), None]
        monitor = SolarMonitor(tracker, inverter=Mock(), start_thread=False)
        now = datetime(2026, 12, 19, 10, tzinfo=UTC)
        for offset in (0, 2, 4):
            reading = {"soc": 42, "p_batt": 800 + offset, "battery_power_available": True}
            monitor._record_battery(reading, now + timedelta(seconds=offset))
        self.assertEqual(write.call_args_list, [
            call(now, battery_w=800, home_soc=42),
            call(now, battery_w=802, home_soc=42),
        ])

    def test_battery_sample_rate_and_missing_readings(self):
        tracker = Mock()
        monitor = SolarMonitor(tracker, inverter=Mock(), start_thread=False)
        now = datetime(2026, 12, 19, 10, tzinfo=UTC)
        reading = {"soc": 0, "p_batt": 0, "battery_power_available": False}
        monitor._record_battery(reading, now)
        monitor._record_battery(reading, now + timedelta(seconds=2))
        monitor._record_battery({**reading, "soc": None}, now + timedelta(minutes=1))
        tracker.database.record_battery_sample.assert_called_once_with(now, battery_w=None, home_soc=0)

    def test_history_read_failure_marks_cached_totals_until_recovery(self):
        empty = dict.fromkeys(ENERGY_SUMMARY_KEYS)
        recorded = {**empty, "rolling_30d": {"solar_generated_kwh": 12.5}}
        database = Mock()
        database.rolling_summaries.side_effect = (
            sqlite3.OperationalError("database is locked"), recorded,
            sqlite3.OperationalError("database is locked"), empty,
        )
        inverter = Mock()
        inverter.read.return_value = InverterReading(solar_w=500, load_w=500, grid_w=0, battery_w=0)
        tracker = Mock(database=database, update=Mock(return_value={}))
        monitor = SolarMonitor(tracker, inverter=inverter, start_thread=False)
        snapshots = []
        for _ in range(4):
            monitor.poll_once()
            snapshots.append(monitor.snapshot())

        unavailable, fresh, cached, recovered = snapshots
        self.assertTrue(unavailable["history_stale"])
        self.assertIsNone(unavailable["rolling_30d"])
        self.assertNotIn("history_stale", fresh)
        self.assertTrue(cached["history_stale"])
        self.assertFalse(cached["stale"])
        self.assertEqual(cached["rolling_30d"], fresh["rolling_30d"])
        self.assertNotIn("history_stale", recovered)
        self.assertIsNone(recovered["rolling_30d"])


class DeviceProviderTests(DashboardMixin, unittest.TestCase):
    def test_open_dashboard_and_control_requests_track_provider_changes(self):
        car = Mock()
        with (self.app.test_client() as client,
              patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": True})):
            version = client.get("/data").get_json()["dashboard_version"]
            self.assertIn(f'data-dashboard-version="{version}"', client.get("/").get_data(as_text=True))
            with patch.dict(VEHICLES, {"polestar": Provider("New EV", Mock())}):
                self.assertNotEqual(dashboard_config({}, simulation=True).version, version)
            with self.site_config(simulation=False), patch.object(self.runtime, "vehicle", car):
                headers = {"Origin": "http://localhost", "X-Dashboard-Config": "outdated"}
                result = client.post("/vehicle/charge-limit", headers=headers, json={"level": 80})
                self.assertEqual(result.status_code, 403)
                car.request_charge_limit.assert_not_called()

    def test_missing_solar_pauses_history_with_measured_load(self):
        tracker = Mock()
        tracker.database.rolling_summaries.return_value = {}
        provider = Mock()
        provider.read.return_value = InverterReading(solar_w=None, load_w=800, grid_w=300, battery_w=0)
        monitor = SolarMonitor(tracker, inverter=provider, start_thread=False)
        monitor.poll_once()
        tracker.pause.assert_called_once()
        tracker.update.assert_not_called()
        self.assertTrue(monitor.snapshot()["history_paused"])
        self.assertEqual(monitor.snapshot()["p_load"], -800)

    def test_explicit_none_ignores_saved_credentials(self):
        settings = {"VEHICLE_PROVIDER": "none", "CHARGER_PROVIDER": "none", "HEATING_PROVIDER": "none",
                    "WATTPILOT_IP": "example.invalid", "WATTPILOT_PASSWORD": "unused",
                    "POLESTAR_EMAIL": "driver@example.invalid", "POLESTAR_PASSWORD": "unused",
                    "VIESSMANN_CLIENT_ID": "unused"}
        context = DeviceContext(settings, Mock(), Path("."))
        with patch("threading.Thread.start") as start:
            for provider in device_providers(settings).values():
                self.assertIsNone(provider.start(context))
            start.assert_not_called()
        with self.assertRaisesRegex(ValueError, "CHARGER_PROVIDER"):
            device_providers({"CHARGER_PROVIDER": "unregistered"})

    def test_read_only_providers_have_no_controls_or_vendor_aliases(self):
        read_only = Provider("Example", Mock())
        device = Mock()
        device.snapshot.return_value = {"configured": True, "connected": True, "soc": 80}
        with (patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": True}),
              self.site_config(simulation=False, preheat_enabled=True, vehicle=read_only, charger=read_only),
              patch.object(self.runtime, "vehicle", device),
              patch.object(self.runtime, "charger", device),
              patch.object(self.runtime, "monitor", Mock(snapshot=Mock(return_value={"error": "offline"}))),
              self.app.test_client() as client):
            payload = client.get("/data").get_json()
            self.assertEqual(payload["vehicle"]["soc"], 80)
            self.assertFalse(payload["vehicle"]["preheat_allowed"])
            self.assertFalse(payload["vehicle"]["charge_limit_allowed"])
            self.assertFalse(payload["charger"]["mode_allowed"])
            self.assertNotIn("polestar", payload)
            self.assertNotIn("wattpilot", payload)
            self.assertIsNone(payload["night_preview"])
            for path in ("/vehicle/preheat", "/vehicle/charge-limit", "/charger/mode"):
                result = client.post(path, headers=self.control_headers(), json={"level": 80, "mode": "Eco"})
                self.assertEqual(result.status_code, 404)
            device.request_preheat.assert_not_called()
            device.request_charge_limit.assert_not_called()
            device.request_mode.assert_not_called()

    def test_alternate_provider_limits_and_legacy_route_isolation(self):
        provider = Provider("Other EV", Mock(), charge_limits=(65, 75))
        car = Mock()
        car.request_charge_limit.return_value = ("Requested", 202)
        with (patch.dict(self.app.config, {"LOCAL_CONTROLS_LOOPBACK_BIND": True}),
              self.site_config(simulation=False, vehicle=provider),
              patch.object(self.runtime, "vehicle", car),
              self.app.test_client() as client):
            html = client.get("/").get_data(as_text=True)
            self.assertIn("Other EV", html)
            self.assertIn('aria-label="65%"', html)
            self.assertNotIn('aria-label="50%"', html)
            origin = self.control_headers()
            path = "/vehicle/charge-limit"
            self.assertEqual(client.post(path, json={"level": 65}).status_code, 403)
            self.assertEqual(client.post("/polestar/charge-limit", headers=origin, json={"level": 65}).status_code, 404)
            self.assertEqual(client.post(path, headers=origin, json={"level": 80}).status_code, 400)
            self.assertEqual(client.post(path, headers=origin, json={"level": 65}).status_code, 202)
            car.request_charge_limit.assert_called_once_with(65)

    def test_incomplete_balance_pauses_history_and_keeps_solar_reading(self):
        tracker = Mock()
        tracker.database.tariff = EnergyTariff()
        tracker.database.rolling_summaries.return_value = {}
        provider = Mock()
        provider.read.return_value = InverterReading(solar_w=4500, grid_w=300)
        monitor = SolarMonitor(tracker, inverter=provider, start_thread=False)
        monitor.poll_once()
        tracker.pause.assert_called_once()
        tracker.update.assert_not_called()
        with (patch.object(self.runtime, "monitor", monitor),
              self.app.test_client() as client):
            data = client.get("/data").get_json()
            self.assertIsNone(data["p_load_w"])
            self.assertEqual(data["p_load"], "— W")
            self.assertTrue(data["history_paused"])
            self.assertEqual(data["p_pv_w"], 4500)


class ApiAndRouteTests(DashboardMixin, unittest.TestCase):
    def test_storage_errors_are_distinct_from_empty_history(self):
        with (self.app.test_client() as client,
              self.site_config(simulation=False),
              patch.object(self.runtime.database, "connect", side_effect=sqlite3.OperationalError("locked"))):
            for url in ("/history/daily", "/history/charging", "/history/viessmann"):
                response = client.get(url)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_json(), {"error": "History temporarily unavailable."})
            self.assertIn(b"Heating history is temporarily unavailable", client.get("/heating").data)

    def test_power_chart_is_separate_and_simulation_does_not_read_live_history(self):
        with (self.app.test_client() as client,
              patch.object(self.runtime.database, "power_history") as history):
            page = client.get("/").get_data(as_text=True)
            self.assertIn('href="/history/power"', page)
            self.assertNotIn("power_history.js", page)
            chart = client.get("/history/power").get_data(as_text=True)
            self.assertIn("Simulation", chart)
            self.assertIn("power_history.js", chart)
            self.assertIn('"home_soc":', chart)
            self.assertIn('"car_soc":', chart)
            history.assert_not_called()
            with self.site_config(simulation=False):
                history.return_value = [{"time": "2026-12-19T10:00:00+00:00"}]
                self.assertIn(b"No completed readings", client.get("/history/power").data)
                history.side_effect = sqlite3.OperationalError("locked")
                self.assertIn(b"temporarily unavailable", client.get("/history/power").data)

    def test_fetch_data_parses_fronius_responses(self):
        storage_response = Mock()
        storage_response.json.return_value = {
            "Body": {
                "Data": {
                    "0": {
                        "Controller": {
                            "StateOfCharge_Relative": 63.24,
                            "Temperature_Cell": 24.56,
                        }
                    }
                }
            }
        }
        flow_response = Mock()
        flow_response.json.return_value = {
            "Body": {
                "Data": {
                    "Site": {
                        "P_PV": 4100.4,
                        "P_Load": -1250.2,
                        "P_Grid": -800.7,
                        "P_Akku": -2049.5,
                        "rel_SelfConsumption": 80.04,
                    }
                }
            }
        }

        with patch(
            "integrations.inverters.fronius.requests.get", side_effect=[flow_response, storage_response]
        ) as get:
            result = fetch_data(FroniusInverter("inverter.local"))

        self.assertEqual(result["soc"], 63.2)
        self.assertEqual(result["temp"], 24.6)
        self.assertEqual(result["p_pv"], 4100)
        self.assertEqual(result["p_grid"], -801)
        self.assertTrue(result["battery_power_available"])
        self.assertEqual(get.call_count, 2)
        base = "http://inverter.local/solar_api/v1"
        get.assert_any_call(f"{base}/GetStorageRealtimeData.cgi", timeout=3)
        get.assert_any_call(f"{base}/GetPowerFlowRealtimeData.fcgi", timeout=3)

    def test_battery_power_availability_is_independent_of_storage_readings(self):
        storage = Mock()
        storage.json.return_value = {
            "Body": {"Data": {"0": {"Controller": {"StateOfCharge_Relative": 71}}}},
        }
        for raw_power, expected_available in ((None, False), (0, True)):
            with self.subTest(raw_power=raw_power):
                flow = Mock()
                flow.json.return_value = {"Body": {"Data": {"Site": {"P_Akku": raw_power}}}}
                with patch("integrations.inverters.fronius.requests.get", side_effect=[flow, storage]):
                    reading = fetch_data(FroniusInverter("inverter.local"))
                monitor = Mock(snapshot=Mock(return_value=reading))
                with (
                    patch.object(self.runtime, "monitor", monitor),
                    self.app.test_client() as client,
                ):
                    result = client.get("/data").get_json()
                self.assertEqual(result["soc"], 71)
                self.assertEqual(result["p_batt_w"], 0)
                self.assertIs(result["battery_power_available"], expected_available)

    def test_fetch_data_returns_error_when_request_fails(self):
        with patch(
            "integrations.inverters.fronius.requests.get", side_effect=TimeoutError("offline")
        ):
            result = fetch_data(FroniusInverter("inverter.local"))

        self.assertEqual(result, {"error": "offline"})

    def test_format_power_uses_threshold_and_units(self):
        self.assertEqual(format_power(14.9), "0 W")
        self.assertEqual(format_power(-999), "-999 W")
        self.assertEqual(format_power(1_234), "1.23 kW")

    def test_data_route_keeps_signed_watts_and_adds_display_values(self):
        monitor = Mock()
        monitor.snapshot.return_value = {
            "p_pv": 2_500,
            "p_load": -1_250,
            "p_grid": -900,
            "p_batt": -350,
        }

        with (
            patch.object(self.runtime, "monitor", monitor),
            self.app.test_client() as client,
        ):
            response = client.get("/data")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["p_pv_w"], 2_500)
        self.assertEqual(payload["p_pv"], "2.50 kW")
        self.assertEqual(payload["p_grid_w"], -900)
        self.assertEqual(payload["p_grid"], "-900 W")

    def test_manifest_route_serves_install_metadata(self):
        with self.app.test_client() as client:
            response = client.get("/manifest.webmanifest")
            self.addCleanup(response.close)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/manifest+json")
        manifest = response.get_json()
        self.assertEqual(manifest["name"], "Solar Dashboard")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["scope"], "/")
        self.assertEqual(
            {icon["sizes"] for icon in manifest["icons"]},
            {"192x192", "512x512"},
        )

    def test_index_advertises_pwa_and_registration_script(self):
        with self.app.test_client() as client:
            response = client.get("/")

        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('rel="manifest" href="/manifest.webmanifest"', html)
        self.assertIn('rel="apple-touch-icon"', html)
        self.assertIn('name="theme-color"', html)
        self.assertIn('href="/app-assets/pwa.css"', html)
        self.assertIn('src="/app-assets/pwa.js"', html)
        self.assertIn('id="install-app"', html)

    def test_index_separates_outside_temperature_from_heat_pump_card(self):
        with self.app.test_client() as client:
            response = client.get("/")
        html = response.get_data(as_text=True)
        header, content = html.split("</header>", 1)
        self.assertIn('id="outside-temperature-value"', header)
        self.assertNotIn('id="outside-temperature-value"', content)
        self.assertIn('id="viessmann-water"', content)
        self.assertIn('id="viessmann-activity"', content)
        self.assertNotIn('id="viessmann-model"', content)
        self.assertIn('id="viessmann-status" class="viessmann-status" role="status"', content)
        self.assertNotIn('id="viessmann-fetched"', content)
        self.assertNotIn('id="viessmann-power"', content)
        self.assertNotIn('id="viessmann-history"', content)

    def test_index_groups_live_power_devices_and_totals(self):
        with self.app.test_client() as client:
            response = client.get("/")
        html = response.get_data(as_text=True)
        self.assertLess(html.index('id="live-power-heading"'), html.index('id="devices-heading"'))
        self.assertLess(html.index('id="devices-heading"'), html.index('id="energy-totals-heading"'))
        self.assertNotIn('id="energy-period"', html)
        self.assertNotIn("<summary>Energy details</summary>", html)

    def test_energy_table_has_period_rows_and_metric_columns(self):
        with self.app.test_client() as client:
            html = client.get("/").get_data(as_text=True)
            payload = client.get("/data").get_json()
        start = html.index('<table class="energy-table"')
        end = html.index("</table>", start) + len("</table>")
        table = ElementTree.fromstring(html[start:end])
        metrics = (
            ("Solar produced", "kWh", "solar_generated_kwh", "2", "solar-reading"),
            ("Total used", "kWh", "energy_used_kwh", "2", None),
            ("Grid import", "kWh", "energy_imported_kwh", "2", "grid-reading"),
            ("Grid export", "kWh", "energy_exported_kwh", "2", "grid-reading"),
            ("Direct solar", "kWh", "direct_solar_kwh", "2", None),
            ("Self-sufficiency", "%", "self_sufficiency_pct", "1", None),
        )
        range_header, *headers = table.findall("./thead/tr/th[@scope='col']")
        self.assertEqual(range_header.text, "Range")
        for header, (label, unit, _, _, style) in zip(headers, metrics, strict=True):
            self.assertEqual(header.text.strip(), label)
            self.assertEqual(header.find("span").text, unit)
            self.assertEqual(header.get("class"), style)
        ranges = (
            ("rolling_24h", "24 h"), ("rolling_7d", "1 week"), ("rolling_30d", "1 month"),
        )
        for row, (period, label) in zip(table.findall("./tbody/tr"), ranges, strict=True):
            self.assertEqual(row.find("th[@scope='row']").text, label)
            for cell, (_, _, field, digits, style) in zip(row.findall("td"), metrics, strict=True):
                self.assertEqual(cell.get("data-energy-period"), period)
                self.assertEqual(cell.get("data-energy-field"), field)
                self.assertEqual(cell.get("data-energy-digits"), digits)
                self.assertEqual(cell.get("class"), style)
                self.assertIn(field, payload[period])

    def test_tile_diagram_is_inside_live_power(self):
        with self.app.test_client() as client:
            response = client.get("/")
        html = response.get_data(as_text=True)
        live_power = html[html.index('id="live-power-heading"'):html.index('id="devices-heading"')]
        self.assertNotIn('id="mini-flow"', live_power)
        self.assertNotIn('id="power-inputs"', live_power)
        self.assertNotIn('id="power-outputs"', live_power)
        self.assertIn('id="power-diagram" class="diagram-board"', live_power)
        self.assertIn('data-live="false" data-car-active="false"', live_power)
        self.assertIn('id="flow-hub" class="hub-outer"', live_power)
        self.assertNotIn('id="power-heat-pump"', live_power)
        svg_start = live_power.index('<svg id="diagram-flow"')
        svg_end = live_power.index("</svg>", svg_start) + len("</svg>")
        svg = ElementTree.fromstring(live_power[svg_start:svg_end])
        self.assertEqual(svg.get("viewBox"), "0 0 760 760")
        self.assertEqual([child.tag for child in svg], ["g"] * 5)
        self.assertEqual(svg.findall(".//marker"), [])
        for kind in ("solar", "grid", "battery", "house", "car"):
            with self.subTest(kind=kind):
                self.assertIn(f'id="power-{kind}" class="node node--{kind}', live_power)
                link = svg.find(f"./g[@class='{kind}-reading']")
                path = link.find(f"path[@id='track-{kind}']")
                self.assertEqual(path.get("class"), "flow-track")
                self.assertEqual([child.tag for child in link], ["defs", "path", "g", "g"])
                shape = link.find(f"defs/g[@id='flow-dot-shape-{kind}']")
                self.assertEqual([child.tag for child in shape], ["ellipse", "ellipse", "circle"])
                self.assertEqual(shape.find("circle").get("r"), "4.5")
                for direction, points, opacity in (("in", "0;1;1", "1;0;1"), ("out", "0;0;1", "0;1;0")):
                    dot = link.find(f"g[@class='flow-dot flow-dot--{direction}']")
                    self.assertEqual(dot.find("use").get("href"), f"#flow-dot-shape-{kind}")
                    motion = dot.find("animateMotion")
                    path_id = f"#track-{kind}" if direction == "in" else f"#track-{kind}-reverse"
                    self.assertEqual(motion.find("mpath").get("href"), path_id)
                    self.assertEqual(motion.get("keyPoints"), points)
                    self.assertEqual(motion.get("rotate"), "auto")
                    self.assertEqual(dot.find("animate").get("values"), opacity)

    def test_tiles_contain_their_labels_and_readings(self):
        with self.app.test_client() as client:
            html = client.get("/").get_data(as_text=True)
        for kind, label, power in (
            ("solar", "solar-label", "p_pv"), ("house", "house-power-label", "p_load"),
            ("grid", "grid-direction", "p_grid"), ("battery", "battery-direction", "p_batt"),
            ("car", "car-label", "p_car"),
        ):
            with self.subTest(kind=kind):
                tile = html.index(f'<div id="power-{kind}"')
                end = html.index("\n                </div>", tile)
                readout = html[tile:end]
                self.assertIn('<div class="node-readout">', readout)
                self.assertIn(f'<span id="{label}">', readout)
                self.assertIn(f'id="{power}" class="value"', readout)

    def test_battery_tile_shows_power_and_direction_only(self):
        with self.app.test_client() as client:
            html = client.get("/").get_data(as_text=True)
        start = html.index('<div id="power-battery"')
        end = html.index("\n                </div>", start)
        row = html[start:end]
        self.assertIn('id="p_batt"', row)
        self.assertIn('id="battery-direction"', row)
        for id_ in ("soc", "battery-temp", "battery-fill", "battery-stale"):
            self.assertNotIn(f'id="{id_}"', row)

    def test_devices_keep_primary_readings_with_the_title_and_one_summary_below(self):
        with self.app.test_client() as client:
            html = client.get("/").get_data(as_text=True)
        start = html.index('id="devices-heading"')
        end = html.index('id="energy-totals-heading"', start)
        devices = html[start:end]
        self.assertIn('class="dashboard-panel devices-panel" aria-labelledby="devices-heading"', html)
        self.assertIn('<div class="device-list">', devices)
        for id_, primary, fields in (
            ("viessmann-card", "viessmann-water", ("viessmann-activity", "viessmann-window", "viessmann-connect")),
            ("battery-device-card", "battery-device-soc", ("battery-device-temp-value",)),
            ("polestar-card", "polestar-readout",
             ("polestar-card-status", "polestar-preheat-status", "polestar-preheat-announcement")),
            ("wattpilot-energy-card", "wattpilot-mode", ("wattpilot-energy-today", "wattpilot-energy-7d")),
        ):
            with self.subTest(id=id_):
                card_start = devices.index(f'<article id="{id_}"')
                card_end = devices.index("</article>", card_start) + len("</article>")
                markup = devices[card_start:card_end].replace(" hidden>", ' hidden="">').replace(
                    " disabled ", ' disabled="" ',
                )
                card = ElementTree.fromstring(markup)
                self.assertEqual([child.tag for child in card], ["div", "p"])
                header = card.find("div[@class='device-heading']")
                first_tag = "div" if id_ == "polestar-card" else "h3"
                self.assertEqual([child.tag for child in header], [first_tag, "strong"])
                self.assertEqual(header[1].get("id"), primary)
                self.assertEqual(header[1].get("class"), "device-primary")
                if id_ == "polestar-card":
                    self.assertEqual([child.get("id") for child in header[1]], [
                        "polestar-card-range", "polestar-card-soc",
                    ])
                    self.assertEqual([child.tag for child in header[0]], ["h3", "button"])
                    button = header[0].find("button[@id='polestar-preheat-button']")
                    self.assertEqual(button.text, "Preheat")
                    self.assertEqual(button.get("type"), "button")
                    self.assertIn("hidden", button.attrib)
                summary = card.find("p[@class='device-summary supporting-text']")
                self.assertIsNotNone(summary)
                if id_ == "polestar-card":
                    self.assertIsNone(summary.find(".//select"))
                    group = summary.find("span[@id='polestar-limit']")
                    self.assertEqual(group.get("aria-label"), "Charge limit")
                    self.assertEqual([(b.get("value"), b.text, b.get("aria-label")) for b in group.findall("button")],
                                     [(str(level), str(level), f"{level}%") for level in range(50, 101, 10)])
                    self.assertEqual(" ".join("".join(group.itertext()).split()), "50 60 70 80 90 100 %")
                for field in fields:
                    self.assertIsNotNone(summary.find(f".//*[@id='{field}']"))

    def test_pwa_static_assets_are_available(self):
        assets = (
            ("/app-assets/icons/icon-192.png", "image/png"),
            ("/app-assets/icons/icon-512.png", "image/png"),
            ("/app-assets/icons/apple-touch-icon.png", "image/png"),
            ("/app-assets/offline.html", "text/html"),
            ("/app-assets/pwa.css", "text/css"),
            ("/app-assets/pwa.js", "text/javascript"),
        )

        with self.app.test_client() as client:
            for path, mimetype in assets:
                with self.subTest(path=path):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.mimetype, mimetype)
                    response.close()

    def test_service_worker_route_allows_root_scope_and_disables_http_cache(self):
        with self.app.test_client() as client:
            response = client.get("/service-worker.js")
            self.addCleanup(response.close)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/javascript")
        self.assertEqual(response.headers["Service-Worker-Allowed"], "/")
        self.assertIn("no-cache", response.headers["Cache-Control"])
        service_worker = response.get_data(as_text=True)
        self.assertIn('"/app-assets/offline.html"', service_worker)
        self.assertIn('url.pathname === "/data"', service_worker)
        self.assertIn('url.pathname.startsWith("/viessmann/")', service_worker)


class MacLauncherTests(unittest.TestCase):
    def test_launchers_are_executable_and_start_the_dashboard(self):
        project_dir = Path(__file__).parent.parent
        launchers = (
            project_dir / "app_mode" / "macos" / "Start Solar Dashboard.command",
            project_dir
            / "app_mode"
            / "macos"
            / "Start Solar Dashboard Simulation.command",
        )

        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                self.assertTrue(os.access(launcher, os.X_OK))
                script = launcher.read_text()
                self.assertTrue(script.startswith("#!/bin/zsh"))
                self.assertIn("exec uv run python app.py", script)
                self.assertIn('open "$DASHBOARD_URL"', script)

    def test_simulation_launcher_enables_simulation_only(self):
        project_dir = Path(__file__).parent.parent
        live = (
            project_dir / "app_mode" / "macos" / "Start Solar Dashboard.command"
        ).read_text()
        simulation = (
            project_dir
            / "app_mode"
            / "macos"
            / "Start Solar Dashboard Simulation.command"
        ).read_text()

        self.assertNotIn("SIMULATION_MODE=true", live)
        self.assertIn("export SIMULATION_MODE=true", simulation)

    def test_configuration_launcher_runs_wizard(self):
        launcher = (
            Path(__file__).parent.parent
            / "app_mode"
            / "macos"
            / "Configure Solar Dashboard.command"
        )

        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertIn("uv run python scripts/configure.py", launcher.read_text())


class ConfigurationWizardTests(unittest.TestCase):
    def test_night_window_reprompts_and_persists(self):
        values = config_wizard.load_values(config_wizard.EXAMPLE_FILE)
        with patch("builtins.input", side_effect=["y", "22:00", "22:00", "2000", "", "05:30", ""]), \
                patch("builtins.print"):
            schedule = config_wizard.configure_night_schedule(values)
        self.assertEqual(schedule.label, "22:00–05:30 minimum charge of 2 kW")
        content = config_wizard.render_env(values)
        self.assertIn('NIGHT_CHARGING_END="05:30"', content)
        self.assertIn('NIGHT_CHARGING_MIN_W="2000"', content)

    def test_registered_inverter_is_preserved_and_unknown_names_reprompt(self):
        values = {"INVERTER_PROVIDER": "alternate"}
        with (patch.dict(config_wizard.LIVE_INVERTERS, {"alternate": Mock()}),
              patch("builtins.input", side_effect=["", "unknown", ""]) as prompt,
              patch("builtins.print")):
            self.assertFalse(config_wizard.configure_inverter(values))
        self.assertEqual(values["INVERTER_PROVIDER"], "alternate")
        self.assertNotIn("FRONIUS_IP", values)
        self.assertEqual(prompt.call_count, 3)

    def test_validators_reject_invalid_network_and_price_values(self):
        with self.assertRaises(ValueError):
            config_wizard.validate_host("http://192.168.1.10")
        with self.assertRaises(ValueError):
            config_wizard.validate_non_negative_number("-0.1")
        with self.assertRaises(ValueError):
            config_wizard.validate_port("70000")

        self.assertEqual(config_wizard.validate_host("inverter.local"), "inverter.local")
        self.assertEqual(config_wizard.validate_non_negative_number("0.30"), "0.30")
        self.assertEqual(config_wizard.validate_port("8000"), "8000")

    def test_rendered_configuration_quotes_values_and_never_omits_settings(self):
        content = config_wizard.render_env(
            {
                "INVERTER_PROVIDER": "fronius",
                "FRONIUS_IP": "192.168.1.10",
                "WATTPILOT_PASSWORD": 'secret "value"',
                "CURRENCY_SYMBOL": "€",
            }
        )

        self.assertIn('INVERTER_PROVIDER="fronius"', content)
        self.assertIn('FRONIUS_IP="192.168.1.10"', content)
        self.assertIn('WATTPILOT_PASSWORD="secret \\"value\\""', content)
        self.assertIn('CURRENCY_SYMBOL="€"', content)
        for setting in config_wizard.SETTING_ORDER:
            self.assertIn(f"{setting}=", content)

    def test_save_creates_backup_before_replacing_existing_configuration(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_file = Path(temp_dir) / ".env"
            env_file.write_text('FRONIUS_IP="old"\n')

            backup = config_wizard.save_env(
                env_file, 'FRONIUS_IP="192.168.1.10"\n'
            )

            self.assertIsNotNone(backup)
            self.assertEqual(backup.read_text(), 'FRONIUS_IP="old"\n')
            self.assertEqual(env_file.read_text(), 'FRONIUS_IP="192.168.1.10"\n')


if __name__ == "__main__":
    unittest.main()
