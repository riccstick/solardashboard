"""Read-only Flask views. Registration does not start monitors or open SQLite."""

from collections.abc import Callable
from pathlib import Path

from flask import Flask, jsonify, render_template, send_from_directory

import night_charging

from . import DashboardConfig
from .heating import heating_page, hourly_profile


def format_power(v):
    if v is None:
        return "— W"
    if abs(v) < 15:
        return "0 W"
    if abs(v) >= 1000:
        return f"{v/1000:.2f} kW"
    return f"{int(v)} W"


def dashboard_payload(snapshot, version):
    d = {**snapshot, "dashboard_version": version}
    if "error" in d:
        return d

    # Keep signed watt values for flow direction and formatted values for
    # compatibility with existing clients.
    for key in ("p_pv", "p_load", "p_grid", "p_batt"):
        d[f"{key}_w"] = d[key]
        d[key] = format_power(d[key])
    return d


HistoryReader = Callable[[], list[dict] | None]


def register_views(
    app: Flask, *, config: Callable[[], DashboardConfig], snapshot: Callable[[], dict],
    power_rows: HistoryReader, heating_hours: HistoryReader, heating_readings: Callable[[], dict],
    read_daily: HistoryReader, read_charging: HistoryReader,
):
    """Bind the existing endpoint names to the site's read-only data sources."""
    app_mode_dir = Path(app.root_path) / "app_mode" / "pwa"

    @app.get("/")
    def index():
        site = config()
        return render_template(
            "index.html", charge_limits=site.vehicle.charge_limits, dashboard_version=site.version,
            vehicle=site.vehicle, charger=site.charger, heating=site.heating,
            night_schedule=site.schedule.label, night_examples=night_charging.examples(site.schedule),
        )

    @app.get("/manifest.webmanifest")
    def manifest():
        return send_from_directory(
            app_mode_dir, "manifest.webmanifest", mimetype="application/manifest+json"
        )

    @app.get("/app-assets/<path:filename>")
    def app_asset(filename):
        return send_from_directory(app_mode_dir, filename)

    @app.get("/service-worker.js")
    def service_worker():
        response = send_from_directory(
            app_mode_dir,
            "service-worker.js",
            mimetype="application/javascript",
        )
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @app.get("/data")
    def data():
        return jsonify(dashboard_payload(snapshot(), config().version))

    @app.get("/history/power")
    def power_history():
        rows = power_rows()
        return render_template("power_history.html", rows=rows, simulation=config().simulation,
                               has_data=bool(rows and any(len(row) > 1 for row in rows)))

    def history_json(rows):
        if rows is None:
            return jsonify(error="History temporarily unavailable."), 503
        return jsonify(rows)

    @app.get("/history/daily")
    def daily_history():
        return history_json(read_daily())

    @app.get("/history/charging")
    def charging_history():
        return history_json(read_charging())

    @app.get("/history/viessmann")
    def viessmann_history():
        hours = heating_hours()
        if hours is None:
            return history_json(None)
        return history_json({"hours": hours[-24:], "hourly_profile": hourly_profile(hours)})

    @app.get("/heating")
    def heating():
        return heating_page(heating_hours(), heating_readings(), config().simulation)
