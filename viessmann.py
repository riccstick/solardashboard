"""Read-only Viessmann cloud integration using OAuth and PKCE."""

import base64
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from datetime import time as wall_time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import requests

from site_time import as_utc, site_timezone

AUTHORIZE_URL = "https://iam.viessmann-climatesolutions.com/idp/v3/authorize"
TOKEN_URL = "https://iam.viessmann-climatesolutions.com/idp/v3/token"
API_URL = "https://api.viessmann-climatesolutions.com/iot/v2"
DEFAULT_REDIRECT_URI = "http://localhost:8000/viessmann/callback"
AUTH_TIMEOUT_SECONDS = 600
SCHEDULE_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def next_hot_water_window(entries, now, zone):
    """Find the next scheduled start in the site's wall time."""
    if not isinstance(entries, dict):
        return None

    def minutes(value):
        if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            return None
        hour, minute = map(int, value.split(":"))
        return 60 * hour + minute

    now = as_utc(now, zone)
    today = now.astimezone(zone).date()
    for offset in range(8):
        day = today + timedelta(days=offset)
        periods = entries.get(SCHEDULE_DAYS[day.weekday()])
        if not isinstance(periods, list):
            continue
        midnight = datetime.combine(day, wall_time.min, zone)
        candidates = []
        for period in periods:
            if not isinstance(period, dict):
                continue
            start_minute = minutes(period.get("start"))
            end_minute = 1440 if period.get("end") == "24:00" else minutes(period.get("end"))
            if start_minute is None or end_minute is None or start_minute == end_minute:
                continue
            start = midnight + timedelta(minutes=start_minute)
            end = midnight + timedelta(minutes=end_minute + (1440 if end_minute < start_minute else 0))
            start_utc, end_utc = (as_utc(moment, zone) for moment in (start, end))
            # The controller's behavior in a skipped clock hour is unknown.
            if any(real.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None)
                   for real, local in ((start_utc, start), (end_utc, end))):
                continue
            if start_utc > now and end_utc > start_utc:
                candidates.append((start, end))
        if candidates:
            start, end = min(candidates)
            return {
                "weekday": start.strftime("%a"),
                "start": start.isoformat(),
                "end": end.isoformat(),
            }
    return None


class ViessmannError(Exception):
    def __init__(self, message, *, status=None, reauthorize=False, retry_after=None):
        super().__init__(message)
        self.status = status
        self.reauthorize = reauthorize
        self.retry_after = retry_after


