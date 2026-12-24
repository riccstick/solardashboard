"""Time helpers for solar and heat-pump history."""

import os
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def site_timezone(name):
    if name:
        return ZoneInfo(name)
    system_name = os.environ.get("TZ", "").removeprefix(":")
    if system_name:
        try:
            return ZoneInfo(system_name)
        except ZoneInfoNotFoundError:
            pass
    try:
        with open("/etc/localtime", "rb") as zone_file:
            return ZoneInfo.from_file(zone_file)
    except FileNotFoundError:
        return datetime.now().astimezone().tzinfo


def as_utc(moment, zone):
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(UTC)


def five_minute_start(moment, zone):
    utc = as_utc(moment, zone)
    return utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0)


def _hour_start(moment, zone):
    local = moment.astimezone(zone)
    start = moment - timedelta(minutes=local.minute, seconds=local.second,
                               microseconds=local.microsecond)
    if start.astimezone(zone).utcoffset() == local.utcoffset():
        return start

    # Some zones change their offset partway through a clock hour.
    end = moment
    while end - start > datetime.resolution:
        middle = start + (end - start) // 2
        if middle.astimezone(zone).utcoffset() == local.utcoffset():
            end = middle
        else:
            start = middle
    return end


def hourly_bounds(now, count, zone):
    """Return chronological UTC ranges for site clock hours, including the current one."""
    end = as_utc(now, zone) + datetime.resolution
    bounds = []
    for _ in range(count):
        start = _hour_start(end - datetime.resolution, zone)
        bounds.append((start, end))
        end = start
    return bounds[::-1]
