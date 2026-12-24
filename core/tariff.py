"""Site prices and daily charging window. No hardware or network access."""

import math
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class EnergyTariff:
    import_price: float = 0.30
    feed_in_price: float = 0.08
    currency: str = "€"

    @classmethod
    def from_settings(cls, settings):
        def price(key, default):
            value = float(settings.get(key, default))
            if not math.isfinite(value):
                raise ValueError(f"{key} must be a finite price.")
            return value

        return cls(price("ELECTRICITY_PRICE_PER_KWH", cls.import_price),
                   price("FEED_IN_TARIFF_PER_KWH", cls.feed_in_price),
                   settings.get("CURRENCY_SYMBOL", cls.currency))

    def solar_value(self, local_wh, exported_wh):
        return round(local_wh / 1000 * self.import_price + exported_wh / 1000 * self.feed_in_price, 2)


def minute_of_day(value):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Use HH:MM between 00:00 and 23:59.")
    return int(value[:2]) * 60 + int(value[3:])


def clock_label(minute):
    hour, minute = divmod(minute % 1440, 60)
    return f"{hour:02d}:{minute:02d}"


@dataclass(frozen=True)
class NightSchedule:
    """Local wall-clock minutes, inclusive start and exclusive end."""

    start: int = 0
    end: int = 240
    minimum_w: int = 3750

    @classmethod
    def from_settings(cls, settings):
        start = minute_of_day(settings.get("NIGHT_CHARGING_START", clock_label(cls.start)).strip())
        end = minute_of_day(settings.get("NIGHT_CHARGING_END", clock_label(cls.end)).strip())
        if start == end:
            raise ValueError("NIGHT_CHARGING_START and NIGHT_CHARGING_END must differ.")
        watts = settings.get("NIGHT_CHARGING_MIN_W", str(cls.minimum_w)).strip()
        if not watts.isdecimal() or int(watts) <= 0:
            raise ValueError("NIGHT_CHARGING_MIN_W must be a positive whole number of watts.")
        return cls(start, end, int(watts))

    @property
    def duration(self):
        return (self.end - self.start) % 1440

    def contains(self, minute):
        return (minute - self.start) % 1440 < self.duration

    @property
    def label(self):
        power = f"{self.minimum_w / 1000:.3f}".rstrip("0").rstrip(".")
        return f"{clock_label(self.start)}–{clock_label(self.end)} minimum charge of {power} kW"
