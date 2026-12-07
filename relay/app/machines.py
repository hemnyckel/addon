"""Frivilliga maskinstarter och uppskattade lastprofiler, lokalt i reläet."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from statistics import median
from typing import Any

from .config import Config
from .phases import PhaseMeter
from .store import Store
from .wall_connector import WallConnector

_LOGGER = logging.getLogger(__name__)
_DAY = 86400
_RETENTION = 30 * _DAY
_SAMPLE = 5
_BASELINE = 120
_AUTO_MAX = 6 * 3600
_AUTO_KEY = "machines_auto_dishwasher"
_EV_AUTO_KEY = "machines_auto_ev"
MAX_WINDOW_MINUTES = 12 * 60
MAX_MACHINES = 60


@dataclass(frozen=True)
class Appliance:
    id: str
    title: str
    symbol: str
    minutes: int
    phase_count: int | None = None
    portable: bool = False
    archived: bool = False
    connected_phases: tuple[int, ...] | None = None
    phase_changed_at: float | None = None


APPLIANCES = {
    item.id: item for item in (
        Appliance("washer", "Tvättmaskin", "washer", 180),
        Appliance("dryer", "Torktumlare", "dryer", 150),
        Appliance("dishwasher", "Diskmaskin", "dishwasher", 240),
        Appliance("oven", "Ugn", "oven", 90),
        Appliance("hob", "Spishäll", "cooktop", 60, phase_count=2),
        Appliance("microwave", "Mikro", "microwave", 5),
        Appliance("vacuum", "Dammsugare", "vacuum", 30, phase_count=1, portable=True),
        Appliance("drying_cabinet", "Torkskåp", "cabinet", 180),
        Appliance("ev", "Tesla Wall Connector", "ev.charger", 360, phase_count=3),
    )
}


def _analyse(samples: list[dict], start: float, end: float, goal: int, *, meter_key: str | None = None) -> dict:
    """Jämför stabil baslinje med uthålliga ökningar; bevara även absoluta toppar."""
    before = [s for s in samples if s["at"] < start and all(s[key] is not None for key in ("l1", "l2", "l3"))]
    during = [s for s in samples if start <= s["at"] < end]
    valid = [s for s in during if all(s[key] is not None for key in ("l1", "l2", "l3"))]
    watts = [r[meter_key] for r in during if meter_key and r[meter_key] is not None]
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
        and (not meter_key or all(s[meter_key] is not None and s[meter_key] >= 300 for s in chunk))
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


def _phase_signature(deltas: list[float]) -> tuple[int, ...]:
    evidence_floor = max(0.8, max(deltas) * 0.18)
    return tuple(index for index, value in enumerate(deltas) if value >= evidence_floor)


def _profile(appliance: Appliance, runs: list[dict], amps: list[float | None], goal: int) -> dict:
    changed_at = appliance.phase_changed_at
    usable = [
        r["analysis"] for r in runs
        if (changed_at is None or r["start"] >= changed_at)
        and r["analysis"] and r["analysis"]["quality"] == "usable"
    ][:12]
    groups: dict[tuple[int, ...], list[dict]] = {}
    seen = set()
    for measurement in usable:
        signature = _phase_signature(measurement["delta"])
        seen.update(signature)
        if appliance.phase_count is None or len(signature) == appliance.phase_count:
            groups.setdefault(signature, []).append(measurement)
    phases, similar = max(groups.items(), key=lambda entry: len(entry[1]), default=((), []))
    comparable = sum(map(len, groups.values()))
    current = {
        **asdict(appliance),
        "observations": len(runs), "used": len(similar), "phase": None, "typical": None,
        "observed_phases": [],
        "peak_after": None, "prediction": None, "allowance": None, "status": "learning", "replay": None,
        "watts": max((r["analysis"].get("watts") or 0 for r in runs if r["analysis"]), default=0) or None,
    }
    current.pop("phase_changed_at")
    active = any(r["active"] for r in runs)
    if active:
        current["status"] = "marked"
    if len(similar) < 3 or len(similar) * 4 < comparable * 3:
        if not active and appliance.phase_count and seen:
            current["status"] = "partial" if len(seen) < appliance.phase_count else "learning"
        return current
    typical = [round(median([x["delta"][p] for x in similar]), 2) for p in range(3)]
    phase = max(phases, key=typical.__getitem__)
    if appliance.connected_phases is not None and appliance.connected_phases != phases:
        return current | {"status": "phase_mismatch", "observed_phases": phases}
    for p in phases:
        peaks = [x["delta"][p] for x in similar]
        if max(peaks) > max(2.0, min(peaks) * 2.2):
            return current if active else current | {"status": "variable"}
    cautious = [max(x["delta"][p] for x in similar) for p in range(3)]
    online = all(value is not None for value in amps)
    prediction = [round(value + cautious[p], 2) for p, value in enumerate(amps)] if online else None
    status = "offline" if not online else "risk" if max(prediction) >= goal else "margin"
    if appliance.portable:
        status, prediction = "portable", None
    if active:
        status, prediction = "marked", None
    replay = None
    if (appliance.id != "ev" and not appliance.portable and len(phases) == 1
            and all(x["single_phase"] and x["replays"] for x in similar)):
        options = [max(x["replays"][p]["peak"] for x in similar) for p in range(3)]
        counts = [sum(x["replays"][p]["samples_at_goal"] for x in similar) for p in range(3)]
        candidates = [
            p for p in range(3)
            if counts[p] <= counts[phase] and options[p] <= options[phase] - 0.5
        ]
        if candidates:
            target = min(candidates, key=lambda p: (counts[p], options[p]))
            replay = {"phase": target, "before": options[phase], "after": options[target],
                      "runs": len(similar), "before_at_goal": counts[phase], "after_at_goal": counts[target]}
    return current | {
        "phase": phase, "typical": typical, "peak_after": round(median(x["peak_after"] for x in similar)),
        "prediction": prediction, "allowance": cautious, "status": status, "replay": replay,
        "observed_phases": phases,
    }


class MachineLab:
    def __init__(self, cfg: Config, meter: PhaseMeter, store: Store,
                 notify: Callable[[int, float], Awaitable[None]]) -> None:
        self.cfg = cfg
        self.meter = meter
        self.store = store
        self.notify = notify
        self.wall_connector = WallConnector(meter, cfg.wall_connector_entity_prefix)
        self._above = [0, 0, 0]
        self._below = [0, 0, 0]
        self._last_sample = 0.0
        self._dish_high = 0
        self._dish_low = 0
        self._ev_high = 0
        self._ev_low = 0
        self._last_maintenance = 0.0
        self._last_meter_sample = 0.0
        self._catalog = APPLIANCES.copy()
        for row in self.store.machine_catalog():
            row["portable"] = bool(row["portable"])
            row["archived"] = bool(row["archived"])
            self._catalog[row["id"]] = Appliance(**row)

    @property
    def enabled(self) -> bool:
        return self.cfg.machine_lab_enabled and self.cfg.phase_meter_configured

    @property
    def auto_available(self) -> bool:
        return (bool(re.fullmatch(r"sensor\.[a-z0-9_]+", self.cfg.dishwasher_power_entity))
                and not self._catalog["dishwasher"].archived)

    @property
    def auto(self) -> bool:
        return self.auto_available and self.store.setting(_AUTO_KEY) == "1"

    def set_auto(self, enabled: bool, now: float) -> None:
        if enabled == (self.store.setting(_AUTO_KEY) == "1"):
            return
        self.store.set_setting(_AUTO_KEY, "1" if enabled else "0")
        self._dish_high = self._dish_low = 0
        if not enabled and (active := self.store.machine_auto_run()):
            self.store.finish_machine_auto(active["id"], now, complete=False)
            self.store.set_setting("machines_dish_wait_idle", "1")

    @property
    def ev_auto_available(self) -> bool:
        return self.wall_connector.configured and not self._catalog["ev"].archived

    @property
    def ev_auto(self) -> bool:
        return self.ev_auto_available and self.store.setting(_EV_AUTO_KEY) == "1"

    def set_ev_auto(self, enabled: bool, now: float) -> None:
        if enabled == (self.store.setting(_EV_AUTO_KEY) == "1"):
            return
        self.store.set_setting(_EV_AUTO_KEY, "1" if enabled else "0")
        self._ev_high = self._ev_low = 0
        if not enabled and (active := self.store.machine_auto_run("ev")):
            self.store.finish_machine_auto(active["id"], now, complete=False)
            self.store.set_setting("machines_ev_wait_idle", "1")

    def alert_enabled(self, device: str) -> bool:
        return self.store.setting(f"machines_alert:{device}") == "1"

    def set_alert(self, device: str, enabled: bool) -> None:
        self.store.set_setting(f"machines_alert:{device}", "1" if enabled else "")

    def catalog(self) -> dict[str, Appliance]:
        return self._catalog

    def save_appliance(self, appliance: Appliance, now: float) -> None:
        if previous := self._catalog.get(appliance.id):
            changed_at = previous.phase_changed_at
            if previous.connected_phases and appliance.connected_phases != previous.connected_phases:
                # Behåll historiken, men bygg nästa profil från den nya anslutningen.
                changed_at = now
            appliance = replace(appliance, phase_changed_at=changed_at)
        self.store.save_machine(asdict(appliance))
        self._catalog[appliance.id] = appliance
        if appliance.id == "dishwasher" and appliance.archived:
            self.set_auto(False, now)
        if appliance.id == "ev" and appliance.archived:
            self.set_ev_auto(False, now)

    def mark(self, identifier: str, appliance: Appliance, start: float, now: float) -> dict:
        if previous := self.store.machine_run(identifier):
            return previous
        # En manuell och en automatisk start av samma maskin blir en
        # körning, även om två telefoner trycker samtidigt.
        if (appliance.id == "dishwasher" and self.auto or appliance.id == "ev" and self.ev_auto
                ) and (running := self.store.machine_auto_run(appliance.id)):
            if not running["hidden"] and running["start"] <= start < running["end"]:
                return running
        return self.store.add_machine_run(identifier, appliance.id, start, start + appliance.minutes * 60, now)

    async def overview(self, device: str, now: float) -> dict:
        meter, charger = await asyncio.gather(self.meter.live(), self.wall_connector.read())
        runs = self.store.machine_runs(now - _RETENTION)
        for run in runs:
            run["analysis"] = json.loads(run["analysis"]) if run["analysis"] else None
            run["active"] = run["end"] > now
        appliances = [
            _profile(item, [run for run in runs if run["machine"] == item.id], meter["amps"],
                     self.cfg.phase_goal_amps)
            for item in self.catalog().values()
        ]
        return {
            "enabled": True, "auto_available": self.auto_available, "auto": self.auto,
            "catalog_editable": True, "phase_assignment_editable": True,
            "alert": self.alert_enabled(device), "appliances": appliances, "runs": runs,
            "wall_connector": charger, "ev_auto_available": self.ev_auto_available, "ev_auto": self.ev_auto,
        }

    async def _dishwasher_watts(self, enabled: bool) -> float | None:
        if enabled:
            return await self.meter.read_sensor(self.cfg.dishwasher_power_entity, "W")
        return None

    async def _recording_charger(self, enabled: bool) -> dict | None:
        if enabled:
            return await self.wall_connector.read()
        return None

    async def run(self) -> None:
        while True:
            loop = asyncio.get_running_loop()
            next_sample = loop.time() + _SAMPLE
            try:
                watching_auto = self.auto
                watching_ev = self.ev_auto
                live, watts, charger = await asyncio.gather(
                    self.meter.live(), self._dishwasher_watts(watching_auto), self._recording_charger(watching_ev),
                )
                now = time.time()
                if now - self._last_meter_sample > 12:
                    self._dish_high = self._dish_low = self._ev_high = self._ev_low = 0
                self._last_meter_sample = now
                if not self.auto:
                    watts = None
                if not self.ev_auto:
                    charger = None
                self.store.add_machine_sample(now, live["amps"], watts, charger["watts"] if charger else None)
                if self.auto and watching_auto:
                    self._observe_dishwasher(now, watts)
                if self.ev_auto and watching_ev and charger:
                    self._observe_ev(now, charger["status"])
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

    def _observe_ev(self, now: float, status: str) -> None:
        active = self.store.machine_auto_run("ev")
        if active and now >= active["end"]:
            self.store.finish_machine_auto(active["id"], active["end"], complete=False)
            self.store.set_setting("machines_ev_wait_idle", "1")
            self._ev_high = self._ev_low = 0
            return
        self._ev_high = self._ev_high + 1 if status == "charging" else 0
        self._ev_low = self._ev_low + 1 if status in ("plugged", "disconnected") else 0
        if self.store.setting("machines_ev_wait_idle") == "1":
            if self._ev_low >= 12:
                self.store.set_setting("machines_ev_wait_idle", "0")
            return
        if not active and self._ev_high == 3:
            start = now - 2 * _SAMPLE
            self.store.start_machine_auto(uuid.uuid4().hex, start, start + MAX_WINDOW_MINUTES * 60, "ev")
        elif active and self._ev_low >= 12:
            end = max(active["start"] + 15, now - 11 * _SAMPLE)
            self.store.finish_machine_auto(active["id"], end, complete=True)

    def _maintain(self, now: float) -> None:
        self.store.prune_machines(now - _RETENTION, now - 7 * _DAY)
        for run in self.store.machines_to_analyse(now - 30):
            start, end = run["start"], run["end"]
            samples = self.store.machine_samples(start - _BASELINE, end)
            key = None
            if run["source"] == "auto":
                key = "ev_watts" if run["machine"] == "ev" else "watts"
            analysis = _analyse(samples, start, end, self.cfg.phase_goal_amps, meter_key=key)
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
