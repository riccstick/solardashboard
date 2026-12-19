import asyncio
import json
import os
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, url_for

import night_charging
from polestar_preheat import start_climate_once
from power_history import read_power_history, simulated_power_history
from site_time import as_utc, hourly_bounds, site_timezone
from viessmann import DEFAULT_REDIRECT_URI, ViessmannError, ViessmannMonitor, next_hot_water_window

load_dotenv()

app = Flask(__name__)
APP_MODE_DIR = Path(app.root_path) / "app_mode" / "pwa"

SIMULATION_MODE = os.environ.get("SIMULATION_MODE", "false").lower() in {"1", "true", "yes", "on"}
FRONIUS_IP = os.environ.get("FRONIUS_IP", "192.168.1.142")
STORAGE_API = f"http://{FRONIUS_IP}/solar_api/v1/GetStorageRealtimeData.cgi"
POWERFLOW_API = f"http://{FRONIUS_IP}/solar_api/v1/GetPowerFlowRealtimeData.fcgi"
ENERGY_STATE_FILE = Path(app.instance_path) / "daily_energy.json"
if SIMULATION_MODE:
    DATABASE_FILE = Path(os.environ.get(
        "SIMULATION_DATABASE_PATH", Path(app.instance_path) / "simulation.db"
    ))
else:
    DATABASE_FILE = Path(os.environ.get(
        "DATABASE_PATH", Path(app.instance_path) / "solar_dashboard.db"
    ))
ELECTRICITY_PRICE_PER_KWH = float(os.environ.get("ELECTRICITY_PRICE_PER_KWH", "0.30"))
FEED_IN_TARIFF_PER_KWH = float(os.environ.get("FEED_IN_TARIFF_PER_KWH", "0.08"))
CURRENCY_SYMBOL = os.environ.get("CURRENCY_SYMBOL", "€")
WATTPILOT_IP = os.environ.get("WATTPILOT_IP")
WATTPILOT_PASSWORD = os.environ.get("WATTPILOT_PASSWORD")
POLESTAR_EMAIL = os.environ.get("POLESTAR_EMAIL")
POLESTAR_PASSWORD = os.environ.get("POLESTAR_PASSWORD")
POLESTAR_VIN = os.environ.get("POLESTAR_VIN")
POLESTAR_PREHEAT_ENABLED = (os.environ.get("POLESTAR_PREHEAT_ENABLED", "").strip().lower() or "true") in {
    "1", "true", "yes", "on",
}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
VIESSMANN_CLIENT_ID = os.environ.get("VIESSMANN_CLIENT_ID", "")
VIESSMANN_REDIRECT_URI = os.environ.get("VIESSMANN_REDIRECT_URI") or DEFAULT_REDIRECT_URI
SITE_TIMEZONE = site_timezone(os.environ.get("SITE_TIMEZONE"))
WATTPILOT_LEGACY_ZONE = site_timezone(os.environ.get("WATTPILOT_LEGACY_TIMEZONE"))
ENERGY_SUMMARY_KEYS = ("rolling_24h", "rolling_7d", "rolling_30d")
SOLAR_BUCKETS_PER_HOUR = 12
NIGHT_TRIAL_SECONDS = 5 * 86400


def wattpilot_bucket_start(moment, zone=SITE_TIMEZONE):
    utc = as_utc(moment, zone)
    return utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0)


