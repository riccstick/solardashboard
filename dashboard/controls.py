"""Local-only command endpoints. Register separately from the read-only dashboard."""

from collections.abc import Callable
from urllib.parse import urlsplit

from flask import Flask, current_app, jsonify, request

from core.devices import Provider

from . import DashboardConfig

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def local_controls_allowed(*, simulation: bool):
    return (not simulation
            and current_app.config.get("LOCAL_CONTROLS_LOOPBACK_BIND", False)
            and request.remote_addr in {"127.0.0.1", "::1"}
            and urlsplit(request.host_url).hostname in LOOPBACK_HOSTS
            and not any(
                name.lower().startswith("x-forwarded-")
                or name.lower() in {"forwarded", "via", "x-real-ip"}
                for name in request.headers.keys()
            ))


def local_control_request_allowed(site: DashboardConfig):
    return (local_controls_allowed(simulation=site.simulation)
            and request.headers.get("Origin") == request.host_url.rstrip("/")
            and request.headers.get("X-Dashboard-Config") == site.version)


def register_controls(
    app: Flask, *, config: Callable[[], DashboardConfig], get_vehicle: Callable, get_charger: Callable,
    legacy_vehicle: Provider | None = None, legacy_charger: Provider | None = None,
):
    """Resolve devices only after checking request origin and provider capabilities."""

    @app.post("/charger/mode")
    @app.post("/wattpilot/mode")
    def charger_mode():
        site = config()
        if not local_control_request_allowed(site):
            return jsonify(message="Mode changes require the local dashboard."), 403
        body = request.get_json(silent=True)
        mode = body.get("mode") if isinstance(body, dict) else None
        legacy = request.path.startswith("/wattpilot/")
        if not site.charger.modes or (legacy and site.charger is not legacy_charger):
            return jsonify(message="Mode changes unavailable."), 404
        if mode not in site.charger.modes:
            return jsonify(message="Unsupported charging mode."), 400
        charger = get_charger()
        if charger is None:
            return jsonify(message="Charger unavailable."), 503
        message, status = charger.request_mode(mode)
        return jsonify(message=message), status

    @app.post("/vehicle/charge-limit")
    @app.post("/polestar/charge-limit")
    def vehicle_charge_limit():
        site = config()
        if not local_control_request_allowed(site):
            return jsonify(message="Charge limits require the local dashboard."), 403
        body = request.get_json(silent=True)
        level = body.get("level") if isinstance(body, dict) else None
        legacy = request.path.startswith("/polestar/")
        if not site.vehicle.charge_limits or (legacy and site.vehicle is not legacy_vehicle):
            return jsonify(message="Charge limits unavailable."), 404
        if type(level) is not int or level not in site.vehicle.charge_limits:
            return jsonify(message="Unsupported charge limit."), 400
        vehicle = get_vehicle()
        if vehicle is None:
            return jsonify(message="Vehicle unavailable."), 503
        message, status = vehicle.request_charge_limit(level)
        return jsonify(message=message), status

    @app.post("/vehicle/preheat/stop")
    def vehicle_stop_preheat():
        return vehicle_preheat(stop=True)

    @app.post("/vehicle/preheat")
    @app.post("/polestar/preheat")
    def vehicle_preheat(*, stop=False):
        site = config()
        # Loopback plus a literal local host blocks remote clients and DNS rebinding.
        # Browsers must also send the same Origin before any vehicle command can run.
        if not site.preheat_enabled or not local_control_request_allowed(site):
            return jsonify(message="Preheat is only available from the enabled local dashboard."), 403
        legacy = request.path.startswith("/polestar/")
        if not site.vehicle.preheat or (legacy and site.vehicle is not legacy_vehicle):
            return jsonify(message="Preheat unavailable."), 404
        if stop and not site.vehicle.stop_preheat:
            return jsonify(message="Stopping preheat unavailable."), 404
        vehicle = get_vehicle()
        if vehicle is None:
            return jsonify(message="Vehicle is not configured."), 503
        if stop:
            run_id = request.headers.get("X-Preheat-Run")
            if not run_id:
                return jsonify(message="Refresh the dashboard before stopping preheat."), 409
            message, status = vehicle.request_stop_preheat(run_id)
        else:
            message, status = vehicle.request_preheat()
        snapshot = vehicle.snapshot()
        return jsonify(
            message=message, preheat_state=snapshot.get("preheat_state"),
            preheat_run_id=snapshot.get("preheat_run_id"),
            preheat_pending=snapshot.get("preheat_pending"),
            preheat_instance_id=snapshot.get("preheat_instance_id"),
            preheat_revision=snapshot.get("preheat_revision"),
            verification_required=snapshot.get("verification_required", False),
        ), status
