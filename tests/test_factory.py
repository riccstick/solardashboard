"""Exercise dashboard startup without connecting to any hardware."""

import asyncio
import os
import runpy
import tempfile
import threading
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import app
from core.devices import Provider


class FactoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.start = self.enterContext(patch("threading.Thread.start"))

    def test_import_does_not_read_settings_or_start_a_dashboard(self):
        # Before the factory, tests had to work around this behavior:
        # Importing app.py normally starts the hardware monitor threads. Simulation mode
        # keeps unit tests hermetic and avoids network access.
        with (patch("dotenv.load_dotenv") as load,
              patch("dotenv.main.DotEnv") as values,
              patch("sqlite3.connect", side_effect=AssertionError("Unexpected SQLite connection"))):
            namespace = runpy.run_path(app.__file__)
        self.assertIn("create_app", namespace)
        load.assert_not_called()
        values.assert_not_called()
        self.start.assert_not_called()

    def test_default_settings_honor_process_overrides_without_mutating_environment(self):
        saved = {"SIMULATION_MODE": "false", "CURRENCY_SYMBOL": "USD", "EMPTY": None}
        with (patch.dict(os.environ, {"SIMULATION_MODE": "true"}, clear=True),
              patch("app.DotEnv.dict", return_value=saved)):
            site = app.create_app(instance_path=self.directory)
            self.assertEqual(dict(os.environ), {"SIMULATION_MODE": "true"})
        runtime = site.extensions["solar_dashboard"]
        self.assertTrue(runtime.config.simulation)
        self.assertEqual(runtime.database.tariff.currency, "USD")
        self.start.assert_not_called()

    def test_interpolation_uses_process_values_before_file_defaults(self):
        source = StringIO("SITE=old\nDATABASE_PATH=${SITE}/solar.db\n")
        with (patch.dict(os.environ, {"SITE": "new"}, clear=True),
              patch("dotenv.main.DotEnv._get_stream") as stream):
            stream.return_value.__enter__.return_value = source
            self.assertEqual(app.load_settings()["DATABASE_PATH"], "new/solar.db")
            self.assertEqual(dict(os.environ), {"SITE": "new"})

    def test_disabled_dotenv_never_opens_file(self):
        with (patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "YES"}, clear=True),
              patch("app.DotEnv") as dotenv):
            self.assertEqual(app.load_settings(), dict(os.environ))
            dotenv.assert_not_called()

    def test_old_tab_cannot_control_another_vehicle_after_restart(self):
        old = app.create_app({"POLESTAR_VIN": "TEST-A"}, instance_path=self.directory)
        current = app.create_app({"POLESTAR_VIN": "TEST-B"}, instance_path=self.directory)
        current.config["LOCAL_CONTROLS_LOOPBACK_BIND"] = True
        client = current.test_client()
        previous = old.test_client().get("/data").get_json()["dashboard_version"]
        version = client.get("/data").get_json()["dashboard_version"]
        self.assertNotEqual(previous, version)
        runtime = current.extensions["solar_dashboard"]
        with patch.object(runtime.vehicle, "request_charge_limit", return_value=("OK", 202)) as send:
            for path in ("/vehicle/charge-limit", "/polestar/charge-limit"):
                for headers in ({}, {"X-Dashboard-Config": previous}):
                    response = client.post(path, headers={"Origin": "http://localhost", **headers},
                                           json={"level": 70})
                    self.assertEqual(response.status_code, 403)
            send.assert_not_called()
            response = client.post("/vehicle/charge-limit", json={"level": 70}, headers={
                "Origin": "http://localhost", "X-Dashboard-Config": version,
            })
            self.assertEqual(response.status_code, 202)
            send.assert_called_once_with(70)

    def test_independent_simulation_and_live_apps(self):
        with patch("app.load_settings", side_effect=AssertionError("Unexpected environment read")):
            demo = app.create_app({
                "INVERTER_PROVIDER": "simulation", "NIGHT_CHARGING_END": "05:00",
                "SITE_TIMEZONE": "Europe/Vienna",
            }, instance_path=self.directory / "demo")
            self.start.assert_not_called()
            live = app.create_app({
                "CHARGER_PROVIDER": "none", "HEATING_PROVIDER": "none",
                "VEHICLE_PROVIDER": "none", "SITE_TIMEZONE": "UTC",
            }, instance_path=self.directory / "live")
        self.start.assert_called_once()
        first = demo.extensions["solar_dashboard"]
        second = live.extensions["solar_dashboard"]
        self.assertIsNot(first.monitor, second.monitor)
        self.assertEqual(first.database.path, self.directory / "demo" / "simulation.db")
        self.assertEqual(second.database.path, self.directory / "live" / "solar_dashboard.db")
        self.assertEqual(first.database.site_zone.key, "Europe/Vienna")
        self.assertEqual(second.database.site_zone.key, "UTC")
        self.assertNotEqual(first.config.version, second.config.version)
        self.assertIsNone(second.monitor.charger)
        self.assertIs(second.monitor.tracker.database, second.database)
        for site, runtime in ((live, second), (demo, first)):
            client = site.test_client()
            data = client.get("/data").get_json()
            self.assertEqual(data["dashboard_version"], runtime.config.version)
            self.assertEqual("polestar" in data, runtime.config.simulation)
            self.assertIn(runtime.config.schedule.label, client.get("/").get_data(as_text=True))
            self.assertEqual(client.get("/viessmann/connect").status_code, 404)
        self.assertFalse(live.test_client().get("/data").get_json()["vehicle"]["configured"])

    def test_live_devices_share_storage_but_external_server_cannot_send_controls(self):
        site = app.create_app({
            "WATTPILOT_IP": "charger.invalid", "WATTPILOT_PASSWORD": "fake",
            "POLESTAR_EMAIL": "demo@example.invalid", "POLESTAR_PASSWORD": "fake",
            "VIESSMANN_CLIENT_ID": "demo", "NIGHT_CHARGING_END": "03:30",
        }, instance_path=self.directory)
        runtime = site.extensions["solar_dashboard"]
        self.assertEqual(self.start.call_count, 4)
        self.assertIs(runtime.monitor.charger, runtime.charger)
        self.assertIs(runtime.charger.database, runtime.database)
        self.assertIs(runtime.monitor.schedule, runtime.config.schedule)
        self.assertEqual(runtime.heat_pump.token_file, self.directory / "viessmann_tokens.json")
        with patch.object(runtime.vehicle, "request_preheat") as request:
            response = site.test_client().post("/vehicle/preheat", headers={
                "Origin": "http://localhost", "X-Dashboard-Config": runtime.config.version,
            })
            self.assertEqual(response.status_code, 403)
            request.assert_not_called()

    def test_failed_provider_rolls_back_devices_already_started(self):
        closed = []
        charger, vehicle = Mock(), Mock()
        charger.close.side_effect = lambda: closed.append("charger")
        vehicle.close.side_effect = lambda: closed.append("vehicle")
        failure = Mock(side_effect=RuntimeError("heating startup failed"))
        with (patch.dict(app.CHARGERS, {"wattpilot": Provider("Charger", lambda ctx: charger)}),
              patch.dict(app.VEHICLES, {"polestar": Provider("Car", lambda ctx: vehicle)}),
              patch.dict(app.HEATING, {"viessmann": Provider("Heating", failure)}),
              self.assertRaisesRegex(RuntimeError, "heating startup failed")):
            app.create_app({}, instance_path=self.directory)
        self.assertEqual(closed, ["vehicle", "charger"])

    def test_launcher_closes_runtime_on_server_failure(self):
        with (patch("app.load_settings", return_value={}), patch("app.create_app") as create,
              self.assertRaisesRegex(OSError, "port busy")):
            create.return_value.run.side_effect = OSError("port busy")
            app.main()
        create.return_value.extensions["solar_dashboard"].close.assert_called_once_with()

    def test_direct_launcher_only_enables_local_controls_for_loopback(self):
        for host, allowed in (("127.0.0.1", True), ("0.0.0.0", False)):
            settings = {"HOST": host, "PORT": "8001", "SIMULATION_MODE": "true",
                        "SIMULATION_DATABASE_PATH": str(self.directory / "demo.db")}
            with (self.subTest(host=host), patch("app.load_settings", return_value=settings),
                  patch("flask.Flask.run", autospec=True) as run):
                app.main()
                site = run.call_args.args[0]
                self.assertIs(site.config["LOCAL_CONTROLS_LOOPBACK_BIND"], allowed)
                self.assertEqual(run.call_args.kwargs["host"], host)
                self.assertEqual(run.call_args.kwargs["port"], 8001)
                self.assertFalse(run.call_args.kwargs["use_reloader"])
        self.start.assert_not_called()