class EnergyDatabase:
    """Persist daily energy totals and Wattpilot charging sessions in SQLite."""

    def __init__(self, path, *, site_zone=SITE_TIMEZONE, legacy_wattpilot_zone=WATTPILOT_LEGACY_ZONE):
        self.path = Path(path)
        self.site_zone = site_zone
        self.legacy_wattpilot_zone = legacy_wattpilot_zone
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def connect(self, *, timeout=10):
        connection = sqlite3.connect(self.path, timeout=timeout)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self):
        with self.connect() as connection:
            connection.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS daily_energy (
                    day TEXT PRIMARY KEY,
                    used_wh REAL NOT NULL DEFAULT 0,
                    exported_wh REAL NOT NULL DEFAULT 0,
                    imported_wh REAL NOT NULL DEFAULT 0,
                    solar_generated_wh REAL NOT NULL DEFAULT 0,
                    solar_local_wh REAL NOT NULL DEFAULT 0,
                    direct_solar_wh REAL NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS charging_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    energy_kwh REAL NOT NULL DEFAULT 0,
                    max_power_w INTEGER NOT NULL DEFAULT 0,
                    mode TEXT,
                    charger_name TEXT
                );
                CREATE INDEX IF NOT EXISTS charging_sessions_started_at
                    ON charging_sessions(started_at);
                CREATE TABLE IF NOT EXISTS energy_intervals (
                    bucket_start TEXT PRIMARY KEY,
                    used_wh REAL NOT NULL DEFAULT 0,
                    exported_wh REAL NOT NULL DEFAULT 0,
                    imported_wh REAL NOT NULL DEFAULT 0,
                    solar_generated_wh REAL NOT NULL DEFAULT 0,
                    solar_local_wh REAL NOT NULL DEFAULT 0,
                    direct_solar_wh REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS wattpilot_energy_intervals (
                    bucket_start TEXT PRIMARY KEY,
                    energy_wh REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS battery_samples (
                    sample_at INTEGER PRIMARY KEY,
                    battery_w REAL,
                    home_soc REAL,
                    car_soc REAL
                );
                CREATE TABLE IF NOT EXISTS night_charging_samples (
                    sample_at INTEGER PRIMARY KEY,
                    grid_import_w REAL,
                    battery_w REAL,
                    home_soc REAL,
                    car_w REAL,
                    car_status TEXT,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS viessmann_samples (
                    sample_at TEXT PRIMARY KEY,
                    compressor_active INTEGER,
                    hot_water_charging INTEGER,
                    power_w REAL
                );
            """)
            self._migrate_history_timestamps(connection)

    def _migrate_history_timestamps(self, connection):
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            for table, key in (("energy_intervals", "bucket_start"),
                               ("viessmann_samples", "sample_at")):
                rows = connection.execute(f"SELECT {key} FROM {table}").fetchall()
                updates = []
                for (stamp,) in rows:
                    # Legacy wall times have no offset. A repeated hour uses the
                    # first occurrence because the original keys cannot separate it.
                    converted = as_utc(datetime.fromisoformat(stamp), self.site_zone).isoformat()
                    if converted != stamp:
                        updates.append((converted, stamp))
                connection.executemany(f"UPDATE {table} SET {key} = ? WHERE {key} = ?", updates)
        if version < 2:
            self._migrate_wattpilot_buckets(connection)
            connection.execute("PRAGMA user_version = 2")

    def _migrate_wattpilot_buckets(self, connection):
        columns = connection.execute("PRAGMA table_info(wattpilot_energy_intervals)").fetchall()
        if not any(row["name"] == "ambiguous_wh" for row in columns):
            connection.execute("""
                ALTER TABLE wattpilot_energy_intervals ADD COLUMN ambiguous_wh REAL NOT NULL DEFAULT 0
            """)
        rows = connection.execute("""
            SELECT bucket_start, energy_wh, ambiguous_wh FROM wattpilot_energy_intervals
        """).fetchall()
        for stamp, energy_wh, ambiguous_wh in rows:
            moment = datetime.fromisoformat(stamp)
            converted = as_utc(moment, self.legacy_wattpilot_zone).isoformat()
            if converted == stamp:
                continue
            if moment.tzinfo is None:
                wall_time = moment.replace(tzinfo=self.legacy_wattpilot_zone)
                if wall_time.utcoffset() != wall_time.replace(fold=1).utcoffset():
                    # Keep these Wh in the totals, but do not assign them to a timeline hour.
                    ambiguous_wh = energy_wh
            connection.execute("""
                INSERT INTO wattpilot_energy_intervals (bucket_start, energy_wh, ambiguous_wh)
                VALUES (?, ?, ?)
                ON CONFLICT(bucket_start) DO UPDATE SET
                    energy_wh = energy_wh + excluded.energy_wh,
                    ambiguous_wh = ambiguous_wh + excluded.ambiguous_wh
            """, (converted, energy_wh, ambiguous_wh))
            connection.execute("DELETE FROM wattpilot_energy_intervals WHERE bucket_start = ?", (stamp,))

    def load_day(self, day):
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM daily_energy WHERE day = ?", (day,)).fetchone()
            return dict(row) if row else None

    def save_day(self, state, now):
        with self.connect() as connection:
            connection.execute("""
                INSERT INTO daily_energy (
                    day, used_wh, exported_wh, imported_wh, solar_generated_wh,
                    solar_local_wh, direct_solar_wh, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    used_wh=excluded.used_wh,
                    exported_wh=excluded.exported_wh,
                    imported_wh=excluded.imported_wh,
                    solar_generated_wh=excluded.solar_generated_wh,
                    solar_local_wh=excluded.solar_local_wh,
                    direct_solar_wh=excluded.direct_solar_wh,
                    updated_at=excluded.updated_at
            """, (
                state["day"], state["used_wh"], state["exported_wh"],
                state["imported_wh"], state["solar_generated_wh"],
                state["solar_local_wh"], state["direct_solar_wh"], now.isoformat(),
            ))

    def add_interval(self, values, now):
        now = as_utc(now, self.site_zone)
        bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        with self.connect() as connection:
            connection.execute("""
                INSERT INTO energy_intervals (
                    bucket_start, used_wh, exported_wh, imported_wh,
                    solar_generated_wh, solar_local_wh, direct_solar_wh
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bucket_start) DO UPDATE SET
                    used_wh=used_wh + excluded.used_wh,
                    exported_wh=exported_wh + excluded.exported_wh,
                    imported_wh=imported_wh + excluded.imported_wh,
                    solar_generated_wh=solar_generated_wh + excluded.solar_generated_wh,
                    solar_local_wh=solar_local_wh + excluded.solar_local_wh,
                    direct_solar_wh=direct_solar_wh + excluded.direct_solar_wh
            """, (
                bucket.isoformat(), values["used_wh"], values["exported_wh"],
                values["imported_wh"], values["solar_generated_wh"],
                values["solar_local_wh"], values["direct_solar_wh"],
            ))

    @staticmethod
    def _summary(values):
        used_wh = float(values.get("used_wh") or 0)
        imported_wh = float(values.get("imported_wh") or 0)
        solar_wh = float(values.get("solar_generated_wh") or 0)
        solar_local_wh = float(values.get("solar_local_wh") or 0)
        exported_wh = float(values.get("exported_wh") or 0)
        self_sufficiency = 100 * (1 - imported_wh / used_wh) if used_wh else None
        self_consumption = 100 * solar_local_wh / solar_wh if solar_wh else None
        return {
            "energy_used_kwh": round(used_wh / 1000, 3),
            "energy_exported_kwh": round(exported_wh / 1000, 3),
            "energy_imported_kwh": round(imported_wh / 1000, 3),
            "solar_generated_kwh": round(solar_wh / 1000, 3),
            "direct_solar_kwh": round(float(values.get("direct_solar_wh") or 0) / 1000, 3),
            "self_sufficiency_pct": round(max(0, min(100, self_sufficiency)), 1)
                if self_sufficiency is not None else None,
            "self_consumption_pct": round(self_consumption, 1)
                if self_consumption is not None else None,
            "estimated_value": round(
                solar_local_wh / 1000 * ELECTRICITY_PRICE_PER_KWH
                + exported_wh / 1000 * FEED_IN_TARIFF_PER_KWH, 2
            ),
        }

    def rolling_summaries(self, now=None):
        now = as_utc(now or datetime.now(UTC), self.site_zone)
        cutoff_24h = (now - timedelta(hours=24)).isoformat()
        today = now.astimezone(self.site_zone).date()
        columns = """
            COUNT(*) AS sample_count,
            COALESCE(SUM(used_wh), 0) AS used_wh,
            COALESCE(SUM(exported_wh), 0) AS exported_wh,
            COALESCE(SUM(imported_wh), 0) AS imported_wh,
            COALESCE(SUM(solar_generated_wh), 0) AS solar_generated_wh,
            COALESCE(SUM(solar_local_wh), 0) AS solar_local_wh,
            COALESCE(SUM(direct_solar_wh), 0) AS direct_solar_wh
        """
        with self.connect() as connection:
            last_24h = connection.execute(
                f"SELECT {columns} FROM energy_intervals WHERE bucket_start BETWEEN ? AND ?",
                (cutoff_24h, now.isoformat()),
            ).fetchone()
            summaries = {"rolling_24h": self._summary(dict(last_24h)) if last_24h["sample_count"] else None}
            for key, days in (("rolling_7d", 7), ("rolling_30d", 30)):
                first_day = today - timedelta(days=days - 1)
                row = connection.execute(
                    f"SELECT {columns} FROM daily_energy WHERE day BETWEEN ? AND ?",
                    (first_day.isoformat(), today.isoformat()),
                ).fetchone()
                summaries[key] = self._summary(dict(row)) if row["sample_count"] else None
        return summaries

    def record_charging(self, snapshot, now):
        with self.connect(timeout=0.5) as connection:
            session = connection.execute(
                "SELECT id FROM charging_sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            is_charging = snapshot.get("status") == "Charging"
            if is_charging and session is None:
                cursor = connection.execute("""
                    INSERT INTO charging_sessions
                        (started_at, energy_kwh, max_power_w, mode, charger_name)
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    now.isoformat(), snapshot.get("session_energy_kwh", 0),
                    snapshot.get("power_w", 0), snapshot.get("mode"), snapshot.get("name"),
                ))
                session_id = cursor.lastrowid
            elif session is not None:
                session_id = session["id"]
            else:
                return

            connection.execute("""
                UPDATE charging_sessions SET
                    energy_kwh = MAX(energy_kwh, ?),
                    max_power_w = MAX(max_power_w, ?),
                    mode = COALESCE(?, mode),
                    ended_at = ?
                WHERE id = ?
            """, (
                snapshot.get("session_energy_kwh", 0), snapshot.get("power_w", 0),
                snapshot.get("mode"), None if is_charging else now.isoformat(), session_id,
            ))

    def add_wattpilot_energy(self, energy_wh, now):
        bucket = wattpilot_bucket_start(now, self.site_zone)
        with self.connect(timeout=0.5) as connection:
            connection.execute("""
                INSERT INTO wattpilot_energy_intervals (bucket_start, energy_wh)
                VALUES (?, ?)
                ON CONFLICT(bucket_start) DO UPDATE SET
                    energy_wh=energy_wh + excluded.energy_wh
            """, (bucket.isoformat(), energy_wh))

    def wattpilot_energy_summary(self, now=None):
        now = as_utc(now or datetime.now(UTC), self.site_zone)
        today = now.astimezone(self.site_zone).date()

        def day_start(day):
            return as_utc(datetime.combine(day, datetime.min.time()), self.site_zone).isoformat()

        today_start = day_start(today)
        week_start = day_start(today - timedelta(days=6))
        end = now.isoformat()
        with self.connect() as connection:
            today_wh = connection.execute(
                "SELECT COALESCE(SUM(energy_wh), 0) FROM wattpilot_energy_intervals "
                "WHERE bucket_start BETWEEN ? AND ?", (today_start, end)
            ).fetchone()[0]
            week_wh = connection.execute(
                "SELECT COALESCE(SUM(energy_wh), 0) FROM wattpilot_energy_intervals "
                "WHERE bucket_start BETWEEN ? AND ?", (week_start, end)
            ).fetchone()[0]
        return {
            "energy_today_kwh": round(float(today_wh) / 1000, 3),
            "energy_7d_kwh": round(float(week_wh) / 1000, 3),
        }

    def record_battery_sample(self, now, *, battery_w=None, home_soc=None, car_soc=None):
        # Independent monitors can report in the same UTC minute.
        minute = as_utc(now, self.site_zone).replace(second=0, microsecond=0)
        with self.connect(timeout=0.5) as connection:
            connection.execute("""
                INSERT INTO battery_samples (sample_at, battery_w, home_soc, car_soc)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(sample_at) DO UPDATE SET
                    battery_w=COALESCE(excluded.battery_w, battery_w),
                    home_soc=COALESCE(excluded.home_soc, home_soc),
                    car_soc=COALESCE(excluded.car_soc, car_soc)
            """, (int(minute.timestamp()), battery_w, home_soc, car_soc))

    def record_night_samples(self, samples):
        """Keep five days from the first UTC minute, including across restarts."""
        with self.connect(timeout=0.5) as connection:
            first = connection.execute("SELECT MIN(sample_at) FROM night_charging_samples").fetchone()[0]
            end = (first if first is not None else samples[0][0]) + NIGHT_TRIAL_SECONDS
            connection.executemany("""
                INSERT INTO night_charging_samples
                    (sample_at, grid_import_w, battery_w, home_soc, car_w, car_status, action, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sample_at) DO NOTHING
            """, (row for row in samples if row[0] < end))
        return end

    def power_history(self, now=None):
        with self.connect(timeout=1) as connection:
            return read_power_history(connection, self.site_zone, now)

    def daily_history(self, limit=365):
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM daily_energy ORDER BY day DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(row) for row in rows]

    def charging_history(self, limit=100):
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM charging_sessions ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(row) for row in rows]

    def record_viessmann_sample(self, snapshot, now):
        values = (snapshot.get("compressor_active"), snapshot.get("hot_water_charging"),
                  snapshot.get("power_w"))
        if all(value is None for value in values):
            return
        with self.connect() as connection:
            connection.execute("""
                INSERT INTO viessmann_samples
                    (sample_at, compressor_active, hot_water_charging, power_w)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(sample_at) DO UPDATE SET
                    compressor_active=excluded.compressor_active,
                    hot_water_charging=excluded.hot_water_charging,
                    power_w=excluded.power_w
            """, (as_utc(now, self.site_zone).replace(microsecond=0).isoformat(), *values))

    def viessmann_hourly_history(self, now=None, count=24):
        bounds = hourly_bounds(now or datetime.now(UTC), count, self.site_zone)
        if not bounds:
            return []
        hours_cte = "WITH hours(start_at, end_at) AS (VALUES " + ", ".join(
            ["(?, ?)"] * len(bounds)
        ) + ")"
        params = [moment.isoformat() for pair in bounds for moment in pair]
        with self.connect() as connection:
            solar = connection.execute(hours_cte + """
                SELECT start_at AS hour,
                       SUM(solar_generated_wh) AS solar_wh, SUM(imported_wh) AS imported_wh,
                       SUM(exported_wh) AS exported_wh, COUNT(*) AS buckets
                FROM hours JOIN energy_intervals
                    ON bucket_start >= start_at AND bucket_start < end_at
                GROUP BY start_at
            """, params).fetchall()
            heating = connection.execute(hours_cte + """
                SELECT start_at AS hour,
                       AVG(power_w) AS power_w,
                       COUNT(power_w) AS power_samples,
                       COUNT(compressor_active) AS compressor_samples,
                       SUM(compressor_active) AS compressor_active_samples,
                       COUNT(hot_water_charging) AS hot_water_samples,
                       SUM(hot_water_charging) AS hot_water_active_samples,
                       COUNT(CASE WHEN compressor_active = 0 OR
                             (compressor_active = 1 AND hot_water_charging IS NOT NULL)
                             THEN 1 END) AS space_heating_samples,
                       COUNT(CASE WHEN compressor_active = 1 AND hot_water_charging = 0
                             THEN 1 END) AS space_heating_active_samples
                FROM hours JOIN viessmann_samples
                    ON sample_at >= start_at AND sample_at < end_at
                GROUP BY start_at
            """, params).fetchall()
            charging = connection.execute(hours_cte + """
                SELECT start_at AS hour, SUM(energy_wh - ambiguous_wh) AS charged_wh
                FROM hours JOIN wattpilot_energy_intervals
                    ON bucket_start >= start_at AND bucket_start < end_at
                WHERE energy_wh > ambiguous_wh
                GROUP BY start_at
            """, params).fetchall()
        solar_by_hour = {row["hour"]: row for row in solar}
        heating_by_hour = {row["hour"]: row for row in heating}
        charging_by_hour = {row["hour"]: row["charged_wh"] for row in charging}
        hours = []
        for hour, _ in bounds:
            key = hour.isoformat()
            local_hour = hour.astimezone(self.site_zone)
            solar_row = solar_by_hour.get(key)
            heating_row = heating_by_hour.get(key)
            charged_wh = charging_by_hour.get(key)
            hours.append({
                "hour": local_hour.isoformat(),
                "solar_kwh": round(solar_row["solar_wh"] / 1000, 3) if solar_row else None,
                "exported_kwh": round(solar_row["exported_wh"] / 1000, 3) if solar_row else None,
                "imported_kwh": round(solar_row["imported_wh"] / 1000, 3) if solar_row else None,
                "charged_kwh": round(charged_wh / 1000, 3) if charged_wh is not None else None,
                "solar_buckets": solar_row["buckets"] if solar_row else 0,
                "average_power_w": round(heating_row["power_w"], 1)
                if heating_row and heating_row["power_w"] is not None else None,
                "power_samples": heating_row["power_samples"] if heating_row else 0,
                "compressor_samples": heating_row["compressor_samples"] if heating_row else 0,
                "compressor_active_samples": (heating_row["compressor_active_samples"] or 0)
                if heating_row else 0,
                "hot_water_samples": heating_row["hot_water_samples"] if heating_row else 0,
                "hot_water_active_samples": (heating_row["hot_water_active_samples"] or 0)
                if heating_row else 0,
                "space_heating_samples": heating_row["space_heating_samples"] if heating_row else 0,
                "space_heating_active_samples": heating_row["space_heating_active_samples"] if heating_row else 0,
            })
        return hours


