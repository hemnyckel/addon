"""Frivilliga maskinstarter och uppskattade lastprofiler, lokalt i reläet."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from statistics import median
from typing import Any

from .config import Config
from .phases import PhaseMeter
from .store import Store

_LOGGER = logging.getLogger(__name__)
_DAY = 86400
_RETENTION = 30 * _DAY
_SAMPLE = 5
_BASELINE = 120
_AUTO_MAX = 6 * 3600
_AUTO_KEY = "machines_auto_dishwasher"


@dataclass(frozen=True)
class Appliance:
    id: str
    title: str
    symbol: str
    minutes: int


APPLIANCES = {
    item.id: item for item in (
        Appliance("washer", "Tvättmaskin", "washer", 180),
        Appliance("dryer", "Torktumlare", "dryer", 150),
        Appliance("dishwasher", "Diskmaskin", "dishwasher", 240),
        Appliance("oven", "Ugn", "oven", 90),
        Appliance("hob", "Spishäll", "cooktop", 60),
        Appliance("microwave", "Mikro", "microwave", 5),
    )
}


def _analyse(samples: list[dict], start: float, end: float, goal: int, *, measured: bool = False) -> dict:
    """Jämför stabil baslinje med uthålliga ökningar; bevara även absoluta toppar."""
    before = [s for s in samples if s["at"] < start and all(s[key] is not None for key in ("l1", "l2", "l3"))]
    during = [s for s in samples if start <= s["at"] < end]
    valid = [s for s in during if all(s[key] is not None for key in ("l1", "l2", "l3"))]
    watts = [r["watts"] for r in during if measured and r["watts"] is not None]
    keys = ("l1", "l2", "l3")
    result: dict[str, Any] = {
        "quality": "missing",
        "watts": round(max(watts)) if watts else None,
        "house_peaks": [max((s[key] for s in during if s[key] is not None), default=None) for key in keys],
    }
    if len(before) < 14 or len(valid) < max(4, (end - start) / _SAMPLE * 0.8):
        return result
    columns = [[s[key] for s in before] for key in keys]
    baseline = [median(column) for column in columns]
    if any(max(column) - min(column) > 2.0 for column in columns):
        return result | {"quality": "unstable"}

    # Enstaka spikar räcker inte för att tillskriva en apparat lasten.
    # 3 prover för mikron, 6 för längre program. Räkna bara obrutna fönster.
    width = 3 if end - start <= 300 else 6
    smoothed = [
        (chunk[-1]["at"], [median(s[key] for s in chunk) for key in keys])
        for i in range(len(valid) - width + 1)
        if (chunk := valid[i:i + width])[-1]["at"] - chunk[0]["at"] <= width * _SAMPLE
        and (not measured or all(s["watts"] is not None and s["watts"] >= 300 for s in chunk))
    ]
    if not smoothed:
        return result
    deltas = [max(0, max(values[p] for _, values in smoothed) - baseline[p]) for p in range(3)]
    strongest = max(range(3), key=deltas.__getitem__)
    if deltas[strongest] < 0.8:
        return result | {"quality": "no_signal"}
    peak_at = max(smoothed, key=lambda x: x[1][strongest])[0]
    # Om de andra faserna också stiger blir det inget antagande om enfaslast.
    single = all(delta <= max(0.7, deltas[strongest] * 0.18)
                 for p, delta in enumerate(deltas) if p != strongest)
    replays = None
    if single:
        # Jämför samma tidssteg mot andra faser. Använd aldrig en fristående
        # dygnstopp eller en antagen kabelkarta för att påstå vad som hade hänt.
        original_max = max(max(row[key] for key in keys) for row in valid)
        replays = []
        for target in range(3):
            hypothetical_peak = 0.0
            reached = 0
            for row in valid:
                currents = [row[key] for key in keys]
                if target != strongest:
                    moved = min(deltas[strongest], max(0, currents[strongest] - baseline[strongest]))
                    currents[strongest] -= moved
                    currents[target] += moved
                peak = max(currents)
                hypothetical_peak = max(hypothetical_peak, peak)
                reached += peak >= goal
            replays.append({"phase": target, "peak": round(hypothetical_peak, 2), "samples_at_goal": reached})
        result["observed_peak"] = round(original_max, 2)
    return result | {
        "quality": "usable", "delta": [round(x, 2) for x in deltas],
        "phase": strongest, "single_phase": single,
        "peak_after": max(0, round(peak_at - start)), "replays": replays,
    }


def _profile(appliance: Appliance, runs: list[dict], amps: list[float | None], goal: int) -> dict:
    usable = [r["analysis"] for r in runs if r["analysis"] and r["analysis"]["quality"] == "usable"][:12]
    # Tydlig övervikt för samma fas. Kvarstående variation överstiger vad
    # vi vill extrapolera från ett enda elvärde vid start.
    groups = [[x for x in usable if x["phase"] == phase] for phase in range(3)]
    similar = max(groups, key=len)
    phase = similar[0]["phase"] if similar else None
    current = {
        "id": appliance.id, "title": appliance.title, "symbol": appliance.symbol, "minutes": appliance.minutes,
        "observations": len(runs), "used": len(similar), "phase": None, "typical": None,
        "peak_after": None, "prediction": None, "allowance": None, "status": "learning", "replay": None,
        "watts": max((r["analysis"].get("watts") or 0 for r in runs if r["analysis"]), default=0) or None,
    }
    active = any(r["active"] for r in runs)
    if active:
        current["status"] = "marked"
    if len(similar) < 3 or len(similar) * 4 < len(usable) * 3:
        return current
    peaks = sorted(x["delta"][phase] for x in similar)
    if peaks[-1] > max(2.0, peaks[0] * 2.2):
        return current if active else current | {"status": "variable"}
    typical = [round(median([x["delta"][p] for x in similar]), 2) for p in range(3)]
    cautious = [max(x["delta"][p] for x in similar) for p in range(3)]
    online = all(value is not None for value in amps)
    prediction = [round(value + cautious[p], 2) for p, value in enumerate(amps)] if online else None
    status = "offline" if not online else "risk" if max(prediction) >= goal else "margin"
    if active:
        status, prediction = "marked", None
    replay = None
    if all(x["single_phase"] and x["replays"] for x in similar):
        options = [max(x["replays"][p]["peak"] for x in similar) for p in range(3)]
        counts = [sum(x["replays"][p]["samples_at_goal"] for x in similar) for p in range(3)]
        target = min(range(3), key=lambda p: (counts[p], options[p]))
        if target != phase and counts[target] <= counts[phase] and options[target] <= options[phase] - 0.5:
            replay = {"phase": target, "before": options[phase], "after": options[target],
                      "runs": len(similar), "before_at_goal": counts[phase], "after_at_goal": counts[target]}
    return current | {
        "phase": phase, "typical": typical, "peak_after": round(median(x["peak_after"] for x in similar)),
        "prediction": prediction, "allowance": cautious, "status": status, "replay": replay,
    }


class MachineLab:
    def __init__(self, cfg: Config, meter: PhaseMeter, store: Store,
                 notify: Callable[[int, float], Awaitable[None]]) -> None:
        self.cfg = cfg
        self.meter = meter
        self.store = store
        self.notify = notify
        self._above = [0, 0, 0]
        self._below = [0, 0, 0]
        self._last_sample = 0.0
        self._dish_high = 0
        self._dish_low = 0
        self._last_maintenance = 0.0

    @property
    def enabled(self) -> bool:
        return self.cfg.machine_lab_enabled and self.cfg.phase_meter_configured

    @property
    def auto_available(self) -> bool:
        return bool(re.fullmatch(r"sensor\.[a-z0-9_]+", self.cfg.dishwasher_power_entity))

    @property
    def auto(self) -> bool:
        return self.auto_available and self.store.setting(_AUTO_KEY) == "1"

    def set_auto(self, enabled: bool, now: float) -> None:
        if enabled == self.auto:
            return
        self.store.set_setting(_AUTO_KEY, "1" if enabled else "0")
        self._dish_high = self._dish_low = 0
        if not enabled and (active := self.store.machine_auto_run()):
            self.store.finish_machine_auto(active["id"], now, complete=False)
            self.store.set_setting("machines_dish_wait_idle", "1")

    def alert_enabled(self, device: str) -> bool:
        return self.store.setting(f"machines_alert:{device}") == "1"

    def set_alert(self, device: str, enabled: bool) -> None:
        self.store.set_setting(f"machines_alert:{device}", "1" if enabled else "")

    def mark(self, identifier: str, appliance: Appliance, start: float, now: float) -> dict:
        if previous := self.store.machine_run(identifier):
            return previous
        # En manuell och en automatisk start av samma diskmaskin blir en
        # körning, även om två telefoner trycker samtidigt.
        if appliance.id == "dishwasher" and self.auto and (running := self.store.machine_auto_run()):
            if not running["hidden"] and running["start"] <= start < running["end"]:
                return running
        return self.store.add_machine_run(identifier, appliance.id, start, start + appliance.minutes * 60, now)

    async def overview(self, device: str, now: float) -> dict:
        meter = await self.meter.live()
        runs = self.store.machine_runs(now - _RETENTION)
        for run in runs:
            run["analysis"] = json.loads(run["analysis"]) if run["analysis"] else None
            run["active"] = run["end"] > now
        appliances = [
            _profile(item, [run for run in runs if run["machine"] == item.id], meter["amps"],
                     self.cfg.phase_goal_amps)
            for item in APPLIANCES.values()
        ]
        return {"enabled": True, "auto_available": self.auto_available, "auto": self.auto,
                "alert": self.alert_enabled(device), "appliances": appliances, "runs": runs}

    async def run(self) -> None:
        while True:
            loop = asyncio.get_running_loop()
            next_sample = loop.time() + _SAMPLE
            try:
                watching_auto = self.auto
                watts = None
                if watching_auto:
                    live, watts = await asyncio.gather(
                        self.meter.live(), self.meter.read_sensor(self.cfg.dishwasher_power_entity, "W"),
                    )
                else:
                    live = await self.meter.live()
                now = time.time()
                if not self.auto:
                    watts = None
                self.store.add_machine_sample(now, live["amps"], watts)
                if self.auto and watching_auto:
                    self._observe_dishwasher(now, watts)
                if now - self._last_maintenance >= 60:
                    self._last_maintenance = now
                    self._maintain(now)
                await self._phase_alert(now, live["amps"])
            except Exception:
                _LOGGER.exception("Maskinloggens mätning misslyckades")
            await asyncio.sleep(max(0, next_sample - loop.time()))

    def _observe_dishwasher(self, now: float, watts: float | None) -> None:
        active = self.store.machine_auto_run()
        if active and now >= active["end"]:
            self.store.finish_machine_auto(active["id"], active["end"], complete=False)
            self.store.set_setting("machines_dish_wait_idle", "1")
            self._dish_low = self._dish_high = 0
            return
        self._dish_high = self._dish_high + 1 if watts is not None and watts >= 35 else 0
        self._dish_low = self._dish_low + 1 if watts is not None and watts <= 8 else 0
        if self.store.setting("machines_dish_wait_idle") == "1":
            if self._dish_low >= 240:
                self.store.set_setting("machines_dish_wait_idle", "0")
            return
        if not active and self._dish_high == 6:
            start = now - 5 * _SAMPLE
            self.store.start_machine_auto(uuid.uuid4().hex, start, start + _AUTO_MAX)
        elif active and self._dish_low >= 240:
            end = max(active["start"] + 30, now - 239 * _SAMPLE)
            self.store.finish_machine_auto(active["id"], end, complete=True)

    def _maintain(self, now: float) -> None:
        self.store.prune_machines(now - _RETENTION, now - 7 * _DAY)
        for run in self.store.machines_to_analyse(now - 30):
            start, end = run["start"], run["end"]
            samples = self.store.machine_samples(start - _BASELINE, end)
            analysis = _analyse(samples, start, end, self.cfg.phase_goal_amps, measured=run["source"] == "auto")
            if self.store.machine_overlap(run["id"], start - _BASELINE, end):
                analysis["quality"] = "overlap"
            if run["source"] == "auto" and run["ended"] != 1:
                analysis["quality"] = "incomplete"
            self.store.set_machine_analysis(run["id"], analysis)

    async def _phase_alert(self, now: float, amps: list[float | None]) -> None:
        if now - self._last_sample > 12:
            self._above = [0, 0, 0]
            self._below = [0, 0, 0]
        self._last_sample = now
        for phase, value in enumerate(amps):
            self._above[phase] = self._above[phase] + 1 if value is not None and value > self.cfg.phase_goal_amps else 0
            self._below[phase] = self._below[phase] + 1 if value is not None and value <= self.cfg.phase_goal_amps - 1 else 0
            key = f"machines_phase_warning:{phase}"
            last = float(self.store.setting(key) or 0)
            if self._below[phase] == 12 and last > 0:
                self.store.set_setting(key, str(-last))
            if self._above[phase] >= 13 and last <= 0 and now - abs(last) >= 1800:
                self.store.set_setting(key, str(now))
                try:
                    await self.notify(phase, value)
                except Exception:
                    _LOGGER.exception("Fasaviseringen för L%s kunde inte skickas", phase + 1)
