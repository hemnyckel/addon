"""Läser Wall Connector i HA; styrning och lastbalansering ligger utanför reläet."""
from __future__ import annotations

import asyncio
import re
import time

from .phases import PhaseMeter


def _status(connected: str | None, contactor: str | None, watts: float | None) -> str:
    if connected == "on" and contactor == "on" and watts is not None and watts >= 500:
        return "charging"
    if connected == "off" and contactor == "off":
        return "disconnected"
    if connected == "on" and contactor == "off":
        return "plugged"
    if connected == "on" and contactor == "on":
        return "connected_unknown" if watts is None else "plugged"
    return "unknown"


class WallConnector:
    def __init__(self, meter: PhaseMeter, prefix: str) -> None:
        self.meter = meter
        self.prefix = prefix
        self._cached: dict | None = None
        self._cached_at = 0.0
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(re.fullmatch(r"[a-z0-9_]+", self.prefix))

    async def read(self) -> dict | None:
        if not self.configured:
            return None
        async with self._lock:
            if self._cached and time.monotonic() - self._cached_at < 3:
                return self._cached

            async def binary(ending: str) -> str | None:
                data = await self.meter.read_entity(f"binary_sensor.{self.prefix}_{ending}")
                return data.get("state") if data else None

            connected, contactor, power, *phases = await asyncio.gather(
                binary("vehicle_connected"), binary("contactor_closed"),
                self.meter.read_sensor(f"sensor.{self.prefix}_total_power", "kW"),
                *(self.meter.read_sensor(f"sensor.{self.prefix}_phase_{letter}_current", "A")
                  for letter in "abc"),
            )
            watts = round(power * 1000) if power is not None and power <= 25 else None
            self._cached = {"status": _status(connected, contactor, watts), "watts": watts, "amps": phases}
            self._cached_at = time.monotonic()
            return self._cached
