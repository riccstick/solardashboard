"""SQLite schema, migrations, sample collection and history queries."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from core.tariff import EnergyTariff
from night_charging import NIGHT_TRIAL_SECONDS
from power_history import read_power_history
from site_time import as_utc, five_minute_start, hourly_bounds, site_timezone


class EnergyDatabase:
    """Persist daily energy totals and Wattpilot charging sessions in SQLite."""

    def __init__(self, path, *, site_zone=None, legacy_wattpilot_zone=None, tariff=EnergyTariff()):
        self.path = Path(path)
        self.tariff = tariff
        self.site_zone = site_zone or site_timezone(None)
        self.legacy_wattpilot_zone = legacy_wattpilot_zone or site_timezone(None)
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

    def _summary(self, values):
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
            "estimated_value": self.tariff.solar_value(solar_local_wh, exported_wh),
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
        bucket = five_minute_start(now, self.site_zone)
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
