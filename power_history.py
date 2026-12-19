"""Power and battery history for the last 288 completed five-minute intervals."""

import math
from datetime import UTC, datetime, timedelta

from site_time import as_utc

STEP = timedelta(minutes=5)


def _timeline(now, zone):
    now = as_utc(now or datetime.now(UTC), zone)
    end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    start = end - timedelta(hours=24)
    rows = {}
    moment = start
    while moment < end:
        rows[moment] = {"time": moment.astimezone(zone).isoformat()}
        moment += STEP
    return start, end, rows


def read_power_history(connection, zone, now=None):
    start, end, rows = _timeline(now, zone)
    bounds = (start.isoformat(), end.isoformat())
    # Existing energy records are Wh, not instantaneous watts.
    kw_per_wh = 3600 / STEP.total_seconds() / 1000
    for row in connection.execute("""
        SELECT bucket_start, solar_generated_wh, used_wh, imported_wh, exported_wh
        FROM energy_intervals WHERE bucket_start >= ? AND bucket_start < ?
    """, bounds):
        point = rows[datetime.fromisoformat(row["bucket_start"])]
        for key, field in (("solar", "solar_generated_wh"), ("load", "used_wh"),
                           ("import", "imported_wh"), ("export", "exported_wh")):
            point[key] = round(row[field] * kw_per_wh, 3)

    for stamp, wh in connection.execute("""
        SELECT bucket_start, energy_wh - ambiguous_wh FROM wattpilot_energy_intervals
        WHERE bucket_start >= ? AND bucket_start < ? AND energy_wh > ambiguous_wh
    """, bounds):
        rows[datetime.fromisoformat(stamp)]["car"] = round(wh * kw_per_wh, 3)

    for stamp, watts, home, car in connection.execute("""
        SELECT sample_at - sample_at % 300 AS bucket, AVG(battery_w), AVG(home_soc), AVG(car_soc)
        FROM battery_samples WHERE sample_at >= ? AND sample_at < ? GROUP BY bucket
    """, (int(start.timestamp()), int(end.timestamp()))):
        point = rows[datetime.fromtimestamp(stamp, UTC)]
        if watts is not None:
            point["battery"] = round(watts / 1000, 3)
        if home is not None:
            point["home_soc"] = round(home, 1)
        if car is not None:
            point["car_soc"] = round(car, 1)
    return list(rows.values())


def simulated_power_history(zone, now=None):
    _, _, rows = _timeline(now, zone)
    for stamp, point in rows.items():
        local = stamp.astimezone(zone)
        hour = local.hour + local.minute / 60
        sun = max(0, math.sin((hour - 6) * math.pi / 12))
        solar = 6.4 * sun * (0.9 + 0.1 * math.sin(hour * 5))
        car = 3.6 if 11 <= hour < 13 else 0
        load = 0.6 + 0.2 * math.sin(hour * 3) + car + (1.8 if local.hour in (7, 18) else 0)
        battery = -1.5 if 8 <= hour < 14 else 0.45 if hour >= 16 or hour < 6 else 0
        grid = load - solar - battery
        point.update({
            "solar": round(solar, 2), "load": round(load, 2), "car": car,
            "import": round(max(0, grid), 2), "export": round(max(0, -grid), 2),
            "battery": battery,
            "home_soc": round(25 + 10 * min(6, max(0, hour - 8)) - 4 * max(0, hour - 16)
                              + 4 * max(0, 6 - hour), 1),
            "car_soc": round(61 + 5 * min(2, max(0, hour - 11)), 1),
        })
    return list(rows.values())