class ViessmannMonitor:
    """Poll the latest supported heating readings without controlling the device."""

    def __init__(self, client_id, redirect_uri, token_file, interval=300, *,
                 sample_recorder=None, start_thread=True, site_zone=None):
        self.client_id = (client_id or "").strip()
        self.redirect_uri = redirect_uri or DEFAULT_REDIRECT_URI
        self.token_file = Path(token_file)
        self.interval = max(60, interval)
        self.sample_recorder = sample_recorder
        self.site_zone = site_zone or site_timezone(None)
        self.lock = threading.RLock()
        self.network_lock = threading.RLock()
        self.wake = threading.Event()
        self.pending = {}
        self.target = None
        self.use_device_features = False
        self.blocked_until = 0
        self.token = self._load_token()
        self.data = {
            "configured": bool(self.client_id),
            "connected": False,
            "authorization_required": bool(self.client_id and not self.token),
            "message": "Connect your Viessmann account" if not self.token else "Connecting to Viessmann",
        }
        if self.client_id and start_thread:
            threading.Thread(target=self._run, name="viessmann-monitor", daemon=True).start()

    def _load_token(self):
        if not self.client_id:
            return None
        try:
            token = json.loads(self.token_file.read_text(encoding="utf-8"))
            if (isinstance(token, dict) and token.get("client_id") == self.client_id
                    and isinstance(token.get("access_token"), str) and token["access_token"]
                    and isinstance(token.get("expires_at"), (int, float))
                    and math.isfinite(token["expires_at"])):
                return token
        except (OSError, ValueError, TypeError):
            pass
        return None

    def _save_token(self, payload, previous=None):
        if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
            raise ViessmannError("Viessmann returned an invalid token response.")
        try:
            expires_in = float(payload.get("expires_in", 3600))
            if not math.isfinite(expires_in) or expires_in <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise ViessmannError("Viessmann returned an invalid token expiry.") from None
        refresh_token = payload.get("refresh_token") or (previous or {}).get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ViessmannError("Viessmann did not provide a refresh token. Please reconnect.",
                                 reauthorize=True)
        token = {
            "client_id": self.client_id,
            "access_token": payload["access_token"],
            "refresh_token": refresh_token,
            "expires_at": time.time() + expires_in,
        }
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.token_file.parent, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                os.chmod(temporary_path, 0o600)
                json.dump(token, temporary)
            os.replace(temporary_path, self.token_file)
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()
        self.token = token

    def begin_authorization(self):
        if not self.client_id:
            raise ViessmannError("Configure the Viessmann client ID first.")
        self.authorization_origin()
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        with self.lock:
            now = time.monotonic()
            self.pending = {
                key: value for key, value in self.pending.items()
                if now - value[1] < AUTH_TIMEOUT_SECONDS
            }
            self.pending[state] = (verifier, now)
        query = urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "IoT User offline_access",
            "state": state,
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
        })
        return state, f"{AUTHORIZE_URL}?{query}"

    def authorization_origin(self):
        try:
            parsed = urlsplit(self.redirect_uri)
            port = parsed.port
            valid = (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
                     and parsed.path == "/viessmann/callback" and not parsed.query
                     and not parsed.fragment and not parsed.username and not parsed.password
                     and (port is None or 1 <= port <= 65535))
        except ValueError:
            valid = False
        if not valid:
            raise ViessmannError("The Viessmann redirect URI must be a local dashboard callback.")
        return f"{parsed.scheme}://{parsed.netloc}"

    def finish_authorization(self, state, cookie_state, code, denied=False):
        if (not state or not cookie_state or not state.isascii() or not cookie_state.isascii()
                or not secrets.compare_digest(state, cookie_state)):
            raise ViessmannError("Invalid Viessmann authorization state.")
        with self.lock:
            pending = self.pending.pop(state, None)
        if not pending or time.monotonic() - pending[1] >= AUTH_TIMEOUT_SECONDS:
            raise ViessmannError("Viessmann authorization expired. Please connect again.")
        if denied:
            with self.lock:
                if not self.token or self.data["authorization_required"]:
                    self._set_error("Viessmann authorization was cancelled.", reauthorize=True)
            return
        if not code:
            raise ViessmannError("Viessmann did not return an authorization code.")
        with self.network_lock:
            payload = self._token_request({
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "code": code,
                "code_verifier": pending[0],
            })
            self._save_token(payload)
            self.target = None
            with self.lock:
                self.data.update({"connected": False, "authorization_required": False,
                                  "message": "Connecting to Viessmann"})
        self.wake.set()

    def _token_request(self, data):
        try:
            response = requests.post(TOKEN_URL, data=data, timeout=(5, 20), allow_redirects=False)
        except requests.RequestException:
            raise ViessmannError("Could not reach Viessmann authorization service.") from None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code != 200:
            invalid_grant = isinstance(payload, dict) and payload.get("error") == "invalid_grant"
            raise ViessmannError(
                "Viessmann authorization failed. Check the client ID and redirect URI.",
                status=response.status_code, reauthorize=invalid_grant,
            )
        return payload

    def _refresh_token(self):
        if not self.token or not self.token.get("refresh_token"):
            raise ViessmannError("Connect your Viessmann account again.", reauthorize=True)
        payload = self._token_request({
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": self.token["refresh_token"],
        })
        self._save_token(payload, self.token)

    def _api_get(self, path, *, params=None):
        if not self.token:
            raise ViessmannError("Connect your Viessmann account.", reauthorize=True)
        if self.token["expires_at"] <= time.time() + 60:
            self._refresh_token()
        for attempt in range(2):
            try:
                response = requests.get(
                    f"{API_URL}{path}", headers={"Authorization": f"Bearer {self.token['access_token']}"},
                    params=params, timeout=(5, 20), allow_redirects=False,
                )
            except requests.RequestException:
                raise ViessmannError("Could not reach the Viessmann API.") from None
            if response.status_code == 401 and attempt == 0:
                self._refresh_token()
                continue
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                raise ViessmannError("Viessmann returned an invalid response.")
            status = payload.get("statusCode", response.status_code)
            if status == 429:
                extended = payload.get("extendedPayload")
                reset = extended.get("limitReset") if isinstance(extended, dict) else None
                try:
                    delay = max(self.interval, float(reset) / 1000 - time.time() + 1)
                    if not math.isfinite(delay):
                        raise ValueError
                except (TypeError, ValueError):
                    delay = 3600
                self.blocked_until = time.time() + delay
                raise ViessmannError("Viessmann API limit reached; waiting before retrying.",
                                     status=429, retry_after=delay)
            if status == 401:
                raise ViessmannError("Viessmann authorization expired. Please reconnect.",
                                     status=401, reauthorize=True)
            if status == 402 or payload.get("errorType") == "PACKAGE_NOT_PAID_FOR":
                raise ViessmannError("Viessmann API plan does not allow these readings "
                                     "(PACKAGE_NOT_PAID_FOR).", status=402, retry_after=3600)
            if not isinstance(status, int) or status >= 400 or response.status_code >= 400:
                raise ViessmannError(f"Viessmann API request failed (HTTP {response.status_code}).",
                                     status=response.status_code)
            return payload
        raise ViessmannError("Viessmann authorization expired. Please reconnect.", reauthorize=True)

    def _discover(self):
        payload = self._api_get("/equipment/installations", params={"includeGateways": "true"})
        installations = payload.get("data")
        if not isinstance(installations, list):
            raise ViessmannError("Viessmann returned an invalid installation list.")
        candidates = []
        for installation in installations:
            if not isinstance(installation, dict) or installation.get("id") is None:
                continue
            for gateway in installation.get("gateways") or []:
                if not isinstance(gateway, dict) or not gateway.get("serial"):
                    continue
                devices = [d for d in (gateway.get("devices") or []) if isinstance(d, dict)]
                heating = next((d for d in devices if d.get("deviceType") == "heating"
                                or any(role in {"type:heatpump", "type:boiler"}
                                       for role in (d.get("roles") or []))), None)
                device = heating or (devices[0] if devices else None)
                if device and device.get("id") is not None:
                    candidates.append((bool(heating), installation["id"], gateway["serial"], device))
        if not candidates:
            raise ViessmannError("No Viessmann heating device found in your account.")
        _, installation_id, serial, device = max(candidates, key=lambda item: item[0])
        self.target = {
            "installation_id": str(installation_id),
            "gateway_serial": str(serial),
            "device_id": str(device["id"]),
            "model": str(device.get("modelId") or "Viessmann heating"),
        }
        self.use_device_features = False

    def _features(self):
        if self.target is None:
            self._discover()
        target = self.target
        base = (f"/features/installations/{quote(target['installation_id'], safe='')}"
                f"/gateways/{quote(target['gateway_serial'], safe='')}")
        device_path = f"{base}/devices/{quote(target['device_id'], safe='')}/features"
        use_device_features = self.use_device_features
        if use_device_features:
            payload = self._api_get(device_path)
        else:
            try:
                payload = self._api_get(f"{base}/features", params={"includeDevicesFeatures": "true"})
            except ViessmannError as error:
                if error.status not in {402, 403, 404}:
                    raise
                payload = self._api_get(device_path)
                use_device_features = True
        features = payload.get("data")
        if not isinstance(features, list):
            raise ViessmannError("Viessmann returned invalid heating readings.")
        self.use_device_features = use_device_features
        return [feature for feature in features if isinstance(feature, dict)
                and (feature.get("deviceId") is None
                     or str(feature["deviceId"]) == target["device_id"])]

    @staticmethod
    def parse_features(features, *, now=None, site_zone=None):
        available = {
            feature.get("feature"): feature for feature in features
            if isinstance(feature.get("feature"), str)
            and feature.get("isEnabled") is not False and feature.get("isReady") is not False
        }

        def prop(name, key="value"):
            properties = available.get(name, {}).get("properties", {})
            property_data = properties.get(key, {}) if isinstance(properties, dict) else {}
            return property_data if isinstance(property_data, dict) else {}

        def number(data):
            value = data.get("value")
            if isinstance(value, list):
                value = value[0] if value else None
            if isinstance(value, bool):
                return None
            try:
                value = float(value)
                return value if math.isfinite(value) else None
            except (TypeError, ValueError):
                return None

        def temperature(*names):
            for name in names:
                data = prop(name)
                if data.get("unit") not in (None, "celsius", "°C"):
                    continue
                value = number(data)
                if value is not None:
                    return value
            return None

        circuits = sorted({int(match.group(1)) for name in available
                           if (match := re.match(r"^heating\.circuits\.(\d+)\.", name))})
        circuit = circuits[0] if circuits else 0
        current = prop("heating.power.consumption.current")
        power = number(current)
        if current.get("unit") in ("kilowatt", "kW") and power is not None:
            power *= 1000
        elif current.get("unit") not in ("watt", "W"):
            power = None
        energy = prop("heating.power.consumption.total", "day")
        energy_today = number(energy) if energy.get("unit") in ("kilowattHour", "kWh") else None

        def energy_value(name, key):
            data = prop(name, key)
            return number(data) if data.get("unit") in ("kilowattHour", "kWh") else None

        def daily_energy(kind):
            value = energy_value(f"heating.power.consumption.{kind}", "day")
            if value is None:
                value = energy_value(f"heating.power.consumption.summary.{kind}", "currentDay")
            return value

        compressor_names = sorted(name for name in available
                                  if re.fullmatch(r"heating\.compressors\.\d+", name))
        compressor_values = [prop(name, "active").get("value") for name in compressor_names]
        if any(value is True for value in compressor_values):
            compressor = True
        elif compressor_values and all(value is False for value in compressor_values):
            compressor = False
        else:
            compressor = None
        dhw = prop("heating.dhw.charging", "active").get("value")
        mode = prop(f"heating.circuits.{circuit}.operating.modes.active").get("value")
        window = None
        if prop("heating.dhw.schedule", "active").get("value") is True:
            window = next_hot_water_window(
                prop("heating.dhw.schedule", "entries").get("value"),
                now or datetime.now(timezone.utc), site_zone or site_timezone(None),
            )
        stats = "heating.compressors.0.statistics"
        starts = number(prop(stats, "starts"))
        hours_data = prop(stats, "hours")
        hours = number(hours_data) if hours_data.get("unit") in ("hour", "h") else None
        return {
            "outside_temp_c": temperature("heating.sensors.temperature.outside"),
            "hot_water_temp_c": temperature("heating.dhw.sensors.temperature.dhwCylinder",
                                            "heating.dhw.sensors.temperature.dhwCylinder.top"),
            "hot_water_target_c": temperature("heating.dhw.temperature.main"),
            "hot_water_next_window": window,
            "compressor_starts": int(starts) if starts is not None and starts >= 0 and starts.is_integer() else None,
            "compressor_hours": hours if hours is not None and hours >= 0 else None,
            "supply_temp_c": temperature(f"heating.circuits.{circuit}.sensors.temperature.supply"),
            "room_temp_c": temperature(f"heating.circuits.{circuit}.sensors.temperature.room"),
            "heating_mode": mode if isinstance(mode, str) else None,
            "compressor_active": compressor if isinstance(compressor, bool) else None,
            "hot_water_charging": dhw if isinstance(dhw, bool) else None,
            "power_w": round(power, 1) if power is not None else None,
            "energy_today_kwh": energy_today,
            "heating_today_kwh": daily_energy("heating"),
            "hot_water_today_kwh": daily_energy("dhw"),
            "compressor_heating_week_kwh": energy_value(
                "heating.compressors.0.power.consumption.heating.week", "value"
            ),
            "compressor_hot_water_week_kwh": energy_value(
                "heating.compressors.0.power.consumption.dhw.week", "value"
            ),
        }

    def _set_error(self, message, *, reauthorize=False):
        with self.lock:
            self.data.update({"connected": False, "authorization_required": reauthorize,
                              "message": message})

    def poll_once(self):
        if not self.client_id:
            return self.interval
        if not self.token:
            self._set_error("Connect your Viessmann account", reauthorize=True)
            return self.interval
        with self.lock:
            if self.data.get("authorization_required"):
                return self.interval
        if self.blocked_until > time.time():
            return max(self.interval, self.blocked_until - time.time())
        try:
            with self.network_lock:
                features = self._features()
                collected_at = datetime.now(timezone.utc)
                readings = self.parse_features(features, now=collected_at, site_zone=self.site_zone)
                snapshot = {
                    "configured": True, "connected": True, "authorization_required": False,
                    "message": ("Connected" if any(value is not None for value in readings.values())
                                else "Connected; no supported heating readings"),
                    "model": self.target["model"],
                    "updated_at": collected_at.isoformat(), **readings,
                }
                if self.sample_recorder:
                    try:
                        self.sample_recorder(snapshot, collected_at)
                    except Exception:
                        snapshot["message"] = "Connected; history could not be saved"
                with self.lock:
                    self.data = snapshot
        except ViessmannError as error:
            self._set_error(str(error), reauthorize=error.reauthorize)
            return error.retry_after or self.interval
        except (OSError, ValueError, TypeError, KeyError):
            self._set_error("Could not read Viessmann data. Check the local token file and API.")
        return self.interval

    def _run(self):
        while True:
            delay = self.poll_once()
            self.wake.wait(delay)
            self.wake.clear()

    def snapshot(self):
        with self.lock:
            return dict(self.data)