def viessmann_hourly_profile(hours, *, min_solar_buckets=1):
    """Compare readings from the same completed site hours in the past week."""
    profile = []
    paired_hours = [
        row for row in hours[:-1] if row["solar_buckets"] >= min_solar_buckets and (
            row["power_samples"] or row["compressor_samples"] or row["hot_water_samples"]
        )
    ]
    for clock_hour in range(24):
        matching = [row for row in paired_hours if int(row["hour"][11:13]) == clock_hour]
        power_samples = sum(row["power_samples"] for row in matching)
        power_total = sum(row["average_power_w"] * row["power_samples"] for row in matching
                          if row["average_power_w"] is not None)
        profile.append({
            "hour": f"{clock_hour:02}:00",
            "solar_kwh": round(sum(row["solar_kwh"] for row in matching) / len(matching), 3)
            if matching else None,
            "exported_kwh": round(sum(row["exported_kwh"] for row in matching) / len(matching), 3)
            if matching else None,
            "paired_hours": len(matching),
            "average_power_w": round(power_total / power_samples, 1) if power_samples else None,
            "compressor_samples": sum(row["compressor_samples"] for row in matching),
            "compressor_active_samples": sum(row["compressor_active_samples"] for row in matching),
            "hot_water_samples": sum(row["hot_water_samples"] for row in matching),
            "hot_water_active_samples": sum(row["hot_water_active_samples"] for row in matching),
        })
    return profile


