"""Polestar cloud telemetry and vehicle controls."""

import asyncio
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from core.workers import AsyncWorker

from .polestar_preheat import start_climate_once, stop_climate_once


@dataclass(frozen=True)
class ChargeLimitRequest:
    vin: str
    level: int
    check_until: float


class PolestarMonitor:
    """Poll Polestar telemetry and handle explicit preheat and charge-limit requests."""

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
    PREHEAT_BUSY_STATES = {"starting", "running", "stopping", "unconfirmed", "stop_unconfirmed"}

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
        self.preheat_vin = None
        self.preheat_run_id = None
        self.preheat_start_until = 0.0
        self.preheat_stop_until = 0.0
        self.preheat_started_at = None
        self.preheat_updated_at = 0.0
        self.data = {"configured": bool(email and password), "connected": False}
        self._worker = AsyncWorker("polestar-monitor", self._poll_loop)
        if self.data["configured"]:
            self._worker.start()

    def close(self):
        self._worker.close()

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

    def _record_preheat_state(self, state, *, requested=False, vin=None):
        with self.lock:
            now = time.monotonic()
            vin = vin.upper() if vin else self.vin
            if vin and self.preheat_vin and vin != self.preheat_vin:
                # Never carry a running session or stop grace period to another car.
                self.preheat_state = self.preheat_vin = self.preheat_run_id = None
                self.preheat_started_at = None
                self.preheat_stop_until = self.preheat_retry_at = 0.0
            if state is None:
                return
            # The provider can briefly return the old idle state after receiving a command.
            if state == "idle" and now < self.preheat_start_until:
                return
            # A stop can also be followed by a cached active reading.
            if state in ("running", "starting") and now < self.preheat_stop_until:
                return
            if state in ("running", "starting"):
                self.preheat_stop_until = 0.0
            if state == "running":
                if self.preheat_state != "running" or self.preheat_vin != vin:
                    self.preheat_run_id = uuid4().hex if vin else None
                self.preheat_vin = vin
            if state in self.PREHEAT_BUSY_STATES:
                # The SDK exposes no vehicle timestamp. Repeated reads must not extend the run.
                if requested or self.preheat_started_at is None:
                    self.preheat_started_at = now
            else:
                self.preheat_started_at = None
                self.preheat_vin = None
                self.preheat_run_id = None
                self.preheat_stop_until = 0.0
                if state == "idle" and self.preheat_state in self.PREHEAT_BUSY_STATES:
                    self.preheat_retry_at = 0.0
            self.preheat_state = state
            self.preheat_updated_at = now
            if requested:
                self.preheat_start_until = now + self.PREHEAT_STATUS_GRACE_SECONDS
            elif state != "starting":
                self.preheat_start_until = 0.0

    def _await_preheat_stop(self, *, confirmed):
        with self.lock:
            now = time.monotonic()
            self.preheat_state = "stopping" if confirmed else "stop_unconfirmed"
            self.preheat_updated_at = now
            self.preheat_stop_until = now + self.PREHEAT_STATUS_GRACE_SECONDS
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
                self._record_preheat_state(climate, vin=selected.vin)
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
        return self._request_preheat(stop=False)

    def request_stop_preheat(self, run_id):
        return self._request_preheat(stop=True, run_id=run_id)

    def _request_preheat(self, *, stop, run_id=None):
        from polestar_api.exceptions import MfaRequiredError

        if not self.cloud_lock.acquire(blocking=False):
            return "Polestar is busy. Try again shortly.", 409
        with self.lock:
            self.preheat_pending = True
        attempted_preheat = False
        dispatched = False
        result = None
        action = "Stop" if stop else "Preheat"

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
            if stop and snapshot["preheat_state"] != "running":
                return "Preheat is not confirmed running.", 409
            # The cloud lock prevents a poll from changing the target before dispatch.
            if stop and (not run_id or run_id != snapshot["preheat_run_id"]):
                return "Stop cancelled. The car or preheat session changed.", 409
            if not stop and snapshot["preheat_state"] in self.PREHEAT_BUSY_STATES:
                return "Cabin preheating is already starting or running.", 409
            if not stop and time.monotonic() < self.preheat_retry_at:
                return "Wait one minute between preheat attempts.", 429
            attempted_preheat = True
            result = asyncio.run(asyncio.wait_for(
                self._send_preheat(stop=stop, on_dispatch=mark_dispatched), self.PREHEAT_TIMEOUT_SECONDS,
            ))
            if result[1] in (200, 202):
                if stop:
                    self._await_preheat_stop(confirmed=True)
                else:
                    self._record_preheat_state("starting", requested=True)
            return result
        except MfaRequiredError:
            with self.lock:
                self.data.pop("error", None)
                self.data.update({"connected": False, "verification_required": True})
            return "Complete verification at polestar.com first.", 409
        except TimeoutError:
            return f"{action} not confirmed. Check the Polestar app before retrying.", 504
        except Exception:
            return f"{action} not confirmed. Check the Polestar app before retrying.", 502
        finally:
            if dispatched and (result is None or result[1] not in {200, 202, 409}):
                # The command may have reached the car even without a reply.
                if stop:
                    self._await_preheat_stop(confirmed=False)
                else:
                    self._record_preheat_state("unconfirmed", requested=True)
            with self.lock:
                self.preheat_pending = False
            self.cloud_lock.release()
            if attempted_preheat and self.snapshot()["preheat_state"] in self.PREHEAT_BUSY_STATES:
                self._wake_poller()

    async def _send_preheat(self, *, stop=False, on_dispatch=None):
        from polestar_api import PolestarApi
        from polestar_api.models.invocation import InvocationStatus

        action = "Stop" if stop else "Preheat"
        async with PolestarApi(email=self.email, password=self.password, token_store=self.token_store) as api:
            vehicles = await api.get_vehicles()
            car = self._command_vehicle(vehicles)
            if car is None:
                if self.vin:
                    return "Configured Polestar VIN was not found or is ambiguous.", 409
                return f"{action} needs one vehicle. Set POLESTAR_VIN to select your car.", 409
            if stop and car.vin.upper() != self.preheat_vin:
                return "The selected car changed. Refresh its climate status.", 409

            state = await self._read_preheat_state(car)
            if state is None:
                return "Cannot verify cabin climate status. Check the Polestar app.", 503
            self._record_preheat_state(state, vin=car.vin)
            if stop:
                if state != "running" or self.snapshot()["preheat_state"] != "running":
                    return "Preheat is not confirmed running.", 409
            elif state in self.PREHEAT_BUSY_STATES:
                if self.snapshot()["preheat_state"] == "unknown":
                    return "Preheat status is stale. Check the Polestar app.", 409
                return "Cabin preheating is already starting or running.", 409

            send = stop_climate_once if stop else start_climate_once
            result = await send(api, car.vin, on_dispatch=on_dispatch)
        status = getattr(getattr(result, "response", None), "status", None)
        if stop and status in {InvocationStatus.SUCCESS, InvocationStatus.SENT, InvocationStatus.DELIVERED}:
            return "Stop requested. Waiting for the car to report idle.", 202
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
            return f"Polestar rejected the {action.lower()} request.", 409
        return f"{action} not confirmed. Check the Polestar app before retrying.", 502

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
                expired = now - self.preheat_started_at >= self.PREHEAT_STATUS_EXPIRY_SECONDS
                if expired and now >= self.preheat_stop_until:
                    state = "unknown"
                elif now - self.preheat_updated_at >= self.PREHEAT_STATUS_GRACE_SECONDS:
                    state = "stop_unconfirmed" if self.preheat_stop_until else "unconfirmed"
            # Order both HTTP responses under the same lock. A new monitor
            # starts a new sequence regardless of changes to the wall clock.
            self.preheat_revision += 1
            return {
                **self.data, "preheat_state": state, "preheat_pending": self.preheat_pending,
                "preheat_run_id": self.preheat_run_id if state == "running" else None,
                "charge_limit_requested": limit.level if limit else None,
                "charge_limit_pending": limit is not None and time.monotonic() < limit.check_until,
                "preheat_instance_id": self.preheat_instance_id, "preheat_revision": self.preheat_revision,
                "verification_required": self.data.get("verification_required", False),
            }
