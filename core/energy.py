"""Integrate measured power into daily totals and five-minute intervals."""

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from site_time import as_utc


class DailyEnergyTracker:
    """Integrate realtime power samples into local daily energy totals."""

    def __init__(self, database, legacy_state_file=None):
        self.database = database
        self.legacy_state_file = Path(legacy_state_file) if legacy_state_file else None
        self.lock = threading.Lock()
        self.day = datetime.now(self.database.site_zone).date().isoformat()
        self.used_wh = 0.0
        self.exported_wh = 0.0
        self.imported_wh = 0.0
        self.solar_generated_wh = 0.0
        self.solar_local_wh = 0.0
        self.direct_solar_wh = 0.0
        self.last_sample_at = None
        self.last_used_w = None
        self.last_export_w = None
        self.last_import_w = None
        self.last_solar_w = None
        self.last_solar_local_w = None
        self.last_direct_solar_w = None
        self.last_saved_at = None
        self._load()

    def _load(self):
        state = self.database.load_day(self.day)
        if state is None and self.legacy_state_file:
            try:
                legacy = json.loads(self.legacy_state_file.read_text())
                if legacy.get("day") == self.day:
                    state = legacy
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

        if state:
            self.used_wh = max(0.0, float(state.get("used_wh", 0)))
            self.exported_wh = max(0.0, float(state.get("exported_wh", 0)))
            self.imported_wh = max(0.0, float(state.get("imported_wh", 0)))
            self.solar_generated_wh = max(0.0, float(state.get("solar_generated_wh", 0)))
            self.solar_local_wh = max(0.0, float(state.get("solar_local_wh", 0)))
            self.direct_solar_wh = max(0.0, float(state.get("direct_solar_wh", 0)))

    def _state(self):
        return {
            "day": self.day,
            "used_wh": self.used_wh,
            "exported_wh": self.exported_wh,
            "imported_wh": self.imported_wh,
            "solar_generated_wh": self.solar_generated_wh,
            "solar_local_wh": self.solar_local_wh,
            "direct_solar_wh": self.direct_solar_wh,
        }

    def _save(self, now):
        self.database.save_day(self._state(), now)
        self.last_saved_at = now

    def pause(self):
        """Do not integrate across a missing grid or site load sample."""
        with self.lock:
            self.last_sample_at = None

    def update(self, load_w, grid_w, pv_w, battery_w, now=None):
        now = as_utc(now or datetime.now(UTC), self.database.site_zone)
        used_w = abs(float(load_w))
        exported_w = max(0.0, -float(grid_w))
        imported_w = max(0.0, float(grid_w))
        solar_w = max(0.0, float(pv_w))
        battery_charging_w = max(0.0, -float(battery_w))
        solar_local_w = min(solar_w, max(0.0, solar_w - exported_w))
        direct_solar_w = min(used_w, max(0.0, solar_w - exported_w - battery_charging_w))

        with self.lock:
            today = now.astimezone(self.database.site_zone).date().isoformat()
            if today != self.day:
                self.day = today
                self.used_wh = 0.0
                self.exported_wh = 0.0
                self.imported_wh = 0.0
                self.solar_generated_wh = 0.0
                self.solar_local_wh = 0.0
                self.direct_solar_wh = 0.0
                self.last_sample_at = None

            if self.last_sample_at is not None:
                elapsed_seconds = (now - self.last_sample_at).total_seconds()
                # Do not estimate across long periods where no samples arrived.
                if 0 < elapsed_seconds <= 10:
                    interval = {
                        "used_wh": ((self.last_used_w + used_w) / 2) * elapsed_seconds / 3600,
                        "exported_wh": ((self.last_export_w + exported_w) / 2) * elapsed_seconds / 3600,
                        "imported_wh": ((self.last_import_w + imported_w) / 2) * elapsed_seconds / 3600,
                        "solar_generated_wh": ((self.last_solar_w + solar_w) / 2) * elapsed_seconds / 3600,
                        "solar_local_wh": ((self.last_solar_local_w + solar_local_w) / 2) * elapsed_seconds / 3600,
                        "direct_solar_wh": ((self.last_direct_solar_w + direct_solar_w) / 2) * elapsed_seconds / 3600,
                    }
                    self.used_wh += interval["used_wh"]
                    self.exported_wh += interval["exported_wh"]
                    self.imported_wh += interval["imported_wh"]
                    self.solar_generated_wh += interval["solar_generated_wh"]
                    self.solar_local_wh += interval["solar_local_wh"]
                    self.direct_solar_wh += interval["direct_solar_wh"]
                    try:
                        self.database.add_interval(interval, now)
                    except sqlite3.Error:
                        pass

            self.last_sample_at = now
            self.last_used_w = used_w
            self.last_export_w = exported_w
            self.last_import_w = imported_w
            self.last_solar_w = solar_w
            self.last_solar_local_w = solar_local_w
            self.last_direct_solar_w = direct_solar_w

            if self.last_saved_at is None or (now - self.last_saved_at).total_seconds() >= 30:
                try:
                    self._save(now)
                except (OSError, sqlite3.Error):
                    pass

            self_sufficiency = None
            if self.used_wh > 0:
                self_sufficiency = max(0.0, min(100.0, 100 * (1 - self.imported_wh / self.used_wh)))

            self_consumption = None
            if self.solar_generated_wh > 0:
                self_consumption = 100 * self.solar_local_wh / self.solar_generated_wh

            return {
                "energy_used_today_kwh": round(self.used_wh / 1000, 3),
                "energy_exported_today_kwh": round(self.exported_wh / 1000, 3),
                "energy_imported_today_kwh": round(self.imported_wh / 1000, 3),
                "self_sufficiency_today_pct": round(self_sufficiency, 1) if self_sufficiency is not None else None,
                "solar_generated_today_kwh": round(self.solar_generated_wh / 1000, 3),
                "direct_solar_today_kwh": round(self.direct_solar_wh / 1000, 3),
                "self_consumption_today_pct": round(self_consumption, 1) if self_consumption is not None else None,
                "estimated_value_today": self.database.tariff.solar_value(self.solar_local_wh, self.exported_wh),
                "currency_symbol": self.database.tariff.currency,
            }