class WattpilotMonitor:
    """Share one local Wattpilot connection between telemetry and mode changes."""

    CAR_STATES = {1: "Not connected", 2: "Charging", 3: "Ready", 4: "Complete"}
    MODES = {3: "Standard", 4: "Eco", 5: "Next trip"}
    MODE_TIMEOUT = 6

    def __init__(self, host, password, database):
        self.host = host
        self.password = password
        self.database = database
        self.lock = threading.Lock()
        self.connection = None
        self.mode_pending = False
        self.last_energy_sample_at = None
        self.last_power_w = 0
        self.pending_energy_wh = {}
        self.pending_sessions = deque()
        self.history_stale = False
        self.data = {"configured": bool(host and password), "connected": False}
        if self.data["configured"]:
            threading.Thread(target=self._run, name="wattpilot-monitor", daemon=True).start()

    def _run(self):
        asyncio.run(self._connection_loop())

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
                    power_observed_at = datetime.now(SITE_TIMEZONE)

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
                            night_charging.track_session(self.data, snapshot, power_observed_at)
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
                    bucket = wattpilot_bucket_start(now)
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


@dataclass(frozen=True)
class ChargeLimitRequest:
    vin: str
    level: int
    check_until: float


class PolestarMonitor:
    """Poll Polestar telemetry and handle explicit preheat and charge-limit requests."""

    CHARGE_LIMITS = (50, 60, 70, 80, 90, 100)
    LIMIT_CHECK_SECONDS = 60
    MFA_RETRY_INTERVAL = 3600
    POLL_TIMEOUT_SECONDS = 30
    CLIMATE_READ_TIMEOUT_SECONDS = 8
    PREHEAT_POLL_INTERVAL = 30
    PREHEAT_STATUS_GRACE_SECONDS = 90
    # Allow for a 30-minute parking climate run plus reporting delay.
    PREHEAT_STATUS_EXPIRY_SECONDS = 32 * 60
    PREHEAT_TIMEOUT_SECONDS = 30
    PREHEAT_COOLDOWN_SECONDS = 60
    PREHEAT_BUSY_STATES = {"starting", "running", "unconfirmed"}

    def __init__(self, email, password, vin=None, interval=600, *, sample_recorder=None):
        from polestar_api.auth import MemoryTokenStore

        self.email = email
        self.password = password
        self.vin = vin.strip().upper() if vin else None
        self.sample_recorder = sample_recorder
        self.interval = interval
        self.lock = threading.Lock()
        self.cloud_lock = threading.Lock()
        self.token_store = MemoryTokenStore()
        self._poll_wakeup = None
        self.charge_limit_request: ChargeLimitRequest | None = None
        self.charge_limit_vin = None
        self.preheat_retry_at = 0.0
        self.preheat_pending = False
        self.preheat_instance_id = uuid4().hex
        self.preheat_revision = 0
        self.preheat_state = None
        self.preheat_start_until = 0.0
        self.preheat_started_at = None
        self.preheat_updated_at = 0.0
        self.data = {"configured": bool(email and password), "connected": False}
        if self.data["configured"]:
            threading.Thread(target=self._run, name="polestar-monitor", daemon=True).start()

    def _run(self):
        asyncio.run(self._poll_loop())

    async def _poll_loop(self):
        from polestar_api.exceptions import MfaRequiredError

        self._poll_wakeup = (asyncio.get_running_loop(), asyncio.Event())
        while True:
            if not self.cloud_lock.acquire(blocking=False):
                await asyncio.sleep(5)
                continue
            try:
                async with asyncio.timeout(self.POLL_TIMEOUT_SECONDS):
                    snapshot, selected_vin = await self._poll_vehicle()
                with self.lock:
                    self.data = snapshot
                    self.charge_limit_vin = selected_vin
                    limit = self.charge_limit_request
                    if limit and limit.vin == selected_vin and snapshot["charge_limit"] == limit.level:
                        self.charge_limit_request = None
            except MfaRequiredError:
                with self.lock:
                    self.data.pop("error", None)
                    self.data.update({"connected": False, "verification_required": True})
            except Exception as error:
                with self.lock:
                    previous = dict(self.data)
                    message = "Polestar battery poll timed out." if isinstance(error, TimeoutError) else str(error)
                    previous.update({"configured": True, "connected": False, "error": message})
                    self.data = previous
            finally:
                self.cloud_lock.release()
            snapshot = self.snapshot()
            if (self.sample_recorder and snapshot["connected"] and self.charge_limit_vin
                    and snapshot.get("soc") is not None):
                try:
                    self.sample_recorder(datetime.now(UTC), car_soc=snapshot["soc"])
                except sqlite3.Error:
                    pass
            retry_interval = self.interval
            if snapshot.get("verification_required"):
                retry_interval = max(self.interval, self.MFA_RETRY_INTERVAL)
            elif snapshot["charge_limit_pending"]:
                retry_interval = min(self.interval, 15)
            elif snapshot["preheat_state"] in self.PREHEAT_BUSY_STATES:
                retry_interval = min(self.interval, self.PREHEAT_POLL_INTERVAL)
            await self._wait_for_poll(retry_interval)

    async def _wait_for_poll(self, delay):
        _, wake = self._poll_wakeup
        try:
            async with asyncio.timeout(delay):
                await wake.wait()
        except TimeoutError:
            pass
        finally:
            wake.clear()

    def _wake_poller(self):
        if self._poll_wakeup is not None:
            loop, wake = self._poll_wakeup
            if not loop.is_closed():
                loop.call_soon_threadsafe(wake.set)

    def _command_vehicle(self, vehicles):
        matches = (
            [car for car in vehicles if car.vin and car.vin.upper() == self.vin]
            if self.vin else vehicles
        )
        return matches[0] if len(matches) == 1 and matches[0].vin else None

    async def _read_charge_limit(self, car):
        from polestar_api.exceptions import MfaRequiredError

        try:
            async with asyncio.timeout(6):
                level = (await car.get_target_soc()).target_level
                # The SDK returns zero when no target was reported.
                return level if type(level) is int and 0 < level <= 100 else None
        except MfaRequiredError:
            raise
        except Exception:
            # Target SOC is optional; keep battery and climate readings available.
            return None

    async def _read_preheat_state(self, car):
        from polestar_api.exceptions import MfaRequiredError
        from polestar_api.models.climate import ClimatizationRunningStatus

        try:
            async with asyncio.timeout(self.CLIMATE_READ_TIMEOUT_SECONDS):
                climate = await car.get_climate()
        except MfaRequiredError:
            raise
        except Exception:
            # Unsupported or unreachable climate telemetry does not invalidate battery readings.
            return None
        if climate is None:
            return None
        if climate.is_active:
            return "running"
        if climate.running_status in (
            ClimatizationRunningStatus.START_ATTEMPT, ClimatizationRunningStatus.START_AFTER_DELAY,
        ):
            return "starting"
        if climate.running_status in (
            ClimatizationRunningStatus.IDLE, ClimatizationRunningStatus.PRECLEANING_ONLY,
        ):
            return "idle"
        return None

    def _record_preheat_state(self, state, *, requested=False):
        if state is None:
            return
        with self.lock:
            now = time.monotonic()
            # The provider can briefly return the old idle state after receiving a command.
            if state == "idle" and now < self.preheat_start_until:
                return
            if state in self.PREHEAT_BUSY_STATES:
                # The SDK exposes no vehicle timestamp. Repeated reads must not extend the run.
                if requested or self.preheat_started_at is None:
                    self.preheat_started_at = now
            else:
                self.preheat_started_at = None
                if state == "idle" and self.preheat_state in self.PREHEAT_BUSY_STATES:
                    self.preheat_retry_at = 0.0
            self.preheat_state = state
            self.preheat_updated_at = now
            if requested:
                self.preheat_start_until = now + self.PREHEAT_STATUS_GRACE_SECONDS
            elif state != "starting":
                self.preheat_start_until = 0.0

    async def _poll_vehicle(self):
        from polestar_api import PolestarApi

        # Short-lived polling avoids the long-running streams used by
        # the full Home Assistant integration.
        async with PolestarApi(email=self.email, password=self.password, token_store=self.token_store) as api:
            vehicles = await api.get_vehicles()
            if not vehicles:
                raise RuntimeError("No Polestar vehicle found for this account")
            selected = self._command_vehicle(vehicles)
            limit = None
            if selected is not None:
                climate, limit = await asyncio.gather(
                    self._read_preheat_state(selected), self._read_charge_limit(selected),
                )
                self._record_preheat_state(climate)
            car = selected or vehicles[0]
            battery = await car.get_battery()
            selected_vin = selected.vin.upper() if selected else None
            return {
                "configured": True,
                "connected": True,
                "charge_limit": limit,
                "soc": self._number(battery, "charge_level", "battery_charge_level_percentage"),
                "range_km": self._number(battery, "range_km", "estimated_distance_to_empty_km"),
                "charging_status": self._text(battery, "charging_status", "status"),
                "updated_at": datetime.now().isoformat(),
                "vin_suffix": str(getattr(car, "vin", self.vin or ""))[-4:],
            }, selected_vin

    def request_charge_limit(self, level):
        from polestar_api.exceptions import MfaRequiredError

        if not self.cloud_lock.acquire(blocking=False):
            return "Polestar is busy. Try again shortly.", 409
        previous_request = self.charge_limit_request
        try:
            current = self.snapshot()
            if current["verification_required"] or not current["connected"] or not current.get("charge_limit"):
                return "Charge limit unavailable.", 503
            if current["charge_limit_pending"]:
                return "Waiting for Polestar.", 409
            if current["charge_limit"] == level:
                return "Limit unchanged.", 200
            return asyncio.run(asyncio.wait_for(self._set_charge_limit(level), self.POLL_TIMEOUT_SECONDS))
        except MfaRequiredError:
            with self.lock:
                self.charge_limit_request = previous_request
                self.data.update(connected=False, verification_required=True)
            return "Complete verification at polestar.com first.", 409
        except Exception:
            return "Limit not confirmed. Check the Polestar app.", 502
        finally:
            # Only a new dispatch needs confirmation, including a lost reply.
            limit = self.charge_limit_request
            self.cloud_lock.release()
            if limit is not None and limit is not previous_request:
                self._wake_poller()

    async def _set_charge_limit(self, level):
        from polestar_api import PolestarApi
        from polestar_api.models.charging import ChargeTargetLevelSettingType
        from polestar_api.models.common import ChronosStatus, ResponseStatusCode

        async with PolestarApi(email=self.email, password=self.password, token_store=self.token_store) as api:
            car = self._command_vehicle(await api.get_vehicles())
            if car is None or car.vin.upper() != self.charge_limit_vin:
                return "Cannot identify one car. Check POLESTAR_VIN.", 409
            # Acknowledgment can precede application. Only a fresh read confirms the limit.
            with self.lock:
                self.charge_limit_request = ChargeLimitRequest(
                    car.vin.upper(), level, time.monotonic() + self.LIMIT_CHECK_SECONDS,
                )
            reply = await car.set_target_soc(level, ChargeTargetLevelSettingType.CUSTOM)
            status = reply.response_status
            if status is None:
                return "Limit not confirmed. Check the Polestar app.", 502
            if status.status != ResponseStatusCode.SUCCESS:
                with self.lock:
                    self.charge_limit_request = None
                if status.status_code == ChronosStatus.CAR_OFFLINE:
                    return "Polestar reports the car is offline.", 409
                return "Polestar rejected the charge limit.", 409
            return "Waiting for Polestar.", 202

    def request_preheat(self):
        from polestar_api.exceptions import MfaRequiredError

        if not self.cloud_lock.acquire(blocking=False):
            return "Polestar is busy. Try again shortly.", 409
        with self.lock:
            self.preheat_pending = True
        attempted_preheat = False
        dispatched = False
        result = None

        def mark_dispatched():
            nonlocal dispatched
            dispatched = True
            self.preheat_retry_at = time.monotonic() + self.PREHEAT_COOLDOWN_SECONDS

        try:
            snapshot = self.snapshot()
            if not snapshot["configured"]:
                return "Polestar is not configured.", 503
            if snapshot.get("verification_required"):
                return "Complete verification at polestar.com first.", 409
            if snapshot["preheat_state"] in self.PREHEAT_BUSY_STATES:
                return "Cabin preheating is already starting or running.", 409
            if time.monotonic() < self.preheat_retry_at:
                return "Wait one minute between preheat attempts.", 429
            attempted_preheat = True
            result = asyncio.run(asyncio.wait_for(
                self._start_preheat(on_dispatch=mark_dispatched), self.PREHEAT_TIMEOUT_SECONDS,
            ))
            if result[1] in (200, 202):
                self._record_preheat_state("starting", requested=True)
            return result
        except MfaRequiredError:
            with self.lock:
                self.data.pop("error", None)
                self.data.update({"connected": False, "verification_required": True})
            return "Complete verification at polestar.com first.", 409
        except TimeoutError:
            return "Preheat not confirmed. Check the Polestar app before retrying.", 504
        except Exception:
            return "Preheat not confirmed. Check the Polestar app before retrying.", 502
        finally:
            if dispatched and (result is None or result[1] not in {200, 202, 409}):
                # The command may have reached the car even without a reply.
                self._record_preheat_state("unconfirmed", requested=True)
            with self.lock:
                self.preheat_pending = False
            self.cloud_lock.release()
            if attempted_preheat and self.snapshot()["preheat_state"] in self.PREHEAT_BUSY_STATES:
                self._wake_poller()

    async def _start_preheat(self, *, on_dispatch=None):
        from polestar_api import PolestarApi
        from polestar_api.models.invocation import InvocationStatus

        async with PolestarApi(email=self.email, password=self.password, token_store=self.token_store) as api:
            vehicles = await api.get_vehicles()
            car = self._command_vehicle(vehicles)
            if car is None:
                if self.vin:
                    return "Configured Polestar VIN was not found or is ambiguous.", 409
                return "Preheat needs one vehicle. Set POLESTAR_VIN to select your car.", 409

            state = await self._read_preheat_state(car)
            if state is None:
                return "Cannot verify cabin climate status. Check the Polestar app.", 503
            self._record_preheat_state(state)
            if state in self.PREHEAT_BUSY_STATES:
                if self.snapshot()["preheat_state"] == "unknown":
                    return "Preheat status is stale. Check the Polestar app.", 409
                return "Cabin preheating is already starting or running.", 409

            result = await start_climate_once(api, car.vin, on_dispatch=on_dispatch)
        status = getattr(getattr(result, "response", None), "status", None)
        if status == InvocationStatus.SUCCESS:
            return "Cabin preheating started.", 200
        if status in {InvocationStatus.SENT, InvocationStatus.DELIVERED}:
            return "Preheat requested. Check the Polestar app for confirmation.", 202
        if status == InvocationStatus.CAR_OFFLINE:
            return "Polestar reports the car is offline.", 409
        if status in {
            InvocationStatus.NOT_ALLOWED_PRIVACY_ENABLED,
            InvocationStatus.NOT_ALLOWED_WRONG_USAGE_MODE,
            InvocationStatus.NOT_ALLOWED_CONFLICTING_INVOCATION,
        }:
            return "Polestar rejected the preheat request.", 409
        return "Preheat not confirmed. Check the Polestar app before retrying.", 502

    @staticmethod
    def _number(value, *names):
        for name in names:
            candidate = getattr(value, name, None)
            if candidate is not None:
                try:
                    return round(float(candidate), 1)
                except (TypeError, ValueError):
                    pass
        return None

    @staticmethod
    def _text(value, *names):
        for name in names:
            candidate = getattr(value, name, None)
            if candidate is not None:
                enum_name = getattr(candidate, "name", None)
                return enum_name.replace("_", " ").title() if enum_name else str(candidate)
        return None

    def snapshot(self):
        with self.lock:
            limit = self.charge_limit_request
            if limit and limit.vin != self.charge_limit_vin:
                limit = None
            state = self.preheat_state
            if state in self.PREHEAT_BUSY_STATES:
                now = time.monotonic()
                if now - self.preheat_started_at >= self.PREHEAT_STATUS_EXPIRY_SECONDS:
                    state = "unknown"
                elif now - self.preheat_updated_at >= self.PREHEAT_STATUS_GRACE_SECONDS:
                    state = "unconfirmed"
            # Order both HTTP responses under the same lock. A new monitor
            # starts a new sequence regardless of changes to the wall clock.
            self.preheat_revision += 1
            return {
                **self.data, "preheat_state": state, "preheat_pending": self.preheat_pending,
                "charge_limit_requested": limit.level if limit else None,
                "charge_limit_pending": limit is not None and time.monotonic() < limit.check_until,
                "preheat_instance_id": self.preheat_instance_id, "preheat_revision": self.preheat_revision,
                "verification_required": self.data.get("verification_required", False),
            }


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

            estimated_value = (
                self.solar_local_wh / 1000 * ELECTRICITY_PRICE_PER_KWH
                + self.exported_wh / 1000 * FEED_IN_TARIFF_PER_KWH
            )

            return {
                "energy_used_today_kwh": round(self.used_wh / 1000, 3),
                "energy_exported_today_kwh": round(self.exported_wh / 1000, 3),
                "energy_imported_today_kwh": round(self.imported_wh / 1000, 3),
                "self_sufficiency_today_pct": round(self_sufficiency, 1) if self_sufficiency is not None else None,
                "solar_generated_today_kwh": round(self.solar_generated_wh / 1000, 3),
                "direct_solar_today_kwh": round(self.direct_solar_wh / 1000, 3),
                "self_consumption_today_pct": round(self_consumption, 1) if self_consumption is not None else None,
                "estimated_value_today": round(estimated_value, 2),
                "currency_symbol": CURRENCY_SYMBOL,
            }


