"""Heating history presentation and completed-hour comparisons."""

from datetime import datetime

from flask import make_response, render_template

SOLAR_BUCKETS_PER_HOUR = 12


def hourly_profile(hours, *, min_solar_buckets=1):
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


def heating_page(hours, readings, simulation):
    history_unavailable = hours is None
    hours = hours or []
    recent = [dict(row) for row in reversed(hours[-24:])]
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
        (row for row in hourly_profile(hours, min_solar_buckets=SOLAR_BUCKETS_PER_HOUR)
         if row["paired_hours"] >= 2 and row["exported_kwh"] > 0),
        key=lambda row: row["exported_kwh"], reverse=True,
    )[:3]
    response = make_response(render_template(
        "heating.html", hours=recent, surplus=surplus, readings=readings,
        simulation=simulation, history_unavailable=history_unavailable,
        has_history=any(row["solar_buckets"] or row["compressor_samples"]
                        or row["hot_water_samples"] or row["charged_kwh"] is not None for row in recent),
    ))
    response.headers["Cache-Control"] = "no-store"
    return response