class MonitorLifecycleTests(unittest.TestCase):
    def test_shutdown_and_route_failure_stop_all_real_worker_threads(self):
        settings = {
            "WATTPILOT_IP": "charger.invalid", "WATTPILOT_PASSWORD": "fake",
            "POLESTAR_EMAIL": "demo@example.invalid", "POLESTAR_PASSWORD": "fake",
            "VIESSMANN_CLIENT_ID": "demo",
        }
        for fail in (False, True):
            with self.subTest(route_failure=fail), tempfile.TemporaryDirectory() as directory:
                ready = {name: threading.Event() for name in (
                    "solar-monitor", "viessmann-monitor", "wattpilot-monitor", "polestar-monitor",
                )}
                workers = {}

                def poll():
                    thread = threading.current_thread()
                    workers[thread.name] = thread
                    ready[thread.name].set()
                    return 300

                async def poll_async(self):
                    poll()
                    await asyncio.sleep(10)

                def register(*args, **kwargs):
                    for event in ready.values():
                        self.assertTrue(event.wait(timeout=3))
                    if fail:
                        raise RuntimeError("route failure")

                with (patch("app.SolarMonitor.poll_once", side_effect=poll),
                      patch("integrations.heating.viessmann.ViessmannMonitor.poll_once", side_effect=poll),
                      patch("integrations.vehicles.polestar.PolestarMonitor._poll_loop", poll_async),
                      patch("integrations.chargers.wattpilot.WattpilotMonitor._connection_loop", poll_async),
                      patch("app.register_views", side_effect=register)):
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, "route failure"):
                            app.create_app(settings, instance_path=directory)
                    else:
                        runtime = app.create_app(settings, instance_path=directory).extensions["solar_dashboard"]
                        runtime.close()
                        runtime.close()
                self.assertEqual(workers.keys(), ready.keys())
                for worker in workers.values():
                    self.assertFalse(worker.is_alive(), worker.name)
