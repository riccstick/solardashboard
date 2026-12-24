"""Local OAuth routes for the Viessmann integration."""

from flask import Blueprint, current_app, redirect, request, url_for

from .viessmann import ViessmannError


def authorization_routes(get_monitor):
    authorization = Blueprint("viessmann", __name__)

    @authorization.get("/viessmann/connect")
    def viessmann_connect():
        heat_pump = get_monitor()
        if heat_pump is None:
            return "Viessmann authorization is unavailable in simulation mode.", 404
        if request.remote_addr not in {"127.0.0.1", "::1"}:
            return "Connect Viessmann from the computer running the dashboard.", 403
        try:
            origin = heat_pump.authorization_origin()
            if request.host_url.rstrip("/") != origin:
                return redirect(f"{origin}/viessmann/connect")
            state, authorization_url = heat_pump.begin_authorization()
        except ViessmannError as error:
            return str(error), 400
        response = redirect(authorization_url)
        response.set_cookie("viessmann_oauth_state", state, max_age=600, httponly=True,
                            samesite="Lax", path="/viessmann/callback")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


    @authorization.get("/viessmann/callback")
    def viessmann_callback():
        heat_pump = get_monitor()
        if heat_pump is None:
            return "Viessmann authorization is unavailable in simulation mode.", 404
        if request.remote_addr not in {"127.0.0.1", "::1"}:
            return "Connect Viessmann from the computer running the dashboard.", 403
        try:
            heat_pump.finish_authorization(
                request.args.get("state"), request.cookies.get("viessmann_oauth_state"),
                request.args.get("code"), denied=bool(request.args.get("error")),
            )
            response = redirect(url_for("index"))
        except (ViessmannError, OSError) as error:
            message = str(error) if isinstance(error, ViessmannError) else "Could not save Viessmann tokens."
            if not isinstance(error, ViessmannError) or error.reauthorize:
                heat_pump._set_error(message, reauthorize=True)
            response = current_app.make_response((f"{message} Return to the dashboard and try again.", 400))
        response.delete_cookie("viessmann_oauth_state", path="/viessmann/callback")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    return authorization
