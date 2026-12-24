"""Deterministic, hardware-free inverter scenarios."""

import time
from dataclasses import dataclass

from core.inverter import InverterReading


@dataclass(frozen=True, kw_only=True)
class SimulatedReading(InverterReading):
    """Keep simulated device cards synchronized with this exact power sample."""

    phase: float
    scenario: str
    car_w: int


class SimulatedInverter:
    CYCLE_SECONDS = 80

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started_at = clock()

    def read(self) -> SimulatedReading:
        elapsed = self.clock() - self.started_at
        phase = elapsed % self.CYCLE_SECONDS
        if phase < 16:
            scenario = "Solar surplus · battery charging"
            pv, load, grid, battery, car = 5600, 1100, -2100, -2400, 0
        elif phase < 32:
            scenario = "Cloud cover · battery supporting home"
            pv, load, grid, battery, car = 850, 3300, 650, 1800, 0
        elif phase < 56:
            scenario = "Polestar charging"
            car = 7400
            pv, load, battery = 4900, 8800, 1200
            grid = load - pv - battery
        elif phase < 68:
            scenario = "Strong export"
            pv, load, grid, battery, car = 7200, 1350, -2850, -3000, 0
        else:
            scenario = "Backup mode · grid meter offline"
            pv, load, grid, battery, car = 0, 820, None, 820, 0

        return SimulatedReading(
            solar_w=pv, load_w=load, grid_w=grid, battery_w=battery,
            battery_soc_pct=72 + 4 * ((elapsed % 40) / 40),
            battery_temp_c=24.6, self_consumption_pct=78.0,
            phase=phase, scenario=scenario, car_w=car,
        )
