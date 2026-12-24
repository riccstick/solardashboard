"""Local Wattpilot charger and mode controls."""

import asyncio
import sqlite3
import threading
import time
from collections import deque
from datetime import UTC, datetime

from core.inverter import numeric
from core.workers import AsyncWorker
from site_time import five_minute_start, site_timezone


class WattpilotMonitor:
    """Share one local Wattpilot connection between telemetry and mode changes."""

    CAR_STATES = {1: "Not connected", 2: "Charging", 3: "Ready", 4: "Complete"}
    MODES = {3: "Standard", 4: "Eco", 5: "Next trip"}
    MODE_TIMEOUT = 6

    def __init__(self, host, password, database, *, site_zone=None, on_sample=None):
        self.host = host
        self.password = password
        self.database = database
        self.site_zone = site_zone or site_timezone(None)
        self.on_sample = on_sample
        self.lock = threading.Lock()
        self.connection = None
        self.mode_pending = False
        self.last_energy_sample_at = None
        self.last_power_w = 0
        self.pending_energy_wh = {}
        self.pending_sessions = deque()
        self.history_stale = False
        self.data = {"configured": bool(host and password), "connected": False}
        self._worker = AsyncWorker("wattpilot-monitor", self._connection_loop)
        if self.data["configured"]:
            self._worker.start()

    def close(self):
        self._worker.close()

    async def _connection_loop(self):
        from wattpilot_api import Wattpilot

        while True:
            charger = Wattpilot(self.host, self.password, connect_timeout=8, init_timeout=8,
                                auto_reconnect=False)
            power_observed_at = None

            def observe_power(name, value):
                nonlocal power_observed_at
                # Only nrg carries measured power. Polls and mode updates read cached values.
                if name == "nrg":
                    power_observed_at = datetime.now(self.site_zone)

            try:
                charger.on_property_change(observe_power)
                await charger.connect()
                while charger.connected:
                    power = numeric(charger.power)
                    snapshot = {
                        "configured": True,
                        "connected": True,
                        "name": charger.name or "Wattpilot",
                        "status": self.CAR_STATES.get(charger.car_connected, "Unknown"),
                        "mode": self.MODES.get(charger.mode, "Unknown"),
                        "power_w": round((power or 0) * 1000),
                        "power_available": power is not None,
                        "session_energy_kwh": round(float(charger.energy_counter_since_start or 0) / 1000, 3),
                        "total_energy_kwh": round(float(charger.energy_counter_total or 0) / 1000, 1),
                        "current_a": round(sum(float(value or 0) for value in (
                            charger.amps1, charger.amps2, charger.amps3
                        )), 1),
                    }
                    now = datetime.now(UTC)
                    with self.lock:
                        if power_observed_at is not None:
                            snapshot["observed_at"] = power_observed_at.timestamp()
                            if self.on_sample is not None:
                                self.on_sample(self.data, snapshot, power_observed_at)
                        self.connection = (asyncio.get_running_loop(), charger)
                        self.data = snapshot
                    # Keep SQLite lock waits off the WebSocket loop. Mode confirmations
                    # can update self.data while the worker records this sample.
                    recorded = await asyncio.to_thread(self._record_history, snapshot.copy(), now)
                    with self.lock:
                        self.history_stale = not recorded
                    await asyncio.sleep(1)
            except Exception as error:
                with self.lock:
                    self.data = {
                        "configured": True,
                        "connected": False,
                        "error": str(error),
                    }
            finally:
                with self.lock:
                    self.connection = None
                    self.data["connected"] = False
                try:
                    await charger.disconnect()
                except Exception:
                    pass
            await asyncio.sleep(10)

    def request_mode(self, mode):
        from wattpilot_api.models import LoadMode

        target = {"Eco": LoadMode.ECO, "Standard": LoadMode.DEFAULT}[mode]
        with self.lock:
            if not self.connection or not self.data["connected"]:
                return "Wattpilot unavailable.", 503
            if self.mode_pending:
                return "Mode change already in progress.", 409
            loop, charger = self.connection
            self.mode_pending = True

        # The WebSocket belongs to the monitor loop, not the Flask request thread.
        deadline = time.monotonic() + self.MODE_TIMEOUT
        try:
            future = asyncio.run_coroutine_threadsafe(self._change_mode(charger, target, deadline), loop)
            try:
                return future.result(timeout=self.MODE_TIMEOUT + 1)
            except TimeoutError:
                future.cancel()
                return "Wattpilot mode not confirmed.", 504
        except Exception:
            return "Could not change Wattpilot mode.", 502
        finally:
            with self.lock:
                self.mode_pending = False

    async def _change_mode(self, charger, target, deadline):
        from wattpilot_api.exceptions import ConnectionError as WattpilotConnectionError
        from websockets.exceptions import ConnectionClosed

        # Never replay a queued command after a disconnect or a stalled loop.
        if not self.connection or self.connection[1] is not charger or not charger.connected:
            return "Wattpilot unavailable.", 503
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "Wattpilot mode change expired.", 504
        if charger.mode not in (3, 4):
            return "Current mode cannot be switched here.", 409
        async with asyncio.timeout(remaining):
            if charger.mode != target:
                try:
                    await charger.set_mode(target)
                except (OSError, WattpilotConnectionError, ConnectionClosed):
                    # Delivery is uncertain. Let the next live reading resolve it without resending.
                    return "Wattpilot mode not confirmed.", 504
            # set_mode only sends the command. Wait for the charger's reported mode.
            while charger.connected and charger.mode != target:
                await asyncio.sleep(0.1)
            with self.lock:
                if not self.connection or self.connection[1] is not charger or not charger.connected:
                    # The charger may have applied the command before disconnecting.
                    return "Wattpilot mode not confirmed.", 504
                self.data["mode"] = self.MODES[charger.mode]
            return "Mode confirmed.", 200

    def _record_history(self, snapshot, now):
        self._queue_energy(snapshot, now)
        self._queue_session(snapshot, now.astimezone().replace(tzinfo=None))
        # A successful database call commits one item. Never replay that item if
        # another write fails, and let either queue drain independently.
        try:
            for bucket in list(self.pending_energy_wh):
                self.database.add_wattpilot_energy(self.pending_energy_wh[bucket], bucket)
                del self.pending_energy_wh[bucket]
        except sqlite3.Error:
            pass
        try:
            while self.pending_sessions:
                self.database.record_charging(*self.pending_sessions[0])
                self.pending_sessions.popleft()
        except sqlite3.Error:
            pass
        return not self.pending_energy_wh and not self.pending_sessions

    def _queue_session(self, snapshot, local_time):
        # Compact consecutive readings without moving a session's start or stop.
        if self.pending_sessions:
            previous, _ = self.pending_sessions[-1]
            charging = snapshot.get("status") == "Charging"
            if charging == (previous.get("status") == "Charging"):
                if charging:
                    for field in ("power_w", "session_energy_kwh"):
                        previous[field] = max(previous.get(field, 0), snapshot.get(field, 0))
                    if snapshot.get("mode") is not None:
                        previous["mode"] = snapshot["mode"]
                return
        self.pending_sessions.append((snapshot.copy(), local_time))

    def _queue_energy(self, snapshot, now):
        power_w = snapshot["power_w"] if snapshot.get("status") == "Charging" else 0
        previous_at, previous_w = self.last_energy_sample_at, self.last_power_w
        # Advance even if the write fails so the next interval uses adjacent readings.
        self.last_energy_sample_at = now
        self.last_power_w = power_w
        if previous_at is not None:
            elapsed = (now - previous_at).total_seconds()
            if 0 < elapsed <= 10:
                energy_wh = ((previous_w + power_w) / 2) * elapsed / 3600
                if energy_wh > 0:
                    bucket = five_minute_start(now, self.site_zone)
                    self.pending_energy_wh[bucket] = self.pending_energy_wh.get(bucket, 0) + energy_wh

    def telemetry(self):
        with self.lock:
            snapshot = dict(self.data, mode_pending=self.mode_pending)
            if self.history_stale:
                snapshot["history_stale"] = True
        return snapshot

    def snapshot(self):
        snapshot = self.telemetry()
        try:
            snapshot.update(self.database.wattpilot_energy_summary())
        except sqlite3.Error:
            # Missing totals render as unavailable without hiding live device readings.
            snapshot["history_stale"] = True
        return snapshot
