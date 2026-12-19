"""Read-only comparison with the site's daily 00:00–04:00 Fronius rule."""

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


def track_session(previous, reading, local_time):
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
    if state == "charging" and (local_time.hour < 4 or continuing):
        reading["overnight_charge_at"] = stamp
    elif state == "unknown" and reading.get("connected") and continuing:
        reading["overnight_charge_at"] = last_charge
    reading["overnight"] = "overnight_charge_at" in reading


def decision(hour, state, overnight=False):
    if state == "unknown":
        return "No recommendation", "Waiting for a reliable Wattpilot reading."
    if hour < 4:
        if state == "charging":
            return "Hold home battery", "Car charging. Block both battery charging and discharging."
        return "Allow scheduled charging", "Car idle. Let the inverter follow its overnight charging schedule."
    if state == "charging" and overnight:
        return "Block discharge", "Overnight car charging continues. Allow solar charging of the home battery."
    return "Normal operation", "No overnight override. Leave battery management to the inverter."


def preview(data, local_time):
    charger = data.get("wattpilot")
    if not charger or not charger.get("configured"):
        return None
    if data.get("error") or data.get("stale"):
        action, reason = "No recommendation", "Waiting for a fresh inverter reading."
    else:
        state = car_state(charger) if data.get("simulation") or fresh(charger, local_time) else "unknown"
        action, reason = decision(local_time.hour, state, charger.get("overnight", False))
    return {"time": local_time.strftime("%H:%M"), "action": action, "reason": reason}


def examples():
    cases = (
        ("00:30 · Car charging", 0, "charging", True),
        ("02:00 · Car finished or unplugged", 2, "idle", False),
        ("04:15 · Still charging from overnight", 4, "charging", True),
        ("04:30 · Overnight charging finished", 4, "idle", False),
        ("12:00 · New daytime charge", 12, "charging", False),
        ("01:00 · Wattpilot offline", 1, "unknown", False),
    )
    return [(label, *decision(hour, state, overnight)) for label, hour, state, overnight in cases]
