import atexit
import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

_IMPORT_TEMP_DIR = tempfile.TemporaryDirectory()
atexit.register(_IMPORT_TEMP_DIR.cleanup)
os.environ["SIMULATION_MODE"] = "true"
os.environ["SIMULATION_DATABASE_PATH"] = str(Path(_IMPORT_TEMP_DIR.name) / "import.db")

import app as dashboard  # noqa: E402
import viessmann  # noqa: E402


def response(payload, status=200):
    result = Mock(status_code=status)
    result.json.return_value = payload
    return result


def feature(name, value, *, key="value", unit=None, device_id="0"):
    return {
        "feature": name, "deviceId": device_id, "isEnabled": True, "isReady": True,
        "properties": {key: {"value": value, "unit": unit}},
    }


class ViessmannMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.token_file = Path(self.temp_dir.name) / "tokens.json"
        self.recorder = Mock()
        self.monitor = viessmann.ViessmannMonitor(
            "client-id", viessmann.DEFAULT_REDIRECT_URI, self.token_file,
            sample_recorder=self.recorder, start_thread=False,
        )

    def authorize_monitor(self, expires_at=None):
        self.monitor.token = {
            "client_id": "client-id", "access_token": "access-token",
            "refresh_token": "refresh-token", "expires_at": expires_at or time.time() + 3600,
        }
        self.monitor.data["authorization_required"] = False

    def test_browser_oauth_uses_pkce_and_persists_tokens_securely(self):
        token_response = response({
            "access_token": "access-token", "refresh_token": "refresh-token", "expires_in": 3600,
        })
        with (patch.object(dashboard, "SIMULATION_MODE", False),
              patch.object(dashboard, "viessmann", self.monitor),
              patch.object(viessmann.requests, "post", return_value=token_response) as post,
              dashboard.app.test_client() as client):
            canonical = client.get("http://127.0.0.1:8000/viessmann/connect")
            self.assertEqual(canonical.location, "http://localhost:8000/viessmann/connect")
            start = client.get(canonical.location)
            query = parse_qs(urlsplit(start.location).query)
            self.assertEqual(query["redirect_uri"], [viessmann.DEFAULT_REDIRECT_URI])
            self.assertEqual(query["scope"], ["IoT User offline_access"])
            self.assertEqual(query["code_challenge_method"], ["S256"])
            state = query["state"][0]
            verifier = self.monitor.pending[state][0]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            self.assertEqual(query["code_challenge"], [challenge.decode().rstrip("=")])

            callback = client.get(
                "/viessmann/callback?" + urlencode({"state": state, "code": "one-time-code"}),
                base_url="http://localhost:8000",
            )
            self.assertEqual(callback.status_code, 302)
            self.assertEqual(callback.location, "/")
            self.assertEqual(post.call_args.kwargs["data"]["code_verifier"], verifier)
            self.assertEqual(self.token_file.stat().st_mode & 0o777, 0o600)
            saved = json.loads(self.token_file.read_text())
            self.assertEqual(saved["refresh_token"], "refresh-token")
            self.assertFalse(self.monitor.snapshot()["authorization_required"])
            self.assertNotIn("access-token", callback.get_data(as_text=True))

            replay = client.get(
                "/viessmann/callback?" + urlencode({"state": state, "code": "one-time-code"}),
                base_url="http://localhost:8000",
            )
            self.assertEqual(replay.status_code, 400)
            self.assertEqual(post.call_count, 1)

        restored = viessmann.ViessmannMonitor(
            "client-id", viessmann.DEFAULT_REDIRECT_URI, self.token_file, start_thread=False,
        )
        self.assertFalse(restored.snapshot()["authorization_required"])

    def test_oauth_rejects_wrong_state_and_remote_clients(self):
        with (patch.object(dashboard, "SIMULATION_MODE", False),
              patch.object(dashboard, "viessmann", self.monitor),
              patch.object(viessmann.requests, "post") as post,
              dashboard.app.test_client() as client):
            client.get("http://localhost:8000/viessmann/connect")
            rejected = client.get(
                "http://localhost:8000/viessmann/callback?state=wrong&code=bad"
            )
            self.assertEqual(rejected.status_code, 400)
            remote = client.get(
                "http://localhost:8000/viessmann/connect", environ_base={"REMOTE_ADDR": "192.0.2.1"}
            )
            self.assertEqual(remote.status_code, 403)
            post.assert_not_called()

    def test_cancelling_reconnect_preserves_existing_authorization(self):
        self.authorize_monitor()
        self.monitor.target = {"model": "Vitocal"}
        state, _ = self.monitor.begin_authorization()
        self.monitor.finish_authorization(state, state, None, denied=True)
        with patch.object(self.monitor, "_features", return_value=[
            feature("heating.compressors.0", True, key="active"),
        ]):
            self.monitor.poll_once()
        self.assertTrue(self.monitor.snapshot()["connected"])
        self.recorder.assert_called_once()
        self.assertIs(self.recorder.call_args.args[1].tzinfo, UTC)

    def test_cancelling_first_authorization_still_prompts_to_connect(self):
        state, _ = self.monitor.begin_authorization()
        self.monitor.finish_authorization(state, state, None, denied=True)
        self.assertTrue(self.monitor.snapshot()["authorization_required"])
        self.assertIn("cancelled", self.monitor.snapshot()["message"])

    def test_poll_discovers_heating_and_records_supported_readings(self):
        self.authorize_monitor()
        installations = response({"data": [{"id": 123, "gateways": [{"serial": "gateway", "devices": [
            {"id": "gateway-device", "deviceType": "tcu"},
            {"id": "0", "deviceType": "heating", "modelId": "Vitocal 300-G"},
        ]}]}]})
        features = response({"data": [
            feature("heating.dhw.sensors.temperature.dhwCylinder", 47.2, unit="celsius"),
            feature("heating.sensors.temperature.outside", 0, unit="celsius"),
            feature("heating.circuits.1.sensors.temperature.supply", 32.4, unit="celsius"),
            feature("heating.compressors.0", True, key="active"),
            feature("heating.dhw.charging", False, key="active"),
            feature("heating.power.consumption.current", 1.25, unit="kilowatt"),
            feature("heating.power.consumption.total", [3.5, 2.5], key="day", unit="kilowattHour"),
            feature("heating.power.consumption.heating", [2.2, 1.8], key="day", unit="kilowattHour"),
            feature("heating.power.consumption.summary.dhw", 1.3, key="currentDay", unit="kilowattHour"),
            feature("heating.compressors.0.power.consumption.dhw.week", 7.5, unit="kilowattHour"),
            feature("heating.dhw.sensors.temperature.dhwCylinder", 99, unit="celsius",
                    device_id="other"),
        ]})
        with patch.object(viessmann.requests, "get", side_effect=[installations, features]) as get:
            self.monitor.poll_once()
        snapshot = self.monitor.snapshot()
        self.assertTrue(snapshot["connected"])
        self.assertEqual(snapshot["model"], "Vitocal 300-G")
        self.assertEqual(snapshot["hot_water_temp_c"], 47.2)
        self.assertEqual(snapshot["outside_temp_c"], 0)
        self.assertEqual(snapshot["supply_temp_c"], 32.4)
        self.assertEqual(snapshot["power_w"], 1250)
        self.assertEqual(snapshot["energy_today_kwh"], 3.5)
        self.assertEqual(snapshot["heating_today_kwh"], 2.2)
        self.assertEqual(snapshot["hot_water_today_kwh"], 1.3)
        self.assertEqual(snapshot["compressor_hot_water_week_kwh"], 7.5)
        self.assertTrue(snapshot["compressor_active"])
        self.assertFalse(snapshot["hot_water_charging"])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["params"], {"includeDevicesFeatures": "true"})
        self.recorder.assert_called_once()

    def test_hot_water_schedule_uses_site_time_and_returns_the_next_start(self):
        zone = ZoneInfo("Europe/Vienna")
        entries = {"mon": [
            {"start": "13:00", "end": "24:00", "mode": "normal"},
            {"start": "07:00", "end": "08:00", "mode": "normal"},
            {"start": "not a time", "end": "15:00"},
        ]}
        schedule = feature("heating.dhw.schedule", entries, key="entries")
        schedule["properties"]["active"] = {"value": True}
        stats = feature("heating.compressors.0.statistics", 4570.5, key="hours", unit="hour")
        stats["properties"]["starts"] = {"value": 3812}
        features = [schedule, stats, feature("heating.dhw.temperature.main", 50, unit="celsius")]
        now = datetime(2026, 12, 7, 7, 15, tzinfo=UTC)
        snapshot = viessmann.ViessmannMonitor.parse_features(features, now=now, site_zone=zone)
        self.assertEqual(snapshot["hot_water_target_c"], 50)
        self.assertEqual(snapshot["hot_water_next_window"], {
            "weekday": "Mon", "start": "2026-12-07T13:00:00+01:00",
            "end": "2026-12-08T00:00:00+01:00",
        })
        self.assertEqual(snapshot["compressor_hours"], 4570.5)
        self.assertEqual(snapshot["compressor_starts"], 3812)

        schedule["properties"]["active"]["value"] = False
        self.assertIsNone(viessmann.ViessmannMonitor.parse_features(
            features, now=now, site_zone=zone,
        )["hot_water_next_window"])

    def test_schedule_skips_nonexistent_times_and_keeps_overnight_windows(self):
        zone = ZoneInfo("Europe/Vienna")
        entries = {
            "sun": [{"start": "02:30", "end": "04:00"}],
            "mon": [{"start": "23:00", "end": "01:00"}],
        }
        now = datetime(2026, 3, 29, 0, 0, tzinfo=UTC)
        window = viessmann.next_hot_water_window(entries, now, zone)
        self.assertEqual(window["start"], "2026-03-30T23:00:00+02:00")
        self.assertEqual(window["end"], "2026-03-31T01:00:00+02:00")
        following = viessmann.next_hot_water_window(entries, datetime(2026, 3, 31, tzinfo=UTC), zone)
        self.assertEqual(following["start"], "2026-04-05T02:30:00+02:00")

    def test_refreshes_and_persists_rotated_token(self):
        self.authorize_monitor(expires_at=time.time() - 1)
        with (patch.object(viessmann.requests, "post", return_value=response({
            "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600,
        })) as post, patch.object(viessmann.requests, "get", return_value=response({"data": []}))):
            self.monitor._api_get("/equipment/installations")
        self.assertEqual(post.call_args.kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(json.loads(self.token_file.read_text())["refresh_token"], "new-refresh")

    def test_invalid_refresh_requires_reconnection_without_repeated_requests(self):
        self.authorize_monitor(expires_at=time.time() - 1)
        with (patch.object(viessmann.requests, "post", return_value=response(
            {"error": "invalid_grant"}, 400
        )) as post, patch.object(viessmann.requests, "get") as get):
            self.monitor.poll_once()
            self.monitor.poll_once()
        self.assertTrue(self.monitor.snapshot()["authorization_required"])
        self.assertEqual(post.call_count, 1)
        get.assert_not_called()

    def test_gateway_feature_fallback_uses_the_heating_device(self):
        self.authorize_monitor()
        self.monitor.target = {
            "installation_id": "1", "gateway_serial": "2", "device_id": "0", "model": "300-G",
        }
        denied = response({"statusCode": 402, "errorType": "PACKAGE_NOT_PAID_FOR"}, 402)
        available = response({"data": [feature("heating.compressors.0", False, key="active")]})
        with patch.object(viessmann.requests, "get", side_effect=[
            denied, available, available,
        ]) as get:
            self.monitor.poll_once()
            self.monitor.poll_once()
        self.assertTrue(self.monitor.snapshot()["connected"])
        self.assertFalse(self.monitor.snapshot()["compressor_active"])
        self.assertEqual(get.call_count, 3)
        self.assertNotIn("/devices/", get.call_args_list[0].args[0])
        for call in get.call_args_list[1:]:
            self.assertIn("/devices/0/features", call.args[0])

    def test_multiple_compressors_and_unknown_power_remain_distinct(self):
        readings = viessmann.ViessmannMonitor.parse_features([
            feature("heating.compressors.0", False, key="active"),
            feature("heating.compressors.1", True, key="active"),
            feature("heating.power.consumption.current", 2.0, unit="unknown"),
        ])
        self.assertTrue(readings["compressor_active"])
        self.assertIsNone(readings["power_w"])

    def test_package_error_is_visible_and_missing_features_are_not_zero(self):
        self.authorize_monitor()
        self.monitor.target = {
            "installation_id": "1", "gateway_serial": "2", "device_id": "0", "model": "300-G",
        }
        denied = response({"statusCode": 402, "errorType": "PACKAGE_NOT_PAID_FOR"}, 402)
        with patch.object(viessmann.requests, "get", return_value=denied):
            self.monitor.poll_once()
        self.assertFalse(self.monitor.snapshot()["connected"])
        self.assertIn("PACKAGE_NOT_PAID_FOR", self.monitor.snapshot()["message"])
        self.recorder.assert_not_called()
        readings = viessmann.ViessmannMonitor.parse_features([])
        self.assertIsNone(readings["power_w"])
        self.assertIsNone(readings["compressor_active"])

    def test_rate_limit_waits_until_server_reset(self):
        self.authorize_monitor()
        self.monitor.target = {
            "installation_id": "1", "gateway_serial": "2", "device_id": "0", "model": "300-G",
        }
        denied = response({"statusCode": 429, "extendedPayload": {
            "limitReset": int((time.time() + 7200) * 1000),
        }}, 429)
        with patch.object(viessmann.requests, "get", return_value=denied) as get:
            delay = self.monitor.poll_once()
            self.monitor.poll_once()
        self.assertGreater(delay, 7000)
        self.assertEqual(get.call_count, 1)
        self.assertIn("limit reached", self.monitor.snapshot()["message"])


class ViessmannHistoryTests(unittest.TestCase):
    ENERGY_INTERVAL = {
        "used_wh": 500, "exported_wh": 250, "imported_wh": 0,
        "solar_generated_wh": 800, "solar_local_wh": 550, "direct_solar_wh": 300,
    }

    def test_hourly_history_compares_recorded_solar_with_observed_activity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db")
            hour = datetime(2026, 11, 22, 12)
            interval = {
                "used_wh": 500, "exported_wh": 250, "imported_wh": 150,
                "solar_generated_wh": 800, "solar_local_wh": 550, "direct_solar_wh": 300,
            }
            db.add_interval(interval, hour + timedelta(minutes=5))
            db.add_interval(interval, hour + timedelta(minutes=10))
            db.add_wattpilot_energy(275, hour + timedelta(minutes=5))
            db.add_wattpilot_energy(450, hour + timedelta(minutes=10))
            db.add_wattpilot_energy(100, hour + timedelta(minutes=40))
            db.record_viessmann_sample({
                "power_w": 1500, "compressor_active": True, "hot_water_charging": False,
            }, hour + timedelta(minutes=5))
            db.record_viessmann_sample({
                "power_w": 0, "compressor_active": False, "hot_water_charging": True,
            }, hour + timedelta(minutes=10))
            db.record_viessmann_sample({
                "compressor_active": True,
            }, hour + timedelta(minutes=15))
            history = db.viessmann_hourly_history(now=hour + timedelta(minutes=30))
        self.assertEqual(len(history), 24)
        self.assertIsNone(history[-2]["solar_kwh"])
        self.assertIsNone(history[-2]["charged_kwh"])
        self.assertEqual(history[-1]["solar_kwh"], 1.6)
        self.assertEqual(history[-1]["exported_kwh"], 0.5)
        self.assertEqual(history[-1]["imported_kwh"], 0.3)
        self.assertEqual(history[-1]["charged_kwh"], 0.725)
        self.assertEqual(history[-1]["average_power_w"], 750)
        self.assertEqual(history[-1]["compressor_samples"], 3)
        self.assertEqual(history[-1]["compressor_active_samples"], 2)
        self.assertEqual(history[-1]["hot_water_active_samples"], 1)
        self.assertEqual(history[-1]["space_heating_samples"], 2)
        self.assertEqual(history[-1]["space_heating_active_samples"], 1)

    def test_weekly_profile_averages_only_paired_completed_hours(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db")
            now = datetime(2026, 11, 22, 13, 30)
            interval = {
                "used_wh": 500, "exported_wh": 250, "imported_wh": 0,
                "solar_generated_wh": 800, "solar_local_wh": 550, "direct_solar_wh": 300,
            }
            yesterday = datetime(2026, 11, 21, 12)
            today = datetime(2026, 11, 22, 12)
            db.add_interval(interval, yesterday)
            db.add_interval(interval, today)
            db.add_interval(interval, today + timedelta(minutes=5))
            db.add_interval(interval, now)
            db.record_viessmann_sample({"power_w": 1000, "compressor_active": True}, yesterday)
            db.record_viessmann_sample({"power_w": 2000, "compressor_active": False}, today)
            db.record_viessmann_sample({"power_w": 2000, "compressor_active": True},
                                       today + timedelta(minutes=5))
            db.record_viessmann_sample({"power_w": 5000}, now)
            db.add_interval(interval, today - timedelta(days=2))
            db.record_viessmann_sample({"power_w": 5000}, today - timedelta(days=3))
            db.add_interval(interval, today - timedelta(days=3, hours=1))
            db.record_viessmann_sample({"power_w": 5000}, today - timedelta(days=4, hours=1))
            profile = dashboard.viessmann_hourly_profile(db.viessmann_hourly_history(now, count=169))
        noon = profile[12]
        self.assertEqual(noon["solar_kwh"], 1.2)
        self.assertEqual(noon["exported_kwh"], 0.375)
        self.assertEqual(noon["paired_hours"], 2)
        self.assertAlmostEqual(noon["average_power_w"], 1666.7)
        self.assertEqual(noon["compressor_active_samples"], 2)
        self.assertIsNone(profile[13]["solar_kwh"])
        self.assertEqual(profile[13]["paired_hours"], 0)
        self.assertIsNone(profile[13]["average_power_w"])

    def test_export_rankings_ignore_hours_missing_meter_buckets(self):
        zone = ZoneInfo("Europe/Vienna")
        now = datetime(2026, 12, 7, 14, 30, tzinfo=zone)
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db", site_zone=zone)
            for days_ago in (1, 2):
                noon = now.replace(hour=12, minute=0) - timedelta(days=days_ago)
                full_hour = noon + timedelta(hours=1)
                db.record_viessmann_sample({"hot_water_charging": False}, noon)
                db.record_viessmann_sample({"hot_water_charging": False}, full_hour)
                db.add_interval({**self.ENERGY_INTERVAL, "exported_wh": 250}, noon)
                for bucket in range(12):
                    db.add_interval(
                        {**self.ENERGY_INTERVAL, "exported_wh": 40},
                        full_hour + timedelta(minutes=bucket * 5),
                    )
            history = db.viessmann_hourly_history(now, count=169)
        with (patch.object(dashboard, "heating_hours", return_value=history),
              dashboard.app.test_client() as client):
            page = client.get("/heating").get_data(as_text=True)
            raw_profile = client.get("/history/viessmann").get_json()["hourly_profile"]
        self.assertIn("13:00 <small>(2 recorded hours)", page)
        self.assertIn("0.48 kWh average", page)
        self.assertNotIn("12:00 <small>(2 recorded hours)", page)
        self.assertEqual(raw_profile[12]["exported_kwh"], 0.25)

    def test_wattpilot_legacy_migration_uses_recording_zone_and_preserves_totals(self):
        zone = ZoneInfo("Europe/Vienna")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "legacy.db"
            with sqlite3.connect(path) as connection:
                connection.execute("PRAGMA user_version = 1")
                connection.execute("""
                    CREATE TABLE wattpilot_energy_intervals
                    (bucket_start TEXT PRIMARY KEY, energy_wh REAL NOT NULL DEFAULT 0)
                """)
                connection.executemany("INSERT INTO wattpilot_energy_intervals VALUES (?, ?)", [
                    ("2026-12-06T22:55:00", 100),       # Before Vienna midnight.
                    ("2026-12-06T23:10:00", 250),       # After Vienna midnight.
                    ("2026-12-07T10:05:00", 2000),      # Legacy UTC-server wall time.
                    ("2026-12-07T10:05:00+00:00", 250), # Same bucket, already UTC.
                    ("2026-12-07T11:05:00", 900),       # After the queried time.
                ])
            db = dashboard.EnergyDatabase(path, site_zone=zone, legacy_wattpilot_zone=UTC)
            db.add_wattpilot_energy(500, datetime(2026, 12, 7, 11, 5, tzinfo=zone))
            db = dashboard.EnergyDatabase(path, site_zone=zone, legacy_wattpilot_zone=zone)
            now = datetime(2026, 12, 7, 10, 45, tzinfo=UTC)
            hours = db.viessmann_hourly_history(now, count=2)
            self.assertEqual([hour["charged_kwh"] for hour in hours], [None, 2.75])
            self.assertEqual(hours[1]["hour"], "2026-12-07T11:00:00+01:00")
            self.assertEqual(db.wattpilot_energy_summary(now), {
                "energy_today_kwh": 3.0, "energy_7d_kwh": 3.1,
            })

    def test_repeated_site_hour_keeps_both_occurrences_separate(self):
        zone = ZoneInfo("Europe/Vienna")
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db", site_zone=zone)
            first = datetime(2026, 10, 25, 0, 10, tzinfo=UTC)
            second = first + timedelta(hours=1)
            db.add_interval(self.ENERGY_INTERVAL, first)
            db.add_interval(self.ENERGY_INTERVAL, second)
            db.record_viessmann_sample({"compressor_active": True}, first)
            db.record_viessmann_sample({"compressor_active": False}, second)
            with db.connect() as connection:
                connection.execute("PRAGMA user_version = 1")
                connection.execute("""
                    INSERT INTO wattpilot_energy_intervals (bucket_start, energy_wh) VALUES (?, ?)
                """, ("2026-10-25T02:10:00", 350))
            db = dashboard.EnergyDatabase(db.path, site_zone=zone, legacy_wattpilot_zone=zone)
            db.add_wattpilot_energy(200, first)
            db.add_wattpilot_energy(300, second)
            db.add_wattpilot_energy(500, datetime(2026, 10, 25, 3, 0))
            hours = db.viessmann_hourly_history(second + timedelta(hours=1), count=3)
            totals = db.wattpilot_energy_summary(second + timedelta(hours=1))
        self.assertEqual(hours[0]["hour"], "2026-10-25T02:00:00+02:00")
        self.assertEqual(hours[1]["hour"], "2026-10-25T02:00:00+01:00")
        self.assertEqual([hour["solar_kwh"] for hour in hours[:2]], [0.8, 0.8])
        self.assertEqual([hour["compressor_active_samples"] for hour in hours[:2]], [1, 0])
        self.assertEqual([hour["charged_kwh"] for hour in hours], [0.2, 0.3, 0.5])
        self.assertEqual(totals["energy_today_kwh"], 1.35)

    def test_spring_forward_skips_nonexistent_site_hour(self):
        zone = ZoneInfo("Europe/Vienna")
        now = datetime(2026, 3, 29, 1, 15, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db", site_zone=zone)
            hours = db.viessmann_hourly_history(now, count=2)
        self.assertEqual([hour["hour"] for hour in hours], [
            "2026-03-29T01:00:00+01:00", "2026-03-29T03:00:00+02:00",
        ])

    def test_solar_integration_uses_elapsed_time_when_site_clock_falls_back(self):
        zone = ZoneInfo("Europe/Vienna")
        first = datetime(2026, 10, 25, 2, 59, 59, tzinfo=zone)
        second = datetime(2026, 10, 25, 2, tzinfo=zone, fold=1)
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db", site_zone=zone)
            tracker = dashboard.DailyEnergyTracker(db)
            tracker.update(-7200, -3600, 7200, 0, now=first)
            result = tracker.update(-7200, -3600, 7200, 0, now=second)
        self.assertEqual(result["solar_generated_today_kwh"], 0.002)

    def test_legacy_timestamps_are_converted_once_without_losing_data(self):
        zone = ZoneInfo("Europe/Vienna")
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "legacy.db"
            db = dashboard.EnergyDatabase(path, site_zone=zone)
            with db.connect() as connection:
                connection.execute("PRAGMA user_version = 0")
                connection.execute(
                    "INSERT INTO energy_intervals (bucket_start, solar_generated_wh) VALUES (?, ?)",
                    ("2026-11-22T12:00:00", 800),
                )
                connection.execute("INSERT INTO viessmann_samples VALUES (?, ?, ?, ?)",
                                   ("2026-11-22T12:00:01", 1, 0, None))
            db = dashboard.EnergyDatabase(path, site_zone=zone)
            dashboard.EnergyDatabase(path, site_zone=UTC)
            with db.connect() as connection:
                bucket = connection.execute("SELECT bucket_start FROM energy_intervals").fetchone()
                sample = connection.execute("SELECT sample_at FROM viessmann_samples").fetchone()
            now = datetime(2026, 11, 22, 12, 30, tzinfo=zone)
            hour = db.viessmann_hourly_history(now, count=1)[0]
            rolling = db.rolling_summaries(now)["rolling_24h"]
        self.assertEqual(bucket[0], "2026-11-22T11:00:00+00:00")
        self.assertEqual(sample[0], "2026-11-22T11:00:01+00:00")
        self.assertEqual(hour["solar_kwh"], 0.8)
        self.assertEqual(hour["compressor_active_samples"], 1)
        self.assertEqual(rolling["solar_generated_kwh"], 0.8)

    def test_viessmann_status_remains_available_during_inverter_outage(self):
        solar = Mock()
        solar.snapshot.return_value = {"error": "Inverter unavailable"}
        monitor = Mock()
        monitor.snapshot.return_value = {"configured": True, "authorization_required": True}
        with (patch.object(dashboard, "SIMULATION_MODE", False),
              patch.object(dashboard, "solar_monitor", solar),
              patch.object(dashboard, "viessmann", monitor),
              dashboard.app.test_client() as client):
            payload = client.get("/data").get_json()
        self.assertEqual(payload["error"], "Inverter unavailable")
        self.assertTrue(payload["viessmann"]["authorization_required"])

    def test_simulation_serves_hourly_and_weekly_comparisons(self):
        with dashboard.app.test_client() as client:
            payload = client.get("/history/viessmann").get_json()
        self.assertEqual(len(payload["hours"]), 24)
        self.assertEqual(len(payload["hourly_profile"]), 24)
        self.assertEqual(payload["hourly_profile"][12]["paired_hours"], 7)

    def test_heating_page_marks_matches_and_shows_compressor_counters(self):
        with dashboard.app.test_client() as client:
            response = client.get("/heating")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        html = response.get_data(as_text=True)
        self.assertEqual(html.count('<time datetime="'), 24)
        self.assertIn("Same-hour match", html)
        self.assertIn("Typical export windows", html)
        self.assertIn("3167.5 h", html)
        self.assertIn("1843", html)

    def test_real_heating_page_uses_saved_history_even_if_viessmann_offline(self):
        zone = ZoneInfo("Europe/Vienna")
        now = datetime(2026, 12, 7, 11, 45, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as temp_dir:
            db = dashboard.EnergyDatabase(Path(temp_dir) / "energy.db", site_zone=zone)
            monitor = Mock()
            monitor.snapshot.return_value = {"configured": False, "connected": False, "compressor_hours": 20}
            hours = db.viessmann_hourly_history(now)
            with (patch.object(dashboard, "SIMULATION_MODE", False),
                  patch.object(dashboard, "viessmann", monitor),
                  patch.object(dashboard, "heating_hours", return_value=hours),
                  dashboard.app.test_client() as client):
                index = client.get("/").get_data(as_text=True)
                self.assertIn('href="/heating">Heating history</a>', index)
                html = client.get("/heating").get_data(as_text=True)
                self.assertIn("No readings recorded", html)
                self.assertIn("Last reported totals", html)
                earlier = now - timedelta(minutes=10)
                db.record_viessmann_sample({"hot_water_charging": True}, earlier)
                db.add_interval({**self.ENERGY_INTERVAL, "imported_wh": 390}, earlier)
                db.add_wattpilot_energy(765, earlier.astimezone(zone).replace(tzinfo=None))
                hours[:] = db.viessmann_hourly_history(now)
                html = client.get("/heating").get_data(as_text=True)
        self.assertIn("Same-hour match", html)
        self.assertIn("0.39", html)
        self.assertIn("0.77", html)


if __name__ == "__main__":
    unittest.main()