def numeric(value, default=None):
    """Return a finite number, accepting that Fronius may send null values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value) if value == value and abs(value) != float("inf") else default


def fetch_data():
    """Fetch all available data without making Smart Meter data mandatory."""
    try:
        flow = requests.get(POWERFLOW_API, timeout=3).json()
        site = flow["Body"]["Data"]["Site"]

        pv = numeric(site.get("P_PV"), 0)
        raw_battery = numeric(site.get("P_Akku"))
        battery = raw_battery if raw_battery is not None else 0
        raw_grid = numeric(site.get("P_Grid"))
        grid_available = raw_grid is not None
        grid = raw_grid if grid_available else 0
        raw_load = numeric(site.get("P_Load"))
        load_derived = raw_load is None
        # P_Load is negative consumption. When the Smart Meter is offline,
        # derive backup load from the remaining power balance.
        load = raw_load if raw_load is not None else -max(0, pv + battery + grid)
        self_use = numeric(site.get("rel_SelfConsumption"))

        soc = None
        cell_temperature = None
        storage_available = False
        try:
            storage = requests.get(STORAGE_API, timeout=3).json()
            device_data = next(iter(storage["Body"]["Data"].values()))
            controller = device_data.get("Controller", {})
            soc = numeric(controller.get("StateOfCharge_Relative"))
            cell_temperature = numeric(controller.get("Temperature_Cell"))
            storage_available = soc is not None
        except (KeyError, StopIteration, TypeError, ValueError, requests.RequestException):
            pass

        return {
            "soc": round(soc, 1) if soc is not None else None,
            "temp": round(cell_temperature, 1) if cell_temperature is not None else None,
            "p_pv": round(pv),
            "p_load": round(load),
            "p_grid": round(grid),
            "p_batt": round(battery),
            "battery_power_available": raw_battery is not None,
            "self_use": round(self_use, 1) if self_use is not None else None,
            "grid_available": grid_available,
            "load_derived": load_derived,
            "storage_available": storage_available,
        }
    except Exception as error:
        return {"error": str(error)}


class SolarMonitor:
    """Collect inverter data continuously, independently of browser polling."""

    def __init__(self, tracker, interval=2, *, charger=None):
        self.tracker = tracker
        self.charger = charger
        self.last_night_minute = None
        self.pending_night_samples = []
        self.night_recording = None
        self.interval = interval
        self.lock = threading.Lock()
        self.data = {"error": "Waiting for the first inverter reading"}
        self.last_battery_minute = None
        threading.Thread(target=self._run, name="solar-monitor", daemon=True).start()

    def _record_battery(self, snapshot, now):
        minute = now.replace(second=0, microsecond=0)
        if minute == self.last_battery_minute:
            return
        watts = snapshot.get("p_batt") if snapshot.get("battery_power_available") else None
        if watts is None and snapshot["soc"] is None:
            return
        self.last_battery_minute = minute
        try:
            self.tracker.database.record_battery_sample(minute, battery_w=watts, home_soc=snapshot["soc"])
        except sqlite3.Error:
            pass

    def _queue_night_sample(self, solar, now, stamp):
        # Bound the queue even if SQLite stays unavailable for the whole trial.
        if self.pending_night_samples and stamp >= self.pending_night_samples[0][0] + NIGHT_TRIAL_SECONDS:
            return
        charger = self.charger.telemetry()
        local = now.astimezone(self.tracker.database.site_zone)
        recommendation = night_charging.preview({**solar, "wattpilot": charger}, local)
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
            self._queue_night_sample(solar, now, stamp)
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

    def _run(self):
        while True:
            snapshot = fetch_data()
            now = datetime.now(UTC)
            self._record_night(snapshot, now)
            with self.lock:
                previous = dict(self.data)

            if "error" in snapshot:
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

                if snapshot["grid_available"]:
                    snapshot.update(self.tracker.update(
                        snapshot["p_load"], snapshot["p_grid"],
                        snapshot["p_pv"], snapshot["p_batt"],
                    ))
                else:
                    snapshot["history_paused"] = True
                    snapshot["currency_symbol"] = CURRENCY_SYMBOL

                try:
                    snapshot.update(database.rolling_summaries())
                except sqlite3.Error as error:
                    snapshot["warning"] = f"History unavailable: {error}"
                    snapshot["history_stale"] = True
                    snapshot.update({key: previous.get(key) for key in ENERGY_SUMMARY_KEYS})
                snapshot["stale"] = False
                snapshot["last_success_at"] = datetime.now().isoformat()

            snapshot["night_recording"] = self.night_recording
            with self.lock:
                self.data = snapshot
            time.sleep(self.interval)

    def snapshot(self):
        with self.lock:
            return dict(self.data)


class SimulationMonitor:
    """Generate a repeating set of realistic live dashboard scenarios."""

    CYCLE_SECONDS = 80

    def __init__(self):
        self.started_at = time.monotonic()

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
        for start, _ in hourly_bounds(datetime.now(UTC), count, SITE_TIMEZONE):
            hour = start.astimezone(SITE_TIMEZONE)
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
        elapsed = time.monotonic() - self.started_at
        phase = elapsed % self.CYCLE_SECONDS

        if phase < 16:
            scenario = "Solar surplus · battery charging"
            pv, load, grid, battery, car = 5600, 1100, -2100, -2400, 0
        elif phase < 32:
            scenario = "Cloud cover · battery supporting home"
            pv, load, grid, battery, car = 850, 3300, 650, 1800, 0
        elif phase < 56:
            scenario = "Polestar charging"
            car = 7400
            pv, load, battery = 4900, 8800, 1200
            grid = load - pv - battery
        elif phase < 68:
            scenario = "Strong export"
            pv, load, grid, battery, car = 7200, 1350, -2850, -3000, 0
        else:
            scenario = "Backup mode · grid meter offline"
            pv, load, grid, battery, car = 0, 820, 0, 820, 0

        heat_pump_power = 800 if phase < 16 else 1800 if phase < 32 else 900 if phase < 56 else 0
        charging = car > 0
        charge_progress = max(0, min(1, (phase - 32) / 24)) if charging else 0
        car_soc = 61 + 7 * charge_progress
        battery_soc = 72 + 4 * ((elapsed % 40) / 40)
        return {
            "simulation": True,
            "simulation_scenario": scenario,
            "soc": round(battery_soc, 1),
            "temp": 24.6,
            "p_pv": pv,
            "p_load": -load,
            "p_grid": grid,
            "p_batt": battery,
            "battery_power_available": True,
            "self_use": 78.0,
            "grid_available": phase < 68,
            "load_derived": phase >= 68,
            "storage_available": True,
            "currency_symbol": CURRENCY_SYMBOL,
            "rolling_24h": self._period(18.4, 9.2, 4.1, 26.8, 12.7),
            "rolling_7d": self._period(126.7, 58.3, 31.2, 181.5, 86.0),
            "rolling_30d": self._period(524.1, 211.6, 166.2, 735.0, 354.8),
            "wattpilot": {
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
            "polestar": {
                "configured": True,
                "connected": True,
                "soc": round(car_soc),
                "charge_limit": 80,
                "range_km": round(285 + charge_progress * 34),
                "charging_status": "Charging" if charging else "Idle",
                "updated_at": datetime.now().isoformat(),
                "vin_suffix": "2022",
            },
            "viessmann": {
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
                    datetime.now(UTC), SITE_TIMEZONE,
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


database = EnergyDatabase(DATABASE_FILE)
daily_energy = DailyEnergyTracker(database, ENERGY_STATE_FILE)
if SIMULATION_MODE:
    simulation_monitor = SimulationMonitor()
    wattpilot = polestar = viessmann = solar_monitor = None
else:
    simulation_monitor = None
    wattpilot = WattpilotMonitor(WATTPILOT_IP, WATTPILOT_PASSWORD, database)
    polestar = PolestarMonitor(POLESTAR_EMAIL, POLESTAR_PASSWORD, POLESTAR_VIN,
                               sample_recorder=database.record_battery_sample)
    viessmann = ViessmannMonitor(
        VIESSMANN_CLIENT_ID, VIESSMANN_REDIRECT_URI,
        Path(app.instance_path) / "viessmann_tokens.json",
        sample_recorder=database.record_viessmann_sample,
        site_zone=SITE_TIMEZONE,
    )
    solar_monitor = SolarMonitor(daily_energy, charger=wattpilot)


def format_power(v):
    if abs(v) < 15:
        return "0 W"
    if abs(v) >= 1000:
        return f"{v/1000:.2f} kW"
    return f"{int(v)} W"

@app.route("/")
def index():
    return render_template("index.html", charge_limits=PolestarMonitor.CHARGE_LIMITS,
                           night_examples=night_charging.examples())


@app.route("/manifest.webmanifest")
def manifest():
    return send_from_directory(
        APP_MODE_DIR, "manifest.webmanifest", mimetype="application/manifest+json"
    )


@app.route("/app-assets/<path:filename>")
def app_asset(filename):
    return send_from_directory(APP_MODE_DIR, filename)


@app.route("/service-worker.js")
def service_worker():
    response = send_from_directory(
        APP_MODE_DIR,
        "service-worker.js",
        mimetype="application/javascript",
    )
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Service-Worker-Allowed"] = "/"
    return response


@app.route("/data")
def data():
    d = simulation_monitor.snapshot() if SIMULATION_MODE else solar_monitor.snapshot()

    if not SIMULATION_MODE:
        d["viessmann"] = viessmann.snapshot()
        if polestar is not None:
            d["polestar"] = {
                **polestar.snapshot(), "preheat_allowed": polestar_preheat_allowed(),
                "charge_limit_allowed": local_controls_allowed(),
            }
        if wattpilot is not None:
            d["wattpilot"] = {**wattpilot.snapshot(), "mode_allowed": local_controls_allowed()}

    d["night_preview"] = night_charging.preview(d, datetime.now(SITE_TIMEZONE))
    if "error" in d:
        return jsonify(d)

    # Keep signed watt values for flow direction and formatted values for
    # compatibility with existing clients.
    for key in ("p_pv", "p_load", "p_grid", "p_batt"):
        d[f"{key}_w"] = d[key]
        d[key] = format_power(d[key])

    return jsonify(d)


def local_controls_allowed():
    return (not SIMULATION_MODE
            and app.config.get("LOCAL_CONTROLS_LOOPBACK_BIND", False)
            and request.remote_addr in {"127.0.0.1", "::1"}
            and urlsplit(request.host_url).hostname in LOOPBACK_HOSTS
            and not any(
                name.lower().startswith("x-forwarded-")
                or name.lower() in {"forwarded", "via", "x-real-ip"}
                for name in request.headers.keys()
            ))


def polestar_preheat_allowed():
    return POLESTAR_PREHEAT_ENABLED and local_controls_allowed()


def local_control_request_allowed():
    return local_controls_allowed() and request.headers.get("Origin") == request.host_url.rstrip("/")


@app.post("/wattpilot/mode")
def wattpilot_mode():
    if not local_control_request_allowed():
        return jsonify(message="Mode changes require the local dashboard."), 403
    body = request.get_json(silent=True)
    mode = body.get("mode") if isinstance(body, dict) else None
    if mode not in ("Eco", "Standard"):
        return jsonify(message="Choose Eco or Standard."), 400
    if wattpilot is None:
        return jsonify(message="Wattpilot unavailable."), 503
    message, status = wattpilot.request_mode(mode)
    return jsonify(message=message), status


@app.post("/polestar/charge-limit")
def polestar_charge_limit():
    if not local_control_request_allowed():
        return jsonify(message="Charge limits require the local dashboard."), 403
    body = request.get_json(silent=True)
    level = body.get("level") if isinstance(body, dict) else None
    if type(level) is not int or level not in PolestarMonitor.CHARGE_LIMITS:
        return jsonify(message="Choose 50%, 60%, 70%, 80%, 90% or 100%."), 400
    if polestar is None:
        return jsonify(message="Polestar unavailable."), 503
    message, status = polestar.request_charge_limit(level)
    return jsonify(message=message), status


@app.post("/polestar/preheat")
def polestar_preheat():
    # Loopback plus a literal local host blocks remote clients and DNS rebinding.
    # Browsers must also send the same Origin before any vehicle command can run.
    if not POLESTAR_PREHEAT_ENABLED or not local_control_request_allowed():
        return jsonify(message="Preheat is only available from the enabled local dashboard."), 403
    if polestar is None:
        return jsonify(message="Polestar is not configured."), 503
    message, status = polestar.request_preheat()
    snapshot = polestar.snapshot()
    return jsonify(
        message=message, preheat_state=snapshot.get("preheat_state"),
        preheat_pending=snapshot.get("preheat_pending"),
        preheat_instance_id=snapshot.get("preheat_instance_id"),
        preheat_revision=snapshot.get("preheat_revision"),
        verification_required=snapshot.get("verification_required", False),
    ), status


@app.route("/viessmann/connect")
def viessmann_connect():
    if SIMULATION_MODE or viessmann is None:
        return "Viessmann authorization is unavailable in simulation mode.", 404
    if request.remote_addr not in {"127.0.0.1", "::1"}:
        return "Connect Viessmann from the computer running the dashboard.", 403
    try:
        origin = viessmann.authorization_origin()
        if request.host_url.rstrip("/") != origin:
            return redirect(f"{origin}/viessmann/connect")
        state, authorization_url = viessmann.begin_authorization()
    except ViessmannError as error:
        return str(error), 400
    response = redirect(authorization_url)
    response.set_cookie("viessmann_oauth_state", state, max_age=600, httponly=True,
                        samesite="Lax", path="/viessmann/callback")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/viessmann/callback")
def viessmann_callback():
    if SIMULATION_MODE or viessmann is None:
        return "Viessmann authorization is unavailable in simulation mode.", 404
    if request.remote_addr not in {"127.0.0.1", "::1"}:
        return "Connect Viessmann from the computer running the dashboard.", 403
    try:
        viessmann.finish_authorization(
            request.args.get("state"), request.cookies.get("viessmann_oauth_state"),
            request.args.get("code"), denied=bool(request.args.get("error")),
        )
        response = redirect(url_for("index"))
    except (ViessmannError, OSError) as error:
        message = str(error) if isinstance(error, ViessmannError) else "Could not save Viessmann tokens."
        if not isinstance(error, ViessmannError) or error.reauthorize:
            viessmann._set_error(message, reauthorize=True)
        response = app.make_response((f"{message} Return to the dashboard and try again.", 400))
    response.delete_cookie("viessmann_oauth_state", path="/viessmann/callback")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/history/power")
def power_history():
    try:
        rows = simulated_power_history(SITE_TIMEZONE) if SIMULATION_MODE else database.power_history()
    except sqlite3.Error:
        rows = None
    return render_template("power_history.html", rows=rows, simulation=SIMULATION_MODE,
                           has_data=bool(rows and any(len(row) > 1 for row in rows)))


@app.route("/history/daily")
def daily_history():
    return jsonify(database.daily_history())


@app.route("/history/charging")
def charging_history():
    return jsonify(database.charging_history())


@app.route("/history/viessmann")
def viessmann_history():
    hours = heating_hours()
    return jsonify({"hours": hours[-24:], "hourly_profile": viessmann_hourly_profile(hours)})


def heating_hours():
    source = simulation_monitor if SIMULATION_MODE else database
    return source.viessmann_hourly_history(count=169)


@app.route("/heating")
def heating():
    history_unavailable = False
    try:
        hours = heating_hours()
    except sqlite3.Error:
        hours = []
        history_unavailable = True
    recent = hours[-24:][::-1]
    repeated = {}
    for row in recent:
        local_hour = datetime.fromisoformat(row["hour"])
        row["label"] = local_hour.strftime("%a %d %b, %H:%M")
        repeated[row["label"]] = repeated.get(row["label"], 0) + 1
        # A match is at hour granularity; it does not prove simultaneous use.
        row["same_hour"] = bool(row["hot_water_active_samples"]
                                and (row["charged_kwh"] or 0) > 0
                                and (row["imported_kwh"] or 0) > 0)
    for row in recent:
        if repeated[row["label"]] > 1:
            row["label"] += f" UTC{row['hour'][19:]}"
    surplus = sorted(
        (row for row in viessmann_hourly_profile(hours, min_solar_buckets=SOLAR_BUCKETS_PER_HOUR)
         if row["paired_hours"] >= 2 and row["exported_kwh"] > 0),
        key=lambda row: row["exported_kwh"], reverse=True,
    )[:3]
    readings = simulation_monitor.snapshot()["viessmann"] if SIMULATION_MODE else viessmann.snapshot()
    response = app.make_response(render_template(
        "heating.html", hours=recent, surplus=surplus, readings=readings,
        simulation=SIMULATION_MODE, history_unavailable=history_unavailable,
        has_history=any(row["solar_buckets"] or row["compressor_samples"]
                        or row["hot_water_samples"] or row["charged_kwh"] is not None for row in recent),
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    # External WSGI servers do not establish this local-only trust boundary.
    app.config["LOCAL_CONTROLS_LOOPBACK_BIND"] = host in LOOPBACK_HOSTS
    app.run(
        host=host,
        port=int(os.environ.get("PORT", "8000")),
        debug=True,
        use_reloader=False,
    )
