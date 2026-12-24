"""Read-only comparison with the site's daily charging schedule."""

from core.tariff import NightSchedule, clock_label

DEFAULT_SCHEDULE = NightSchedule()
NIGHT_TRIAL_SECONDS = 5 * 86400

MAX_SAMPLE_AGE = 10
MIN_CHARGING_W = 15


def car_state(charger):
    if not charger.get("connected"):
        return "unknown"
    status = charger.get("status")
    watts = charger.get("power_w")
    if not charger.get("power_available", True) or watts is None or watts < 0:
        return "unknown"
    if status == "Charging" and watts >= MIN_CHARGING_W:
        return "charging"
    if status in ("Ready", "Complete", "Not connected") and watts < MIN_CHARGING_W:
        return "idle"
    return "unknown"


def fresh(charger, now):
    stamp = charger.get("observed_at")
    return stamp is not None and 0 <= now.timestamp() - stamp <= MAX_SAMPLE_AGE


def track_session(previous, reading, local_time, *, schedule=DEFAULT_SCHEDULE):
    """Track continuous overnight charging even when the dashboard is closed."""
    stamp = local_time.timestamp()
    reading["observed_at"] = stamp
    state = car_state(reading)
    last_charge = previous.get("overnight_charge_at")
    continuing = (
        previous.get("connected") and last_charge is not None
        and 0 <= stamp - last_charge <= MAX_SAMPLE_AGE
    )
    # Conflicting samples cannot extend the grace period or authorize a decision.
    if state == "charging" and (schedule.contains(local_time.hour * 60 + local_time.minute) or continuing):
        reading["overnight_charge_at"] = stamp
    elif state == "unknown" and reading.get("connected") and continuing:
        reading["overnight_charge_at"] = last_charge
    reading["overnight"] = "overnight_charge_at" in reading


def decision(hour, state, overnight=False, *, minute=0, schedule=DEFAULT_SCHEDULE):
    if state == "unknown":
        return "No recommendation", "Waiting for a reliable charger reading."
    if schedule.contains(hour * 60 + minute):
        if state == "charging":
            return "Hold home battery", "Car charging. Block both battery charging and discharging."
        return "Allow scheduled charging", "Car idle. Let the inverter follow its overnight charging schedule."
    if state == "charging" and overnight:
        return "Block discharge", "Overnight car charging continues. Allow solar charging of the home battery."
    return "Normal operation", "No overnight override. Leave battery management to the inverter."


def preview(data, local_time, *, schedule=DEFAULT_SCHEDULE):
    charger = data.get("charger", data.get("wattpilot"))
    if not charger or not charger.get("configured"):
        return None
    if data.get("error") or data.get("stale"):
        action, reason = "No recommendation", "Waiting for a fresh inverter reading."
    else:
        state = car_state(charger) if data.get("simulation") or fresh(charger, local_time) else "unknown"
        action, reason = decision(local_time.hour, state, charger.get("overnight", False),
                                  minute=local_time.minute, schedule=schedule)
    return {"time": local_time.strftime("%H:%M"), "action": action, "reason": reason}


def examples(schedule=DEFAULT_SCHEDULE):
    inside = schedule.duration - 1
    outside = 1440 - schedule.duration - 1
    cases = (
        (schedule.start + min(30, inside), "Car charging", "charging", True),
        (schedule.start + schedule.duration // 2, "Car finished or unplugged", "idle", False),
        (schedule.end + min(15, outside), "Still charging from overnight", "charging", True),
        (schedule.end + min(30, outside), "Overnight charging finished", "idle", False),
        (schedule.end + min(480, outside), "New charge outside window", "charging", False),
        (schedule.start + min(60, inside), "Charger offline", "unknown", False),
    )
    return [
        (f"{clock_label(at)} · {label}", *decision(at // 60, state, overnight, minute=at % 60, schedule=schedule))
        for at, label, state, overnight in cases
    ]
