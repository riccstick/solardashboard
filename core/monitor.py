"""Collect site power, integrate energy and record optional night samples."""

import sqlite3
import threading
from datetime import UTC, datetime

import night_charging
from core.inverter import Inverter
from core.workers import PollingWorker

ENERGY_SUMMARY_KEYS = ("rolling_24h", "rolling_7d", "rolling_30d")


def fetch_data(provider: Inverter):
    """Keep a failed reading from stopping the background monitor."""
    try:
        return provider.read().as_snapshot()
    except Exception as error:
        return {"error": str(error) or type(error).__name__}


class SolarMonitor:
    """Collect inverter data continuously, independently of browser polling."""

    def __init__(self, tracker, interval=2, *, inverter: Inverter, charger=None,
                 schedule=night_charging.DEFAULT_SCHEDULE, start_thread=True):
        self.tracker = tracker
        self.schedule = schedule
        self.inverter = inverter
        self.charger = charger
        self.last_night_minute = None
        self.pending_night_samples = []
        self.night_recording = None
        self.interval = interval
        self.lock = threading.Lock()
        self.data = {"error": "Waiting for the first inverter reading"}
        self.last_battery_minute = None
        self._worker = PollingWorker("solar-monitor", self._poll)
        if start_thread:
            self._worker.start()

    def close(self):
        self._worker.close()

    def _record_battery(self, snapshot, now):
        minute = now.replace(second=0, microsecond=0)
        if minute == self.last_battery_minute:
            return
        watts = snapshot.get("p_batt") if snapshot.get("battery_power_available") else None
        if watts is None and snapshot["soc"] is None:
            return
        try:
            self.tracker.database.record_battery_sample(minute, battery_w=watts, home_soc=snapshot["soc"])
        except sqlite3.Error:
            return
        self.last_battery_minute = minute

    def _queue_night_sample(self, solar, charger, now, stamp):
        # Bound the queue even if SQLite stays unavailable for the whole trial.
        if self.pending_night_samples and stamp >= self.pending_night_samples[0][0] + night_charging.NIGHT_TRIAL_SECONDS:
            return
        local = now.astimezone(self.tracker.database.site_zone)
        recommendation = night_charging.preview({**solar, "charger": charger}, local, schedule=self.schedule)
        if recommendation is None:
            return
        # Never persist dashboard fallbacks as measured watts or SOC.
        if "error" in solar or solar.get("stale"):
            solar = {}
        if not charger.get("connected") or not night_charging.fresh(charger, now):
            charger = {}
        elif not charger.get("power_available", True):
            charger["power_w"] = None
        grid = solar.get("p_grid") if solar.get("grid_available") else None
        battery = solar.get("p_batt") if solar.get("battery_power_available") else None
        self.pending_night_samples.append((
            stamp, max(0, grid) if grid is not None else None, battery, solar.get("soc"),
            charger.get("power_w"), charger.get("status"), recommendation["action"], recommendation["reason"],
        ))

    def _record_night(self, solar, now):
        if self.charger is None:
            return
        stamp = int(now.replace(second=0, microsecond=0).timestamp())
        if stamp != self.last_night_minute:
            try:
                charger = dict(self.charger.telemetry())
            except Exception:
                # Retry this minute without blocking solar polling or queued database writes.
                self.night_recording = "Charger readings unavailable. Retrying."
            else:
                self._queue_night_sample(solar, charger, now, stamp)
                self.last_night_minute = stamp
        if not self.pending_night_samples:
            return
        try:
            end = self.tracker.database.record_night_samples(self.pending_night_samples)
        except sqlite3.Error:
            self.night_recording = "Recording failed. Retrying."
            return
        last = self.pending_night_samples[-1][0]
        self.pending_night_samples.clear()
        if stamp < end:
            local = datetime.fromtimestamp(last, self.tracker.database.site_zone)
            self.night_recording = f"Last sample: {local:%Y-%m-%d %H:%M} (site time)."
        else:
            self.night_recording = "Five-day recording complete."
            self.charger = None

    def _poll(self):
        self.poll_once()
        return self.interval

    def poll_once(self):
        """Collect one reading, using a single writer even when multiple browsers are open."""
        snapshot = fetch_data(self.inverter)
        now = datetime.now(UTC)
        self._record_night(snapshot, now)
        with self.lock:
            previous = dict(self.data)

        if "error" in snapshot:
            self.tracker.pause()
            if "p_pv" in previous:
                previous.update({
                    "stale": True,
                    "warning": snapshot["error"],
                    "last_attempt_at": datetime.now().isoformat(),
                })
                snapshot = previous
        else:
            # Record only fresh device readings, before the display's stale fallback.
            self._record_battery(snapshot, now)
            if snapshot["soc"] is None and previous.get("soc") is not None:
                snapshot["soc"] = previous["soc"]
                snapshot["temp"] = previous.get("temp")
                snapshot["storage_stale"] = True

            if snapshot["grid_available"] and snapshot["load_available"] and snapshot["solar_available"]:
                snapshot.update(self.tracker.update(
                    snapshot["p_load"], snapshot["p_grid"],
                    snapshot["p_pv"], snapshot["p_batt"],
                ))
            else:
                self.tracker.pause()
                snapshot["history_paused"] = True
                snapshot["currency_symbol"] = self.tracker.database.tariff.currency

            try:
                snapshot.update(self.tracker.database.rolling_summaries())
            except sqlite3.Error as error:
                snapshot["warning"] = f"History unavailable: {error}"
                snapshot["history_stale"] = True
                snapshot.update({key: previous.get(key) for key in ENERGY_SUMMARY_KEYS})
            snapshot["stale"] = False
            snapshot["last_success_at"] = datetime.now().isoformat()

        snapshot["night_recording"] = self.night_recording
        with self.lock:
            self.data = snapshot

    def snapshot(self):
        with self.lock:
            return dict(self.data)
