"""Elmätarens tre strömmar. Läser Home Assistant utan att styra något."""
from __future__ import annotations

import asyncio
import math
import time
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from httpx import HTTPError

from .config import Config
from .ha import HaClient


class PhaseWindow(str, Enum):
    LIVE = "15m"
    DAY = "24h"
    WEEK = "7d"

    @property
    def layout(self) -> tuple[int, int]:
        """Antal intervall och sekunder per intervall."""
        return {
            self.LIVE: (180, 5),
            self.DAY: (288, 300),
            self.WEEK: (168, 3600),
        }[self]


def _amps(value: Any) -> float | None:
    try:
        amps = float(value)
    except (ValueError, TypeError):
        return None
    return round(amps, 3) if math.isfinite(amps) and 0 <= amps <= 1000 else None


def _history_maxima(rows: list[dict], start: int, step: int, count: int) -> list[float | None]:
    # Recorder sparar ändringar, inte varje telegram. En oförändrad nivå
    # ligger kvar till nästa ändring, även när den ändringen är unavailable.
    changes = sorted((row["lu"], _amps(row.get("s"))) for row in rows
                     if isinstance(row.get("lu"), (int, float)))
    index = 0
    held = None
    maxima: list[float | None] = []
    for boundary in range(start, start + step * count, step):
        while index < len(changes) and changes[index][0] <= boundary:
            _, held = changes[index]
            index += 1
        peak = held
        while index < len(changes) and changes[index][0] < boundary + step:
            _, held = changes[index]
            index += 1
            if held is not None:
                peak = held if peak is None else max(peak, held)
        # För intervall som delvis saknar data sparas uppmätt topp; ett helt
        # tomt intervall skickas som null och ritas som en lucka.
        maxima.append(peak)
    return maxima


class PhaseMeter:
    def __init__(self, cfg: Config, ha: HaClient) -> None:
        self.cfg = cfg
        self.ha = ha
        self._live_lock = asyncio.Lock()
        self._live: dict[str, Any] | None = None
        self._history_locks = {window: asyncio.Lock() for window in PhaseWindow}
        self._history: dict[PhaseWindow, dict[str, Any]] = {}

    async def live(self) -> dict[str, Any]:
        if not self.cfg.phase_meter_configured:
            return {"enabled": False}
        async with self._live_lock:
            if self._live and time.time() - self._live["at"] < 1:
                return self._live
            states = await asyncio.gather(*(self.read_sensor(entity, "A")
                                            for entity in self.cfg.phase_current_entities))
            self._live = {
                "enabled": True,
                "at": time.time(),
                "amps": states,
                "main_fuse": self.cfg.phase_main_fuse_amps,
                "goal": self.cfg.phase_goal_amps,
                "estimated": self.cfg.phase_current_estimated,
            }
            return self._live

    async def read_sensor(self, entity: str, unit: str) -> float | None:
        state = await self.read_entity(entity)
        # En mätare kan rapportera samma tal länge. Portalens last_updated
        # visar senaste ändring, inte telegramtid. Mätaren signalerar själv
        # bortfall som unavailable/unknown; de värdena blir aldrig 0 A.
        if not state or state.get("attributes", {}).get("unit_of_measurement") != unit:
            return None
        if unit == "A":
            return _amps(state.get("state"))
        try:
            value = float(state["state"])
        except (KeyError, ValueError, TypeError):
            return None
        return value if math.isfinite(value) and 0 <= value <= 50_000 else None

    async def read_entity(self, entity: str) -> dict[str, Any] | None:
        try:
            return await self.ha.entity_details(entity, timeout=3.0)
        except (HTTPError, ValueError):
            return None

    async def history(self, window: PhaseWindow) -> dict[str, Any] | None:
        count, step = window.layout
        async with self._history_locks[window]:
            # Ge Recorder tid att skriva råvärdet och hinna aggregera för de
            # längre vyerna. Telefonen ritar färska värden i slutet av livegrafen.
            lag = 6 if window == PhaseWindow.LIVE else 90
            end = (int(time.time()) - lag) // step * step
            previous = self._history.get(window)
            if previous and previous["start"] + step * count == end:
                return previous
            start = end - step * count
            entities = self.cfg.phase_current_entities
            payload: dict[str, Any] = {
                "start_time": datetime.fromtimestamp(start, UTC).isoformat(),
                "end_time": datetime.fromtimestamp(end, UTC).isoformat(),
            }
            if window == PhaseWindow.LIVE:
                payload.update(type="history/history_during_period", entity_ids=entities,
                               minimal_response=True, no_attributes=True, significant_changes_only=False)
            else:
                payload.update(type="recorder/statistics_during_period", statistic_ids=entities,
                               period="5minute" if window == PhaseWindow.DAY else "hour", types=["max"])
            try:
                reply = await self.ha.send_command(payload, timeout=6)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                return None  # HA kopplade ned kommandokanalen
            if not reply or not reply.get("success") or not isinstance(reply.get("result"), dict):
                return None
            result = reply["result"]
            series = []
            for entity in entities:
                rows = result.get(entity, [])
                if window == PhaseWindow.LIVE:
                    series.append(_history_maxima(rows, start, step, count))
                else:
                    by_start = {row["start"]: _amps(row.get("max")) for row in rows if "start" in row}
                    series.append([by_start.get(t * 1000) for t in range(start, end, step)])
            history = {"start": start, "step": step, "series": series}
            self._history[window] = history
            return history
