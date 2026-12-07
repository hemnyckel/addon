"""Hemnyckel relay: a small HTTPS service that turns local lock events into
Apple push notifications, and forwards app actions back to Home Assistant.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from sqlite3 import Row
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from httpx import HTTPError
from pydantic import BaseModel, Field, FiniteFloat, StrictBool, StrictInt

from . import __version__, avatar, energy, live, proximity, waste
from .apns import ApnsClient
from .config import Config, Door, load_config, normalize_env
from .events import _to_epoch, from_ha, garage_arrival, garage_departure
from .ha import HaClient
from .machines import MAX_MACHINES, MAX_WINDOW_MINUTES, Appliance, MachineLab
from .mqtt import MqttBridge
from .phases import PhaseMeter, PhaseWindow
from .store import EVENTS_MAX, Store
from .warm import StreamWarmer
from .wifi import HomeWifi

_LOGGER = logging.getLogger("hemnyckel")


class MachineMark(BaseModel):
    id: uuid.UUID
    machine: str
    start: FiniteFloat


class MachineRevision(BaseModel):
    machine: str
    start: FiniteFloat
    end: FiniteFloat


class MachineToggle(BaseModel):
    enabled: StrictBool


class MachineEntry(BaseModel):
    title: str = Field(max_length=48)
    minutes: int = Field(ge=1, le=MAX_WINDOW_MINUTES)
    phase_count: int | None = Field(default=None, ge=1, le=3)
    connected_phases: list[StrictInt] | None = Field(default=None, min_length=1, max_length=3)
    portable: StrictBool = False
    archived: StrictBool = False


# How long APNs should keep trying to deliver an alert (seconds).
_ALERT_TTL = 3600
# Live Activity pushes: how long they stay deliverable, and how long a
# push-to-start is considered "in flight" before we try again.
_LIVE_TTL = 3600
_LIVE_END_TTL = 300
_LIVE_START_GRACE = 300
# How often the person -> Wi-Fi entity map may be rebuilt. Home Assistant sends
# a state change for the whole house, so the household is re-read at most this
# often; a phone paired a minute ago is mapped within the minute.
_WIFI_REMAP = 60.0
# After a door locks, keep the (now "Låst") Live Activity around for a short
# while so its button can flip to "Lås upp" — an undo window — then end it.
_LIVE_LINGER = 60
# How long an app-initiated action stays eligible for attribution.
_ATTRIBUTION_TTL = 20
_GARAGE_ATTRIBUTION_TTL = 40
_GARAGE_DEPARTURE_ATTRIBUTION_TTL = 8
# Method text shown for an action the app caused.
_APP_METHOD = "App"
# A garage door is driven by impulses: the ESPHome device owns the interlock
# (it refuses to pulse in the wrong state), and the relay presses its buttons.
# app action -> (field on Door, the event action to credit afterwards)
_GARAGE_ACTIONS = {
    "open": ("open_button", "unlock"),
    "close": ("close_button", "lock"),
    "stop": ("stop_button", None),
    # Porten står still mellan givarna: en impuls får den att gå vidare.
    "pulse": ("pulse_button", None),
}
# How long we wait before reading the sensors again to confirm a garage action:
# long enough for the motor to leave the end position, short enough to be snappy.
_GARAGE_CONFIRM_DELAY = 1.6
# En magnet kan passera givaren precis innan porten stannar.
_GARAGE_END_SETTLE = 1.5
# Hur ofta påminnelsen tittar på portarna (sekunder).
_OPEN_ALERT_INTERVAL = 15
_GARAGE_FAULT_DELAY = 120
_GARAGE_CONFLICT_DELAY = 30
_GARAGE_TRAVEL_LIMIT = 45
_GARAGE_RECOVERY_DELAY = 30
_GARAGE_FAULT_TEXT = {
    "closed_contact": ("Stängdgivaren svarar inte", "Kontrollera batteriet och anslutningen."),
    "open_contact": ("Öppengivaren svarar inte", "Kontrollera batteriet och anslutningen."),
    "both_contacts": ("Ingen ändlägesgivare svarar", "Kontrollera givarnas anslutning och batterier."),
    "conflict": ("Givarna motsäger varandra", "Båda känner av sin magnet. Kontrollera givarna vid porten."),
    "travel": ("Porten nådde inget bekräftat ändläge",
               "Titta på porten i appen. Den kan ha stannat mellan lägena."),
    "restored": ("Portläget kan läsas igen", "Givarna ger åter ett tillförlitligt läge."),
}
_GUEST_REVOKE_INTERVAL = 60
# A lock with no attribution that follows an unlock within this window is the
# lock's own auto-relock (the lock reports it as "unattributed", like any other).
_AUTO_RELOCK_WINDOW = 30
_AUTO_METHOD = "Automatiskt"
# Pairing is the only unauthenticated endpoint, and the relay may be reachable
# from the internet through a reverse proxy: bound the attempts per client.
_PAIR_MAX_ATTEMPTS = 10

# How far ahead a guest's access may end. A year was too short for a cleaner's
# contract; five years still catches a typo (a date in 2127).
_MAX_ACCESS_SECONDS = 5 * 366 * 86400
_PAIR_WINDOW = 60
# How long a pairing code stays valid.
_PAIR_TTL = 600
# Roles a device can hold. Guests (a time window and chosen doors) come later.
_ROLES = {"owner", "user"}
# The integration's schedule names its weekdays with lowercase three-letter
# codes, Monday first; the invite stores ISO weekday numbers (Monday = 1).
_DAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Upper bound on concurrent pushes, so a busy household can't open thousands
# of connections at once.
_MAX_CONCURRENT_PUSHES = 16
# One clean, human answer when Home Assistant or the lock will not take a call;
# the raw upstream error never reaches the app.
_UPSTREAM_ERROR = "the lock is not reachable right now; try again"
# Credential-kind labels used to derive marks from the individual booleans.
_CREDENTIAL_KINDS = (("pin", "has_pin"), ("fingerprint", "has_fingerprint"), ("rfid", "has_rfid"))
# The read-side pulse compares two reads of the same journal, so an event that
# lands between them may make them differ by a fraction of a second. That is not
# a divergence: the bug this watches for hid whole windows, never a second.
_JOURNAL_READ_EPSILON = 1.0
# The energy pulse: how often the price plan is recomputed (and a window
# started or ended), and the settings that must survive an add-on restart.
_ENERGY_INTERVAL = 60
_ENERGY_ACTIVE_KEY = "energy_activity"
_ENERGY_BRIEFED_KEY = "energy_briefed"
_ENERGY_WINDOW_KEY = "energy_window_minutes"
# The household's chosen window length is clamped to something a machine can
# actually run in: a quarter-hour at the shortest, eight hours at the longest.
_ENERGY_WINDOW_MIN = 15
_ENERGY_WINDOW_MAX = 480
# The household's collection days: a list of {name, weekday, weeks}, and the
# morning the bins must be out by. House facts, not per-phone ones, because the
# reminders and the Live Activity have to fire while every phone is asleep.
_WASTE_SCHEDULES_KEY = "waste_schedules"
_WASTE_DEADLINE_KEY = "waste_deadline"
# The bins pulse: how often the day is looked at, the hour the evening reminder
# goes out, and the records that keep it to one a day. They live in the store, so
# a restart at 19:00 never sends a second reminder.
_WASTE_INTERVAL = 300
_WASTE_EVENING_SENT_KEY = "waste_evening_sent"
_WASTE_MORNING_SENT_KEY = "waste_morning_sent"
_WASTE_ACTIVE_KEY = "waste_activity"
# The household's own knobs, set from the app: the hour the evening reminder goes
# out, and how long before the deadline the countdown may appear.
_WASTE_EVENING_KEY = "waste_evening"
_WASTE_LEAD_KEY = "waste_lead_minutes"
# The morning reminder goes out three quarters of an hour before the deadline -
# anchored to it, so changing the deadline moves it along.
_WASTE_REMINDER_LEAD = 45 * 60
# The activity type the app renders; the schedule is a household fact rather
# than a configurable module, so the name is a constant and not an option.
_WASTE_ATTRIBUTES_TYPE = "HemnyckelWasteAttributes"


def _prefs(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _device_doors(device: dict[str, Any]) -> list[str] | None:
    """The doors a guest may use, or None meaning "all"."""
    raw = device.get("doors")
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return [str(v) for v in value] if isinstance(value, list) else None


def _guest_expired(device: dict[str, Any]) -> bool:
    expires = device.get("expires")
    return bool(device.get("role") == "guest" and expires is not None
                and time.time() > float(expires))


def _json_list(raw: Any) -> list:
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _json_map(raw: Any) -> dict[str, int]:
    """A JSON object of door -> slot, or an empty map when malformed."""
    if not raw:
        return {}
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    result: dict[str, int] = {}
    for key, slot in value.items():
        try:
            result[str(key)] = int(slot)
        except (TypeError, ValueError):
            continue
    return result


def _schedule_window(days: list[int], from_time: str | None,
                     to_time: str | None) -> dict[str, Any]:
    """Map an invite's window to the integration's schedule shape.

    The invite stores ISO weekday numbers (Monday = 1) and "HH:MM"; the
    integration wants lowercase three-letter day codes and ``start``/``end``.
    An absent or unusable time becomes the integration's full-day window
    ("00:00"-"00:00", an end at the start crossing midnight).
    """
    start = from_time if _parse_hhmm(from_time or "") is not None else "00:00"
    end = to_time if _parse_hhmm(to_time or "") is not None else "00:00"
    return {
        "days": [_DAY_CODES[d - 1] for d in days if 1 <= d <= 7],
        "start": start,
        "end": end,
    }


def _iso_until(expires: float) -> str:
    """An invite's expiry (epoch seconds) as the ISO timestamp the lock wants."""
    return datetime.fromtimestamp(expires, tz=UTC).isoformat()


def _guest_code() -> str:
    """One six-digit code, generated once per guest - never once per door.

    The same digits are written to every door the guest may use, so a cleaner
    never has to remember which code belongs to which door. The value is never
    logged or stored here; the integration keeps it only for a recurring
    guest's window, and the app shows it exactly once.
    """
    return f"{secrets.randbelow(1_000_000):06d}"


def _schedule_ok(device: dict[str, Any], when: float) -> bool:
    """A guest's access window: chosen weekdays and times (empty means any)."""
    if device.get("role") != "guest":
        return True
    local = time.localtime(when)
    days = [int(d) for d in _json_list(device.get("days")) if str(d).isdigit()]
    if days and (local.tm_wday + 1) not in days:  # ISO weekday, Monday = 1
        return False
    start = _parse_hhmm(str(device.get("from_time") or ""))
    end = _parse_hhmm(str(device.get("to_time") or ""))
    if start is None or end is None or start == end:
        return True
    now = local.tm_hour * 60 + local.tm_min
    return start <= now < end if start < end else (now >= start or now < end)


def _parse_hhmm(value: str) -> int | None:
    try:
        hour, minute = value.split(":")
        hours, minutes = int(hour), int(minute)
    except (ValueError, AttributeError):
        return None
    if 0 <= hours < 24 and 0 <= minutes < 60:
        return hours * 60 + minutes
    return None


def _in_quiet(prefs: dict[str, Any], when: float) -> bool:
    """Is this moment inside the device's quiet hours?"""
    quiet = prefs.get("quiet") or {}
    start = _parse_hhmm(str(quiet.get("from") or ""))
    end = _parse_hhmm(str(quiet.get("to") or ""))
    if start is None or end is None or start == end:
        return False
    local = time.localtime(when)
    now = local.tm_hour * 60 + local.tm_min
    if start < end:
        return start <= now < end
    return now >= start or now < end  # wraps midnight


def _wants(prefs: dict[str, Any], ev: dict[str, Any]) -> bool:
    """The device's notification preferences for this event.

    Order matters: a switch first, then who it cares about, then quiet hours —
    except for the people it always wants to hear about (the kids).
    """
    if prefs.get("enabled") is False:
        return False
    person = ev.get("person")
    people = prefs.get("people") or []
    if people and (not person or person not in people):
        return False
    if person and person in (prefs.get("watch") or []):
        return True  # always, even in quiet hours
    return not _in_quiet(prefs, ev["ts"])


def _minutes_now(when: float) -> int:
    local = time.localtime(when)
    return local.tm_hour * 60 + local.tm_min


def _json_obj(raw: Any) -> dict[str, Any] | None:
    """A JSON object, or None when the value is absent or malformed."""
    if not raw:
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _price_attributes(states: list[dict[str, Any]], entity: str) -> dict[str, Any] | None:
    """One entity's attributes, or None when Home Assistant does not carry it."""
    for state in states:
        if state.get("entity_id") == entity:
            attributes = state.get("attributes")
            return attributes if isinstance(attributes, dict) else {}
    return None


def _energy_brief_wants(device: dict[str, Any], when: float) -> bool:
    """May this device get the daily price briefing right now?"""
    if device["role"] == "guest":
        return False
    if not device["apns_token"]:
        return False
    prefs = _prefs(device["prefs"])
    if prefs.get("enabled") is False:
        return False
    energy_prefs = prefs.get("energy") or {}
    if energy_prefs.get("morning", True) is False:
        return False
    return not _in_quiet(prefs, when)


def _waste_wants(device: dict[str, Any], when: float) -> bool:
    """May this phone be reminded about the bins right now?

    The schedule is the household's; whether to be told is each phone's own
    choice, and its own quiet hours still hold.
    """
    if device["role"] == "guest":
        return False
    if not device["apns_token"]:
        return False
    prefs = _prefs(device["prefs"])
    if prefs.get("enabled") is False:
        return False
    if (prefs.get("waste") or {}).get("reminders", True) is False:
        return False
    return not _in_quiet(prefs, when)


def _waste_live_wants(device: dict[str, Any]) -> bool:
    """May this phone get the bins Live Activity (always silent)?"""
    if device["role"] == "guest":
        return False
    prefs = _prefs(device["prefs"])
    if prefs.get("enabled") is False:
        return False
    return (prefs.get("waste") or {}).get("live", True) is not False


def _energy_live_wants(device: dict[str, Any]) -> bool:
    """May this device get the cheap-window Live Activity (always silent)?"""
    if device["role"] == "guest":
        return False
    prefs = _prefs(device["prefs"])
    if prefs.get("enabled") is False:
        return False
    energy_prefs = prefs.get("energy") or {}
    return energy_prefs.get("live", True) is not False


# -- slots: the lock's code table, resolved from Home Assistant --------------

def _attributes(state: dict[str, Any]) -> dict[str, Any]:
    attrs = state.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


# The integration labels its slot and lock-facts sensors. It began in English and
# now names them in Swedish; an entity id is minted once and never changes, so a
# lock added after the rename carries the Swedish ones while an older lock still
# carries the English. They are the same two sensors either way - and the English
# ones will never appear again, so both have to be understood.
_SENSOR_SUFFIXES = {
    "_slots": ("_slots", "_nycklar"),
    "_lock_facts": ("_lock_facts", "_lasdata"),
}

# The entity name each slot sensor carries, for the fallback below: the lock's
# own name and the label ("Ytterdörren Slots"). Paired with the suffixes above,
# in the same order.
_SENSOR_LABEL = {
    "_slots": ("Slots", "Nycklar"),
    "_lock_facts": ("Lock facts", "Låsdata"),
}


def _door_slug(door: Door) -> str:
    """The slug a door's sensors are named after: its lock entity, minus domain.

    "lock.kallardorren" -> "kallardorren". An entity id is minted once and never
    changes, so this is the one part of a door's naming that survives a
    relabelling - which is exactly what matching on a *name* does not. The
    integration shortened "Källardörren" to "Källardörr" on its sensors, and a
    door named the longer way round stopped finding its own keys.
    """
    _, _, slug = str(door.lock_entity or "").partition(".")
    return slug


def _slot_sensor(states: list[dict[str, Any]], door: Door,
                 suffix: str) -> dict[str, Any] | None:
    """Find a door's sensor: by its own lock entity, then by the name the lock
    carries, then by the label, and last by the entry id.

    The lock entity comes first because it is the only one of the four that cannot
    drift: a relabelled lock, or a door renamed in the app, still leaves the
    sensors where they were. The live entry id - not the one in the relay's
    config, which is a stale hint - is what a service call needs, so it is read
    from the sensor itself.
    """
    matches = [
        state for state in states
        if str(state.get("entity_id") or "").startswith("sensor.")
        and str(state.get("entity_id") or "").endswith(_SENSOR_SUFFIXES[suffix])
    ]
    # The door's own lock entity, by slug: the one identifier that cannot drift
    # when the integration relabels a lock or the household renames a door.
    slug = _door_slug(door)
    if slug:
        wanted = f"sensor.{slug}_"
        for state in matches:
            if str(state.get("entity_id") or "").startswith(wanted):
                return state
    for state in matches:
        if _attributes(state).get("lock") == door.name:
            return state
    # The integration names the entity after the lock ("Ytterdörren Slots"), so
    # the friendly name identifies it even without an explicit lock attribute.
    for label in _SENSOR_LABEL.get(suffix, ()):
        wanted = f"{door.name} {label}"
        for state in matches:
            if _attributes(state).get("friendly_name") == wanted:
                return state
    if door.entry_id:
        for state in matches:
            if _attributes(state).get("entry_id") == door.entry_id:
                return state
    return None


def _lock_facts(states: list[dict[str, Any]], door: Door,
                slots_state: dict[str, Any], entry_id: str) -> dict[str, Any] | None:
    """The matching lock-facts attributes, if the lock has reported them."""
    entity_id = str(slots_state.get("entity_id") or "")
    # The suffix pairs, in step: "_slots" sits beside "_lock_facts", and the
    # Swedish "_nycklar" beside "_lasdata".
    for slots_suffix, facts_suffix in zip(_SENSOR_SUFFIXES["_slots"],
                                          _SENSOR_SUFFIXES["_lock_facts"],
                                          strict=True):
        if entity_id.endswith(slots_suffix):
            sibling = entity_id[: -len(slots_suffix)] + facts_suffix
            for state in states:
                if state.get("entity_id") == sibling:
                    return _attributes(state)
    facts_state = _slot_sensor(states, door, "_lock_facts")
    if facts_state is None:
        # On an older sensor that carries no name: match by the entry id.
        facts_state = next(
            (state for state in states
             if str(state.get("entity_id") or "").startswith("sensor.")
             and str(state.get("entity_id") or "").endswith(_SENSOR_SUFFIXES["_lock_facts"])
             and entry_id
             and _attributes(state).get("entry_id") == entry_id),
            None,
        )
    return _attributes(facts_state) if facts_state is not None else None


def _capacity(facts: dict[str, Any] | None) -> dict[str, Any] | None:
    if not facts:
        return None
    return {
        "pin": facts.get("pin_users"),
        "rfid": facts.get("rfid_users"),
        "total": facts.get("total_users"),
    }


def _slot_rows(attrs: dict[str, Any], door_id: str) -> list[dict[str, Any]]:
    """The lock's slot table, sorted by number, with names and credential marks."""
    rows: list[dict[str, Any]] = []
    for raw in attrs.get("slots") or []:
        if not isinstance(raw, dict):
            continue
        try:
            number = int(raw["slot"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(raw.get("name") or "")
        marks = {
            "has_pin": bool(raw.get("has_pin")),
            "has_fingerprint": bool(raw.get("has_fingerprint")),
            "has_rfid": bool(raw.get("has_rfid")),
        }
        credentials = raw.get("credentials")
        if not isinstance(credentials, list):
            credentials = [kind for kind, key in _CREDENTIAL_KINDS if marks[key]]
        fingers = raw.get("fingers")
        rows.append({
            "slot": number,
            "door": door_id,
            "name": name,
            "occupied": bool(name) or bool(credentials),
            **marks,
            "finger_used": bool(raw.get("finger_used")),
            # The finger labels travel through unchanged: the integration owns
            # them, and the relay only carries them to the app. ``finger_state``
            # is the integration's own display state (none/claimed/confirmed).
            "finger_state": str(raw.get("finger_state") or ""),
            "fingers": [
                dict(item) for item in (fingers if isinstance(fingers, list) else [])
                if isinstance(item, dict)
            ],
            "credentials": [str(kind) for kind in credentials],
        })
    rows.sort(key=lambda row: row["slot"])
    return rows


def _service_row(response: Any, entry_id: str) -> dict[str, Any] | None:
    """Pick one entry's record out of a Home Assistant service response."""
    if not isinstance(response, dict):
        return None
    row = response.get(entry_id)
    if isinstance(row, dict):
        return row
    return next((value for value in response.values() if isinstance(value, dict)), None)


def _guest_rows(response: Any, entry_id: str) -> list[dict[str, Any]]:
    """One entry's guest rows out of a ``list_guests`` service response."""
    if not isinstance(response, dict):
        return []
    rows = response.get(entry_id)
    if not isinstance(rows, list):
        rows = next((value for value in response.values() if isinstance(value, list)), None)
    return [row for row in (rows or []) if isinstance(row, dict)]


def _refusal_reason(response: Any) -> str:
    """Home Assistant's own words for a refusal, when it gave any.

    The integration raises a validation error for a request it will not take,
    and Home Assistant answers 400 with the message; that reason is the honest
    thing to hand the app. Anything without one falls back to a plain phrase.
    """
    if isinstance(response, dict):
        for key in ("message", "error"):
            value = response.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


class State:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.store = Store(cfg.data_dir, share_dir=avatar.SHARE_AVATAR_DIR,
                           wifi_window=cfg.wifi_window)
        self.store.ensure_owner()
        self.apns = ApnsClient(cfg)
        # The MQTT bridge is a projection of what this store holds, published to
        # Home Assistant; it stays off unless the supervisor injected a broker.
        self.mqtt = MqttBridge(cfg, self.store, version=__version__, facts=self.health,
                               pairing=self.pairing_info,
                               renew_pairing=self.new_pair_code)
        # The bridge connects to the broker before Home Assistant is up, so its
        # first retained document says "ha": false. The HA connection coming up
        # is the moment that becomes untrue, and this republishes the facts.
        self.ha = HaClient(cfg, self.on_ha_event, on_connected=self.on_ha_connected)
        self.phase_meter = PhaseMeter(cfg, self.ha)
        self.machine_lab = MachineLab(cfg, self.phase_meter, self.store, self.push_phase_limit)
        # Håller en tittad kameraström varm en stund efter sista blicken.
        self.warmer = StreamWarmer(self)
        # Who owns which Wi-Fi entity in Home Assistant, rebuilt when the
        # household changes (a new phone, a rename).
        self._wifi: HomeWifi | None = None
        self._wifi_people: tuple[str, ...] = ()
        # When the household was last read: the map is rebuilt when it changes,
        # but not on every state change Home Assistant sends.
        self._wifi_checked = 0.0
        self.pair_code = ""
        self.pair_expires = 0.0
        self.new_pair_code()
        self.sockets: set[WebSocket] = set()
        self._send_sem = asyncio.Semaphore(_MAX_CONCURRENT_PUSHES)
        self._guest_revocation_lock = asyncio.Lock()
        # Pending "end" tasks, keyed by (device, door), for the linger window.
        self._live_end_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        # Recent app-initiated actions, keyed by (door, action), so the lock's
        # own unattributed report can be credited to whoever pressed the button.
        self._pending_attributions: dict[tuple[str, str], dict[str, Any]] = {}
        # When each door was last unlocked, to recognise its automatic relock.
        self._last_unlock: dict[str, float] = {}
        # Sedan när en port stått öppen, och om vi redan påmint för den öppningen.
        self._open_since: dict[str, float] = {}
        self._open_alerted: set[str] = set()
        self._garage_quiet_since: dict[str, float | None] = {}
        self._garage_arrivals: dict[str, asyncio.Task[None]] = {}
        self._garage_app_travel: dict[str, tuple[str, dict[str, Any]]] = {}
        self._garage_trips: dict[str, tuple[float, str | None]] = {}
        self._garage_fault_since: dict[str, tuple[str, float]] = {}
        self._garage_commands = {door.id: asyncio.Lock() for door in cfg.doors if door.is_garage}
        # Pairing attempts per client, to bound brute force.
        self._pair_attempts: dict[str, list[float]] = {}
        # Whether the journal's read path was already reported as diverging, so
        # the warning is logged once per divergence and not on every poll.
        self._journal_diverged = False
        # The newest computed price plan, served by /api/energy between ticks.
        self._energy_plan: dict[str, Any] | None = None

    def _journal_status(self) -> tuple[float | None, float | None, bool]:
        """The journal's read side: newest ingested, newest readable, and whether
        the read path is keeping up.

        ``last_event_at()`` is the ingest truth; the readable timestamp is taken
        through the *same* ``Store.events()`` the ``/api/events`` handler serves
        from, one row deep - not a second hand-rolled query. The read-side bug
        this guards against returned the oldest window, so once the journal
        outgrew it the newest events were ingested but never readable. Comparing
        the two reads catches exactly that (and would catch any future window
        mistake), while a tiny slack absorbs an event arriving in between.

        A divergence is logged once, when it appears, not on every poll.
        """
        ingested = self.store.last_event_at()
        newest = self.store.events(limit=1)
        read_at = float(newest[-1]["ts"]) if newest else None
        if ingested is None or read_at is None:
            # An empty journal is healthy; a readable event with no ingest
            # truth (or the reverse) is not.
            ok = ingested is None and read_at is None
        else:
            ok = read_at >= ingested - _JOURNAL_READ_EPSILON
        if not ok and not self._journal_diverged:
            _LOGGER.warning(
                "journal read path is behind: newest readable event %s, "
                "newest ingested %s",
                read_at, ingested,
            )
        self._journal_diverged = not ok
        return ingested, read_at, ok

    def health(self) -> dict[str, Any]:
        """The relay's facts, shared by ``/health`` and the MQTT bridge.

        ``last_event_at`` is the journal's *ingest* pulse - the newest event's
        timestamp (None on an empty journal) - and ``events`` is how much it
        holds. ``journal_read_at`` is the newest timestamp the read path
        actually hands back (built through the same ``Store.events()`` the app
        calls), and ``journal_ok`` says whether the read side shows the newest
        ingested event. Ingest and read are watched separately on purpose: the
        first bug was invisible to an ingest-only pulse because the events were
        stored and simply never readable.
        """
        ingested, read_at, ok = self._journal_status()
        return {
            "status": "ok",
            "ha": self.ha.connected,
            "apns": self.apns.live,
            "doors": len(self.cfg.doors),
            "energy": self.cfg.energy_enabled,
            "version": __version__,
            "last_event_at": ingested,
            "journal_read_at": read_at,
            "journal_ok": ok,
            "events": self.store.event_count(),
        }

    async def on_ha_connected(self) -> None:
        """Home Assistant is up: refresh the facts, then learn its origin.

        Awaitable from the websocket session, so the base URL is fetched and the
        projection republished before the session settles.
        """
        self.mqtt.publish_state()
        await self.refresh_wifi()
        await self.refresh_base_url()

    def wifi_mapper(self) -> HomeWifi | None:
        """The current household's Wi-Fi map, or None when the module is off.

        Rebuilt when the household changes: the app can add a phone or rename a
        person, and the entity that proves they are home is named after them.
        """
        if not self.cfg.wifi_enabled:
            return None
        now = time.time()
        if self._wifi is not None and now - self._wifi_checked < _WIFI_REMAP:
            return self._wifi
        self._wifi_checked = now
        people = tuple(self.store.persons())
        if self._wifi is None or people != self._wifi_people:
            self._wifi = HomeWifi(
                people,
                entity_map=self.cfg.wifi_people,
                home_ssids=self.cfg.home_ssids,
                home_bssids=self.cfg.home_bssids,
            )
            self._wifi_people = people
        return self._wifi

    async def refresh_wifi(self) -> None:
        """Read every state once, so a fresh start knows who is on the network.

        The relay subscribes to ``state_changed`` for the same facts, but a
        reading only changes when a phone joins or leaves: relying on the stream
        alone would leave a restart blind until the next roam.
        """
        mapper = self.wifi_mapper()
        if mapper is None:
            return
        moment = time.time()
        for reading in mapper.readings(await self.ha.states()):
            self.store.note_wifi(reading.person, evidence=reading.evidence, at=moment)
            _LOGGER.debug("Wi-Fi: %s at home via %s", reading.person, reading.entity_id)

    def note_wifi_state(self, event: dict[str, Any]) -> None:
        """One Home Assistant state change, as a Wi-Fi reading when it says home."""
        mapper = self.wifi_mapper()
        if mapper is None:
            return
        data = event.get("data") or {}
        new_state = data.get("new_state") or {}
        reading = mapper.reading(
            str(data.get("entity_id") or ""),
            new_state.get("state"),
            new_state.get("attributes") or {},
        )
        if reading is None:
            return
        self.store.note_wifi(reading.person, evidence=reading.evidence)
        _LOGGER.debug("Wi-Fi: %s at home via %s", reading.person, reading.entity_id)

    async def refresh_base_url(self) -> None:
        """Learn Home Assistant's origin, then republish the projection.

        A photo's ``entity_picture`` must be absolute (Home Assistant rejects a
        relative one), so the projection is only complete once Home Assistant
        answers with its own URL. On a change the whole projection is
        republished, so the retained discovery converges.
        """
        if self.mqtt.set_base_url(await self.ha.base_url()):
            self.mqtt.publish_all_now()

    def cancel_live_ends(self) -> None:
        for task in list(self._live_end_tasks.values()):
            task.cancel()
        self._live_end_tasks.clear()

    def new_pair_code(self) -> str:
        """Mint a fresh, short-lived pairing code (at startup and on demand)."""
        self.pair_code = secrets.token_hex(3).upper()
        self.pair_expires = time.time() + _PAIR_TTL
        return self.pair_code

    def pairing_info(self) -> dict[str, Any]:
        """The pairing code as Home Assistant shows it: the code while it is
        valid, and how many seconds that lasts.

        It goes on its own topic and never into /health - that document is open
        to anyone who can reach the relay, and a pairing code is a key.
        """
        left = max(0.0, self.pair_expires - time.time())
        return {
            "code": self.pair_code if left > 0 else "",
            "expires_in": int(left),
            "valid": left > 0,
        }

    def pairing_allowed(self, client: str) -> bool:
        """Record a pairing attempt; False once the client is over the limit."""
        now = time.time()
        recent = [t for t in self._pair_attempts.get(client, []) if now - t < _PAIR_WINDOW]
        if len(recent) >= _PAIR_MAX_ATTEMPTS:
            self._pair_attempts[client] = recent
            return False
        recent.append(now)
        self._pair_attempts[client] = recent
        return True

    # -- incoming events -----------------------------------------------------
    async def on_ha_event(self, event: dict[str, Any]) -> None:
        try:
            if event.get("event_type") == "state_changed":
                # En låsändring läses live i /state och blir aldrig en händelse.
                # Det som är värt att behålla här är en telefon som landar på
                # hemmanätet (närvaro) — och portens ändlägeskontakter.
                self.note_wifi_state(event)
                self._schedule_garage_arrival(event)
            mapped = from_ha(self.cfg, event)
            if mapped is None:
                return
            if mapped["source"] == "hemsmart":
                # The family's home app asked for this. Its identity is not a
                # door event of its own — it is the missing attribution for the
                # report the lock is already on its way to send, unattributed.
                # Recorded before that report lands, exactly like this app's own
                # action; the report then carries the name instead of a second
                # notification.
                self.note_app_action(
                    mapped["door"], mapped["action"],
                    {"name": "Hemsmart", "person": mapped.get("person")},
                    method="Hemsmart",
                )
                return
            await self._record_door_event(mapped)
        except Exception:
            _LOGGER.exception("failed to handle Home Assistant event")

    def _schedule_garage_arrival(self, event: dict[str, Any]) -> None:
        data = event.get("data") or {}
        entity_id = data.get("entity_id") or ""
        door = self.cfg.door_by_garage_sensor(entity_id)
        if door is None or entity_id not in (door.closed_contact, door.open_contact):
            return
        before = (data.get("old_state") or {}).get("state")
        after = (data.get("new_state") or {}).get("state")
        if before == after:
            return
        if entity_id == door.open_contact and after != "off":
            self._open_since.pop(door.id, None)
            self._garage_quiet_since.pop(door.id, None)
        task = self._garage_arrivals.pop(door.id, None)
        if task is not None:
            task.cancel()
        timestamp = _to_epoch(event.get("time_fired_ts") or event.get("time_fired"))
        end = "open" if entity_id == door.open_contact else "closed"
        arrival = end if (before, after) == ("on", "off") else None
        departure = end if (before, after) == ("off", "on") else None
        self._garage_arrivals[door.id] = asyncio.create_task(
            self._confirm_garage_position(door, arrival, departure, timestamp)
        )

    async def _confirm_garage_position(self, door: Door, arrival: str | None,
                                       departure: str | None, timestamp: float) -> None:
        try:
            await asyncio.sleep(_GARAGE_END_SETTLE)
            position = await self._garage_contact_position(door)
        finally:
            if self._garage_arrivals.get(door.id) is asyncio.current_task():
                self._garage_arrivals.pop(door.id)
        if position is None:
            return
        if position == "open":
            self._open_since.setdefault(door.id, timestamp)
        elif position == "closed":
            self._open_since.pop(door.id, None)
            self._garage_quiet_since.pop(door.id, None)
            self._open_alerted.discard(door.id)
        previous = self.store.last_event(door.id)
        if previous is not None and timestamp <= previous["ts"]:
            return
        try:
            if position == "between" and departure:
                started, _ = self._garage_trips.get(door.id, (timestamp, None))
                self._garage_trips[door.id] = (started, None)
                opening = departure == "closed"
                event = garage_departure(door, opening, timestamp)
                if previous is None or previous["action"] != event["action"]:
                    target = "unlock" if opening else "lock"
                    pending = self._pending_attributions.pop((door.id, target), None)
                    self._pending_attributions.pop((door.id, "lock" if opening else "unlock"), None)
                    self._garage_app_travel.pop(door.id, None)
                    if pending and 0 <= timestamp - pending["requested"] <= _GARAGE_DEPARTURE_ATTRIBUTION_TTL:
                        self._garage_app_travel[door.id] = (target, pending)
                    else:
                        pending = None
                    self._set_garage_source(event, pending)
                    await self._record_door_event(event, arrival=False)
            elif position == arrival:
                self._garage_trips.pop(door.id, None)
                key = f"garage_fault:{door.id}"
                if (self.store.setting(key) or "").startswith("travel:"):
                    self.store.set_setting(key, "travel")
                travel = self._garage_app_travel.pop(door.id, None)
                opened = position == "open"
                if previous is None or previous["door_open"] is not opened:
                    event = garage_arrival(door, opened, timestamp)
                    pending = (travel[1] if travel and travel[0] == event["action"]
                               and timestamp <= travel[1]["expires"] else None)
                    self._set_garage_source(event, pending)
                    await self._record_door_event(event)
                    return
            elif position in ("unknown", "conflict"):
                self._garage_app_travel.pop(door.id, None)
                self._pending_attributions.pop((door.id, "lock"), None)
                self._pending_attributions.pop((door.id, "unlock"), None)
            if self.cfg.live_enabled:
                await self._sync_existing_garage_activities(door, position, timestamp)
        except Exception:
            _LOGGER.exception("could not update the garage position")

    @staticmethod
    def _set_garage_source(event: dict[str, Any], pending: dict[str, Any] | None) -> None:
        if pending is None:
            event.update(source="garage_local", method="Fysisk knapp (antagen)")
        else:
            event.update(person=pending["person"], source="app", method=pending["method"])

    async def _record_door_event(self, mapped: dict[str, Any], *, arrival: bool = True) -> None:
        self._attribute(mapped)
        self._classify_auto_relock(mapped)
        self._track_unlock(mapped)
        previous = self.store.last_event(mapped["door"])
        self.store.add_event(mapped)
        self.mqtt.publish_state()
        if mapped.get("person"):
            self.mqtt.refresh(mapped["person"])
        door = self.cfg.door(mapped["door"])
        if not (door and door.is_garage):
            await self.broadcast(mapped)
        if arrival:
            await self.notify(mapped, previous=previous)
            await self.update_live_activity(mapped)

    # -- attribution ----------------------------------------------------------
    def note_app_action(self, door_id: str, action: str, device: dict[str, Any],
                        method: str = _APP_METHOD) -> None:
        """Remember that this device just asked for ``action`` on ``door_id``.

        Recorded *before* Home Assistant is called, because the lock can report
        the operation back before the service call returns.

        ``method`` is how the credit will read: "App" for this app's own
        screens, "Hemsmart" when the family's home app asked instead. Both are
        the same kind of fact — whose phone it was — so both take the same path.
        """
        door = self.cfg.door(door_id)
        ttl = _GARAGE_ATTRIBUTION_TTL if door is not None and door.is_garage else _ATTRIBUTION_TTL
        now = time.time()
        self._pending_attributions[(door_id, action)] = {
            "person": device.get("person") or None,
            "device": device.get("name"),
            "method": method,
            "requested": now,
            "expires": now + ttl,
        }

    def _attribute(self, ev: dict[str, Any]) -> None:
        """Credit an unattributed lock report to the app action that caused it.

        Only touches reports with no attribution of their own, so a keypad or
        fingerprint entry is never overwritten.
        """
        if ev.get("source") != "unattributed":
            return
        pending = self._pending_attributions.pop((ev["door"], ev["action"]), None)
        if pending is None or pending["expires"] < time.time():
            door = self.cfg.door(ev["door"])
            if door and door.is_garage:
                self._set_garage_source(ev, None)
            return
        if pending["person"]:
            ev["person"] = pending["person"]
        ev["source"] = "app"
        ev["method"] = pending.get("method") or _APP_METHOD

    def _classify_auto_relock(self, ev: dict[str, Any]) -> None:
        """Recognise a door's own auto-relock.

        The lock reports it as "unattributed", exactly like a manual lock, so it
        is inferred: a lock with no attribution of its own, on a door that was
        unlocked a moment ago, is the lock closing itself. Labelled "auto" so it
        reads "Automatiskt" in history and never notifies.
        """
        if ev.get("action") != "lock" or ev.get("source") != "unattributed":
            return
        door = self.cfg.door(ev["door"])
        if door is not None and door.is_garage:
            # En port som stängs är ingen automatisk återlåsning — den är bara
            # stängd. Låsets 30-sekundersfönster gäller bara lås.
            return
        unlocked_at = self._last_unlock.get(ev["door"])
        if unlocked_at is None or ev["ts"] - unlocked_at > _AUTO_RELOCK_WINDOW:
            return
        ev["source"] = "auto"
        ev["method"] = _AUTO_METHOD

    def _track_unlock(self, ev: dict[str, Any]) -> None:
        if ev.get("action") == "unlock":
            self._last_unlock[ev["door"]] = ev["ts"]

    # -- push ----------------------------------------------------------------
    def can_access_door(self, device: dict[str, Any], door: Door) -> bool:
        role = device.get("role")
        if door.is_garage:
            if role == "owner":
                return True
            if role == "guest" and (device.get("expires") is None or _guest_expired(device)):
                return False
            return door.id in self.store.garage_doors(device.get("person"))
        return role != "guest" or door.id in (_device_doors(device) or [])

    def device_can_access_garage(self, device_id: str, door: Door) -> bool:
        device = self.store.device(device_id)
        return device is not None and self.can_access_door(dict(device), door)

    def _payload(self, ev: dict[str, Any], door: Door) -> dict[str, Any]:
        # `aps.alert` is the fallback for a phone whose Notification Service
        # Extension does not run: Swedish, chosen here. The `event` alongside it
        # is the facts, including the door's human name, so the phone can write
        # the visible words itself, in its own language.
        person = ev.get("person") or "Någon"
        if door.is_garage:
            verb = "Öppnades" if ev["action"] == "unlock" else "Stängdes"
        else:
            verb = "Låstes upp" if ev["action"] == "unlock" else "Låstes"
        when = time.strftime("%H:%M", time.localtime(ev["ts"]))
        payload = {
            "aps": {
                "alert": {
                    "title": door.name,
                    "subtitle": (ev["method"] if ev.get("source") == "garage_local"
                                 else f"{person} · {ev.get('method') or 'Okänt'}"),
                    "body": f"{verb} {when}",
                },
                "sound": "default",
                "category": "GARAGE_EVENT" if door.is_garage else "DOOR_EVENT",
                "interruption-level": "time-sensitive",
                "thread-id": f"door-{door.id}",
                "mutable-content": 1,
                "relevance-score": 1.0,
            },
            "garage_event" if door.is_garage else "event": {
                **ev, "door_name": door.name, "kind": door.kind,
            },
        }
        if door.is_garage:
            payload["door"] = door.id
        return payload

    async def notify(self, ev: dict[str, Any], *,
                     previous: dict[str, Any] | None = None) -> None:
        door = self.cfg.door(ev["door"])
        if door is None:
            return
        # System events (auto-relock) are mirrored but never interrupt anyone.
        if ev.get("source") == "auto":
            return
        # A report that repeats the door's last action changes nothing — some
        # locks emit a redundant "lock" every hour. Never notify for noise.
        if previous is not None and previous.get("action") == ev["action"]:
            return
        payload = self._payload(ev, door)
        expiration = int(time.time()) + _ALERT_TTL
        # Collapse a burst on the same door and action into one notification.
        collapse_id = f"door-{door.id}-{ev['action']}"[:64]

        targets = []
        for device in self.store.devices():
            if device["role"] == "guest":
                continue  # a guest is not notified
            if not device["apns_token"]:
                continue
            prefs = _prefs(device["prefs"])
            if prefs.get("doors") and door.id not in prefs["doors"]:
                continue
            if ev.get("person") and prefs.get("skip_self") and device["person"] == ev["person"]:
                continue
            if not _wants(prefs, ev):
                continue
            targets.append(device)

        async def deliver(device: Any) -> None:
            async with self._send_sem:
                if door.is_garage and not self.device_can_access_garage(device["id"], door):
                    return
                result = await self.apns.send(
                    device["apns_token"],
                    payload,
                    env=normalize_env(device["apns_env"] or self.cfg.apns_env),
                    expiration=expiration,
                    collapse_id=collapse_id,
                )
            if result.invalidate_token:
                self.store.disable_apns(device["id"])

        await asyncio.gather(*(deliver(d) for d in targets))

    async def broadcast(self, ev: dict[str, Any]) -> None:
        dead = []
        for ws in self.sockets:
            try:
                await ws.send_json(ev)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.sockets.discard(ws)

    # -- live activities -----------------------------------------------------
    async def update_live_activity(self, ev: dict[str, Any]) -> None:
        """Keep the Lock Screen / Dynamic Island in step with a door."""
        if not self.cfg.live_enabled:
            return
        door = self.cfg.door(ev["door"])
        if door is None:
            return
        locked = ev["action"] != "unlock"
        attributes = {"doorID": door.id, "doorName": door.name}
        if door.is_garage:
            attributes["kind"] = "garage"
        state = live.content_state(
            locked=locked,
            since=ev["ts"],
            person=ev.get("person"),
            method=ev.get("method"),
            source=ev.get("source"),
            open_=not locked if door.is_garage else None,
        )
        if door.is_garage:
            state["garagePosition"] = "closed" if locked else "open"
        if locked:
            await self._lock_live_activity(door, state)
        else:
            await self._start_or_update_live_activity(door, attributes, state)

    async def _sync_existing_garage_activities(self, door: Door, position: str, since: float) -> None:
        opened = {"open": True, "closed": False}.get(position)
        state = live.content_state(locked=position == "closed", since=since, open_=opened)
        state["garagePosition"] = position
        if position == "closed":
            await self._lock_live_activity(door, state)
            return
        sends = []
        for row in self.store.live_activities(door.id):
            self._cancel_live_end(row["device"], door.id)
            if row["token"]:
                sends.append(self._live_send(
                    row["device"], door, row["token"], live.update_payload(state=state),
                    push_type="update", priority=10, ttl=_LIVE_TTL,
                ))
        await self._send_live(sends)

    async def _start_or_update_live_activity(
        self, door: Door, attributes: dict[str, Any], state: dict[str, Any]
    ) -> None:
        now = time.time()
        existing = {row["device"]: row for row in self.store.live_activities(door.id)}
        sends: list[dict[str, Any]] = []
        for device in self.store.devices():
            if device["role"] == "guest":
                continue  # no push-driven Live Activity for guests
            if door.is_garage and not self.can_access_door(dict(device), door):
                continue
            # An unlock cancels any pending "lingering locked" end.
            self._cancel_live_end(device["id"], door.id)
            row = existing.get(device["id"])
            if row is not None and row["token"]:
                # The app is up and told us the per-activity token: just update.
                sends.append(
                    self._live_send(
                        device["id"], door, row["token"],
                        live.update_payload(state=state),
                        push_type="update", priority=5, ttl=_LIVE_TTL,
                    )
                )
            elif row is not None and now - row["started"] < _LIVE_START_GRACE:
                continue  # a push-to-start is already in flight; avoid a duplicate
            elif device["live_start_token"]:
                sends.append(
                    self._live_send(
                        device["id"], door, device["live_start_token"],
                        live.start_payload(
                            attributes_type=self.cfg.live_attributes_type,
                            attributes=attributes,
                            state=state,
                        ),
                        push_type="start", priority=10, ttl=_LIVE_TTL,
                    )
                )
                self.store.touch_live_start(device["id"], door.id)
        await self._send_live(sends)

    async def _lock_live_activity(self, door: Door, state: dict[str, Any]) -> None:
        """Show "locked" briefly (so the card can offer Lås upp), then end it."""
        sends: list[dict[str, Any]] = []
        for row in self.store.live_activities(door.id):
            if not row["token"]:
                # A push-to-start we never got a token for: nothing to update.
                self.store.drop_live_activity(row["device"], door.id)
                continue
            sends.append(
                self._live_send(
                    row["device"], door, row["token"],
                    live.update_payload(state=state),
                    push_type="update", priority=10, ttl=_LIVE_TTL,
                )
            )
            self._schedule_live_end(row["device"], door.id, state)
        await self._send_live(sends)

    def _cancel_live_end(self, device_id: str, door_id: str) -> None:
        task = self._live_end_tasks.pop((device_id, door_id), None)
        if task is not None:
            task.cancel()

    def _schedule_live_end(self, device_id: str, door_id: str, state: dict[str, Any]) -> None:
        self._cancel_live_end(device_id, door_id)
        self._live_end_tasks[(device_id, door_id)] = asyncio.create_task(
            self._linger_then_end(device_id, door_id, state)
        )

    async def _linger_then_end(self, device_id: str, door_id: str,
                               state: dict[str, Any]) -> None:
        try:
            await asyncio.sleep(_LIVE_LINGER)
        except asyncio.CancelledError:
            return
        self._live_end_tasks.pop((device_id, door_id), None)
        door = self.cfg.door(door_id)
        if door is not None:
            await self._end_live_for_device(device_id, door, state)

    async def _end_live_for_device(self, device_id: str, door: Door,
                                   state: dict[str, Any]) -> None:
        sends: list[dict[str, Any]] = []
        for row in self.store.live_activities(door.id):
            if row["device"] != device_id:
                continue
            if row["token"]:
                sends.append(
                    self._live_send(
                        row["device"], door, row["token"],
                        live.end_payload(state=state),
                        push_type="end", priority=10, ttl=_LIVE_END_TTL,
                    )
                )
            self.store.drop_live_activity(row["device"], door.id)
        await self._send_live(sends)

    async def end_revoked_garage_activities(self, door: Door) -> None:
        content = live.content_state(locked=True, since=time.time())
        content["garagePosition"] = "unknown"
        for row in self.store.live_activities(door.id):
            device_id = row["device"]
            if not self.device_can_access_garage(device_id, door):
                self._cancel_live_end(device_id, door.id)
                await self._end_live_for_device(device_id, door, content)

    def _live_send(self, device_id: str, door: Door | None, token: str, payload: dict[str, Any],
                   *, push_type: str, priority: int, ttl: int,
                   kind: str = "door") -> dict[str, Any]:
        return {
            "device": device_id, "door": door.id if door is not None else "",
            "token": token, "payload": payload,
            "push_type": push_type, "priority": priority, "kind": kind,
            "expiration": int(time.time()) + ttl,
        }

    async def _send_live(self, sends: list[dict[str, Any]]) -> None:
        topic = live.topic(self.cfg.bundle_id)

        async def one(send: dict[str, Any]) -> None:
            async with self._send_sem:
                door = self.cfg.door(send["door"]) if send["door"] else None
                if (door and door.is_garage and send["push_type"] != "end"
                        and not self.device_can_access_garage(send["device"], door)):
                    return
                result = await self.apns.send(
                    # The HTTP push type of every Live Activity push is
                    # "liveactivity"; the start/update/end distinction lives in
                    # the payload's aps.event. Sending "update" as the header
                    # makes APNs answer 400 InvalidPushType.
                    send["token"], send["payload"], push_type="liveactivity",
                    priority=send["priority"], topic=topic, expiration=send["expiration"],
                )
            if result.invalidate_token:
                if send.get("kind") == "energy":
                    if send["push_type"] == "start":
                        self.store.set_live_energy_start_token(send["device"], "")
                    else:
                        self.store.drop_energy_activity(send["device"])
                elif send["push_type"] == "start":
                    self.store.set_live_start_token(send["device"], "")
                else:
                    self.store.drop_live_activity(send["device"], send["door"])

        await asyncio.gather(*(one(s) for s in sends))

    # -- energy: the cheapest hours of the day ------------------------------
    def energy_window_minutes(self) -> int:
        """The household's chosen window length, clamped to something sane.

        The length lives in the store (set from the app by an owner), so every
        phone and the scheduler agree; the add-on option is only the default.
        """
        stored = self.store.setting(_ENERGY_WINDOW_KEY)
        try:
            minutes = int(stored) if stored else self.cfg.energy_window_minutes
        except (TypeError, ValueError):
            minutes = self.cfg.energy_window_minutes
        return max(_ENERGY_WINDOW_MIN, min(minutes, _ENERGY_WINDOW_MAX))

    # -- waste: the household's collection days ------------------------------
    def waste_schedules(self) -> list[waste.Schedule]:
        """The collection days as the app configured them, broken rows dropped."""
        return waste.parse_schedules(_json_list(self.store.setting(_WASTE_SCHEDULES_KEY)))

    def waste_deadline(self) -> str:
        """The morning the bins must be out by - the household's own, or ours."""
        return self.store.setting(_WASTE_DEADLINE_KEY) or waste.DEFAULT_DEADLINE

    def waste_evening(self) -> str:
        """The hour the evening reminder goes out, the household's own."""
        return waste.clean_evening(self.store.setting(_WASTE_EVENING_KEY))

    def waste_lead_minutes(self) -> int:
        """How long before the deadline the countdown may appear, in minutes."""
        return waste.clamp_lead(self.store.setting(_WASTE_LEAD_KEY))

    async def compute_energy_plan(self) -> dict[str, Any] | None:
        """Read the price sensor from Home Assistant and compute the plan.

        None means the module is off, or Home Assistant carries no usable price
        sensor - there is nothing honest to show, so the caller says so.
        """
        if not self.cfg.energy_enabled:
            return None
        states = await self.ha.states()
        attributes = _price_attributes(states, self.cfg.price_entity)
        if attributes is None:
            return None
        now = time.time()
        currency = str(attributes.get("currency") or "").strip() or self.cfg.energy_currency
        return energy.plan(
            attributes,
            now=now,
            window_minutes=self.energy_window_minutes(),
            divisor=self.cfg.price_divisor,
            currency=currency,
            entity=self.cfg.price_entity,
        )

    async def run_energy(self) -> None:
        """The price pulse: brief in the morning, run the cheap window."""
        while True:
            try:
                await self._energy_tick()
            except Exception:
                _LOGGER.exception("energy tick failed")
            await asyncio.sleep(_ENERGY_INTERVAL)

    async def _energy_tick(self) -> None:
        if not self.cfg.energy_enabled or not self.cfg.ha_configured:
            return
        plan = await self.compute_energy_plan()
        if plan is None or not plan.get("available"):
            return
        self._energy_plan = plan
        now = time.time()
        await self._maybe_brief_energy(plan, now)
        await self._sync_energy_activity(plan, now)

    async def _maybe_brief_energy(self, plan: dict[str, Any], now: float) -> None:
        """One briefing a day, once the morning time has passed.

        The day is recorded *before* sending, in the store rather than in
        memory, so an add-on restart at 09:00 never sends a second briefing.
        """
        window = plan.get("ahead")
        if not window:
            return
        today = datetime.fromtimestamp(now).date().isoformat()
        if self.store.setting(_ENERGY_BRIEFED_KEY) == today:
            return
        target = _parse_hhmm(self.cfg.energy_morning_time)
        if target is None or _minutes_now(now) < target:
            return
        self.store.set_setting(_ENERGY_BRIEFED_KEY, today)
        title, body = energy.briefing_text(window, now)
        payload = energy.notification_payload(
            title=title, body=body, window=window, currency=plan["currency"]
        )
        expiration = int(now) + _ALERT_TTL
        targets = [
            device for device in self.store.devices()
            if _energy_brief_wants(device, now)
        ]

        async def deliver(device: Any) -> None:
            async with self._send_sem:
                result = await self.apns.send(
                    device["apns_token"], payload,
                    env=normalize_env(device["apns_env"] or self.cfg.apns_env),
                    expiration=expiration, collapse_id="energy-briefing",
                )
            if result.invalidate_token:
                self.store.disable_apns(device["id"])

        await asyncio.gather(*(deliver(device) for device in targets))

    async def push_phase_limit(self, phase: int, amps: float) -> None:
        goal = self.cfg.phase_goal_amps
        prefix = "Uppskattad belastning" if self.cfg.phase_current_estimated else "Belastning"
        reading = f"{amps:.1f}".replace(".", ",")
        payload = {
            "aps": {"alert": {
                "title": f"L{phase + 1} över målet på {goal} A",
                "body": f"{prefix}: {reading} A på L{phase + 1}. Se vilka laster som är igång i Energi.",
            }, "sound": "default"},
            "energy": "phase_limit",
        }

        async def deliver(device: Row) -> None:
            async with self._send_sem:
                result = await self.apns.send(
                    device["apns_token"], payload,
                    env=normalize_env(device["apns_env"] or self.cfg.apns_env),
                    expiration=int(time.time()) + 120, collapse_id=f"phase-limit-{phase}",
                )
            if result.invalidate_token:
                self.store.disable_apns(device["id"])

        await asyncio.gather(*(deliver(device) for device in self.store.devices()
                               if device["role"] in ("owner", "user") and device["apns_token"]
                               and self.machine_lab.alert_enabled(device["id"])))

    async def _sync_energy_activity(self, plan: dict[str, Any], now: float) -> None:
        """Run one Live Activity for the day's cheapest window, on time.

        The record of the running window lives in the store, so a restart in the
        middle of a window resumes it instead of starting a second one - and it
        is always ended (or its token pruned) once the window has closed.
        """
        active = _json_obj(self.store.setting(_ENERGY_ACTIVE_KEY))
        if active and now >= float(active.get("end", 0)):
            await self._end_energy_activity(active, plan)
            self.store.set_setting(_ENERGY_ACTIVE_KEY, "")
            active = None
        if active is not None:
            return
        for day in plan.get("days") or []:
            window = day.get("cheapest")
            if not window:
                continue
            if float(window["start"]) <= now < float(window["end"]):
                record = {
                    "date": day["date"],
                    "start": window["start"],
                    "end": window["end"],
                    "average": window["average"],
                    "lowest": window["lowest"],
                }
                self.store.set_setting(_ENERGY_ACTIVE_KEY, json.dumps(record))
                await self._start_energy_activity(record, plan)
                return

    async def _start_energy_activity(self, record: dict[str, Any],
                                     plan: dict[str, Any]) -> None:
        state = energy.live_state(
            start=record["start"], end=record["end"],
            average=record["average"], lowest=record["lowest"],
            currency=plan["currency"],
        )
        attributes = {"day": record["date"]}
        sends: list[dict[str, Any]] = []
        for device in self.store.devices():
            if not _energy_live_wants(device):
                continue
            token = device["live_energy_start_token"]
            if not token:
                continue
            sends.append(self._live_send(
                device["id"], None, token,
                energy.start_payload(
                    attributes_type=self.cfg.energy_attributes_type,
                    attributes=attributes, state=state,
                ),
                push_type="start", priority=10, ttl=_LIVE_TTL, kind="energy",
            ))
            self.store.touch_energy_start(device["id"])
        await self._send_live(sends)

    async def _end_energy_activity(self, record: dict[str, Any],
                                   plan: dict[str, Any]) -> None:
        state = energy.live_state(
            start=record["start"], end=record["end"],
            average=float(record.get("average") or 0.0),
            lowest=float(record.get("lowest") or 0.0),
            currency=plan["currency"],
        )
        rows = self.store.energy_activities()
        sends = [
            self._live_send(
                row["device"], None, row["token"],
                energy.end_payload(state=state),
                push_type="end", priority=10, ttl=_LIVE_END_TTL, kind="energy",
            )
            for row in rows if row["token"]
        ]
        await self._send_live(sends)
        for row in rows:
            self.store.drop_energy_activity(row["device"])

    # -- waste: the household's collection days ------------------------------
    # -- en port som står öppen ----------------------------------------------
    async def run_open_alerts(self) -> None:
        """Porten står öppen? Påminn familjen en gång, efter en stund."""
        while True:
            try:
                await self._open_alert_tick()
            except Exception:
                _LOGGER.exception("open alert tick failed")
            await asyncio.sleep(_OPEN_ALERT_INTERVAL)

    def _open_alert_minutes(self, door: Door) -> int:
        """The door's own limit, or the house's. 0 (or less) means off."""
        if door.open_alert_minutes is None:
            return self.cfg.open_alert_minutes
        return door.open_alert_minutes

    async def _open_alert_tick(self, now: float | None = None) -> None:
        """Start the clock, or remind once per opening.

        ``now`` is injectable so the reminder can be tested without waiting ten
        real minutes for a door to be forgotten.
        """
        moment = time.time() if now is None else now
        for door in self.cfg.doors:
            if not door.is_garage:
                continue
            await self.end_revoked_garage_activities(door)
            if door.closed_contact and door.open_contact:
                contacts = await self._garage_contacts(door)
                position = self._contact_position(*contacts)
                await self._garage_fault_tick(door, contacts, position, moment)
                if self._garage_origin_unverified(door, position):
                    position = "unknown"
            else:
                position = await self._garage_contact_position(door)
            minutes = self._open_alert_minutes(door)
            if minutes <= 0:
                continue
            if position is None:
                state = await self._garage_state(door)
                position = {True: "open", False: "closed"}.get(state["open"], "unknown")
            if position != "open":
                self._open_since.pop(door.id, None)
                self._garage_quiet_since.pop(door.id, None)
                if position == "closed":
                    self._open_alerted.discard(door.id)
                continue
            since = self._open_since.setdefault(door.id, moment)
            if door.id in self._open_alerted:
                continue
            quiet_since = await self._garage_silence_since(door, moment, since)
            if quiet_since is not None and moment - quiet_since >= minutes * 60:
                self._open_alerted.add(door.id)
                await self.send_open_alert(door, int((moment - since) // 60))

    async def _garage_fault_tick(self, door: Door, contacts: tuple[bool | None, bool | None],
                                 position: str, now: float) -> None:
        key = f"garage_fault:{door.id}"
        active, _, unverified_origin = (self.store.setting(key) or "").partition(":")
        trip = self._garage_trips.get(door.id)
        trusted_end = (position in ("closed", "open") and position != unverified_origin
                       and (trip is None or trip[1] != position))
        if trusted_end:
            self._garage_trips.pop(door.id, None)
            trip = None
        elif trip is not None and position == "between":
            self._garage_trips[door.id] = (trip[0], None)

        if position == "unknown":
            closed, opened = contacts
            reason = ("both_contacts" if closed is None and opened is None
                      else "closed_contact" if closed is None else "open_contact")
            delay = _GARAGE_FAULT_DELAY
        elif position == "conflict":
            reason, delay = "conflict", _GARAGE_CONFLICT_DELAY
        elif trip is not None and now - trip[0] >= _GARAGE_TRAVEL_LIMIT:
            reason, delay = "travel", 0
        elif trip is not None or (active == "travel" and not trusted_end):
            self._garage_fault_since.pop(door.id, None)
            return
        else:
            reason, delay = "restored", _GARAGE_RECOVERY_DELAY

        timing_key = "contacts" if position == "unknown" else reason
        previous = self._garage_fault_since.get(door.id)
        if previous is None or previous[0] != timing_key:
            previous = (timing_key, now)
            self._garage_fault_since[door.id] = previous
        if now - previous[1] < delay:
            return
        if reason == "restored":
            if not active:
                return
            self.store.set_setting(key, "")
        elif active:
            # Samma sammanhängande fel kan byta orsak. Uteblivet ändläge
            # kräver ett bekräftat ändläge innan återställningsbeskedet.
            if reason == "travel" and active != reason:
                self.store.set_setting(key, f"travel:{trip[1] or ''}")
            return
        else:
            self.store.set_setting(key, f"travel:{trip[1] or ''}" if reason == "travel" else reason)
        await self.send_garage_fault(door, reason)

    def _garage_origin_unverified(self, door: Door, position: str | None) -> bool:
        _, _, origin = (self.store.setting(f"garage_fault:{door.id}") or "").partition(":")
        return bool(origin and position == origin)

    async def send_garage_fault(self, door: Door, reason: str) -> None:
        subtitle, body = _GARAGE_FAULT_TEXT[reason]
        recovered = reason == "restored"
        aps = {
            "alert": {"title": door.name, "subtitle": subtitle, "body": body},
            "category": "GARAGE_EVENT",
            "interruption-level": "passive" if recovered else "time-sensitive",
            "thread-id": f"door-{door.id}-fault",
        }
        if not recovered:
            aps["sound"] = "default"
        payload = {"aps": aps, "door": door.id}
        if not recovered and door.snapshot_entity:
            payload.update(snapshot=f"/api/snapshot/{door.id}")
            aps["mutable-content"] = 1
        expiration = int(time.time()) + _ALERT_TTL

        async def deliver(device: Any) -> None:
            async with self._send_sem:
                current = self.store.device(device["id"])
                if (current is None or current["role"] != "owner" or not current["apns_token"]
                        or _prefs(current["prefs"]).get("enabled") is False):
                    return
                result = await self.apns.send(
                    current["apns_token"], payload,
                    env=normalize_env(current["apns_env"] or self.cfg.apns_env),
                    expiration=expiration, collapse_id=f"door-{door.id}-fault"[:64],
                )
            if result.invalidate_token:
                self.store.disable_apns(device["id"])

        await asyncio.gather(*(deliver(device) for device in self.store.devices()
                               if device["role"] == "owner" and device["apns_token"]))

    async def _garage_silence_since(self, door: Door, now: float, opened: float) -> float | None:
        sensors = [entity.strip() for entity in (door.open_alert_motion or "").split(",")
                   if entity.strip()]
        if not sensors:
            return opened
        camera_fps = [entity.strip() for entity in (door.open_alert_camera_fps or "").split(",")
                      if entity.strip()]
        try:
            states = await asyncio.gather(*(self.ha.entity_details(entity) for entity in sensors))
            fps = await asyncio.gather(*(self.ha.entity_state(entity) for entity in camera_fps))
            cameras_ready = all(float(value or 0) > 0 for value in fps)
        except (HTTPError, ValueError):
            self._garage_quiet_since[door.id] = None
            return None
        if not cameras_ready or any(not reading or reading.get("state") != "off" for reading in states):
            self._garage_quiet_since[door.id] = None
            return None

        # HA:s senaste övergång till av fångar även rörelse mellan två avläsningar.
        last_active = max(_to_epoch(reading.get("last_changed"), now)
                          for reading in states if reading is not None)
        quiet_since = self._garage_quiet_since.get(door.id, opened)
        if quiet_since is None:
            quiet_since = self._garage_quiet_since[door.id] = now
        return max(opened, quiet_since, last_active)

    def open_alert_payload(self, door: Door, minutes: int) -> dict[str, Any]:
        """The reminder itself: a question, and the door it is about."""
        aps: dict[str, Any] = {
            "alert": {
                "title": door.name,
                "subtitle": f"Öppen i {minutes} min",
                "body": "Ska den vara öppen? Öppna appen för att se garaget.",
            },
            "sound": "default",
            "category": "GARAGE_EVENT",
            "interruption-level": "time-sensitive",
            "thread-id": f"door-{door.id}",
            "mutable-content": 1,
            "relevance-score": 0.8,
        }
        payload: dict[str, Any] = {
            "aps": aps,
            "door": door.id,
            # Fakta, inte ord: appens notistjänst skriver texten på telefonens
            # språk. Den svenska aps-texten är bara fallback.
            "garage": {"door": door.id, "door_name": door.name, "minutes": minutes},
        }
        if door.open_alert_motion:
            aps["alert"]["body"] = "Ingen aktivitet i garaget på ett tag. Öppna appen för att se porten."
            payload["garage"]["without_activity"] = True
        if door.snapshot_entity:
            # The app's notification extension prefixes this with the relay it is
            # paired to and fetches it with its own token — so the relay never has
            # to know its own public address.
            payload["snapshot"] = f"/api/snapshot/{door.id}"
        return payload

    async def send_open_alert(self, door: Door, minutes: int) -> None:
        payload = self.open_alert_payload(door, minutes)
        collapse_id = f"door-{door.id}-open-alert"[:64]
        expiration = int(time.time()) + _ALERT_TTL

        targets = []
        for device in self.store.devices():
            if device["role"] == "guest":
                continue
            if not device["apns_token"]:
                continue
            prefs = _prefs(device["prefs"])
            if prefs.get("doors") and door.id not in prefs["doors"]:
                continue
            # Med flit förbi tysta timmar: en port som står öppen klockan tre på
            # natten är precis den nyhet man vill ha då.
            targets.append(device)

        async def deliver(device: Any) -> None:
            async with self._send_sem:
                if not self.device_can_access_garage(device["id"], door):
                    return
                result = await self.apns.send(
                    device["apns_token"], payload,
                    env=normalize_env(device["apns_env"] or self.cfg.apns_env),
                    expiration=expiration, collapse_id=collapse_id,
                )
            if result.invalidate_token:
                self.store.disable_apns(device["id"])

        await asyncio.gather(*(deliver(d) for d in targets))

    async def run_waste(self) -> None:
        """The bins pulse: remind the evening before, and again in the morning."""
        while True:
            try:
                await self._waste_tick()
            except Exception:
                _LOGGER.exception("waste tick failed")
            await asyncio.sleep(_WASTE_INTERVAL)

    async def _waste_tick(self, now: float | None = None) -> None:
        """Look at the date, and do whatever is due: a reminder, or the countdown.

        ``now`` is injectable, so the whole pulse can be tested without waiting
        for a real evening to come round.
        """
        schedules = self.waste_schedules()
        if not schedules:
            return
        moment = time.time() if now is None else now
        today = datetime.fromtimestamp(moment).date()
        tomorrow = datetime.fromtimestamp(moment + 86400).date()
        evening = _parse_hhmm(self.waste_evening())
        if evening is not None and _minutes_now(moment) >= evening:
            await self._remind_waste(schedules, day=tomorrow,
                                     key=_WASTE_EVENING_SENT_KEY, evening=True, now=moment)
        deadline = waste.deadline_at(today, self.waste_deadline())
        if deadline - _WASTE_REMINDER_LEAD <= moment < deadline:
            await self._remind_waste(schedules, day=today,
                                     key=_WASTE_MORNING_SENT_KEY, evening=False, now=moment)
        await self._sync_waste_activity(schedules, moment)

    async def _remind_waste(self, schedules: list[waste.Schedule], *, day: Any,
                            key: str, evening: bool, now: float) -> None:
        """One reminder about one day's collection, once.

        The day is recorded before sending, so a restart later the same evening
        does not send it twice.
        """
        names = waste.due_on(schedules, day)
        if not names or self.store.setting(key) == day.isoformat():
            return
        self.store.set_setting(key, day.isoformat())
        if evening:
            title, body = waste.evening_text(names, day)
        else:
            title, body = waste.morning_text(names, self.waste_deadline())
        payload = waste.notification_payload(
            title=title, body=body, names=names, day=day, evening=evening
        )
        expiration = int(now) + _ALERT_TTL
        targets = [
            device for device in self.store.devices() if _waste_wants(device, now)
        ]

        async def deliver(device: dict[str, Any]) -> None:
            async with self._send_sem:
                result = await self.apns.send(
                    device["apns_token"], payload,
                    env=normalize_env(device["apns_env"] or self.cfg.apns_env),
                    expiration=expiration, collapse_id="waste-reminder",
                )
            if result.invalidate_token:
                self.store.disable_apns(device["id"])

        await asyncio.gather(*(deliver(device) for device in targets))

    async def _sync_waste_activity(self, schedules: list[waste.Schedule], now: float) -> None:
        """Run one Live Activity through the morning the bins go out.

        It starts when the morning has begun and ends when the deadline has
        passed: a countdown is worth having exactly while there is still time to
        act on it. The record of what is running lives in the store, so a restart
        mid-morning resumes it rather than starting a second one.
        """
        active = _json_obj(self.store.setting(_WASTE_ACTIVE_KEY))
        if active and now >= float(active.get("deadline", 0)):
            await self._end_waste_activity(active)
            self.store.set_setting(_WASTE_ACTIVE_KEY, "")
            active = None
        if active is not None:
            return
        today = datetime.fromtimestamp(now).date()
        names = waste.due_on(schedules, today)
        deadline = waste.deadline_at(today, self.waste_deadline())
        lead = self.waste_lead_minutes() * 60
        if not names or not deadline - lead <= now < deadline:
            return
        record = {"names": names, "day": today.isoformat(), "deadline": deadline}
        self.store.set_setting(_WASTE_ACTIVE_KEY, json.dumps(record))
        await self._start_waste_activity(record)

    async def _start_waste_activity(self, record: dict[str, Any]) -> None:
        state = waste.live_state(
            names=list(record.get("names") or []),
            day=datetime.fromisoformat(str(record.get("day"))).date(),
            deadline=float(record.get("deadline") or 0),
        )
        attributes = {"names": record.get("names") or []}
        sends: list[dict[str, Any]] = []
        for device in self.store.devices():
            if not _waste_live_wants(device):
                continue
            token = device["live_waste_start_token"]
            if not token:
                continue
            sends.append(self._live_send(
                device["id"], None, token,
                waste.start_payload(
                    attributes_type=_WASTE_ATTRIBUTES_TYPE,
                    attributes=attributes, state=state,
                ),
                push_type="start", priority=10, ttl=_LIVE_TTL, kind="waste",
            ))
            self.store.touch_waste_start(device["id"])
        await self._send_live(sends)

    async def _end_waste_activity(self, record: dict[str, Any]) -> None:
        state = waste.live_state(
            names=list(record.get("names") or []),
            day=datetime.fromisoformat(str(record.get("day"))).date(),
            deadline=float(record.get("deadline") or 0),
        )
        rows = self.store.waste_activities()
        sends = [
            self._live_send(
                row["device"], None, row["token"],
                waste.end_payload(state=state),
                push_type="end", priority=10, ttl=_LIVE_END_TTL, kind="waste",
            )
            for row in rows if row["token"]
        ]
        await self._send_live(sends)
        for row in rows:
            self.store.drop_waste_activity(row["device"])

    # -- actions -------------------------------------------------------------
    async def proximity_unlock(
        self, payload: dict[str, Any], device: dict[str, Any]
    ) -> dict[str, Any]:
        """Verify a phone's signed offer, and unlock only if policy allows.

        Two signatures and one fresh counter: the node's, over the offer, and
        the phone's, over a challenge built from it. Every refusal is logged
        with its reason and the presence that decided it — a refusal before the
        replay row leaves no other trace.
        """
        received = time.monotonic()
        device_id = str(device["id"])
        person = device.get("person")
        now = time.time()
        presence = self.store.presence(now=now).get(str(person or ""), {})
        home = presence.get("state") == "home"

        def refuse(reason: str) -> None:
            _LOGGER.info(
                "proximity: refused device=%s reason=%s presence=%s/%s stale=%s prep=%.2fs",
                device_id,
                reason,
                presence.get("state"),
                presence.get("source"),
                presence.get("stale"),
                time.monotonic() - received,
            )
            raise HTTPException(403, reason)

        door_arg = str(payload.get("door") or "")
        door = self.cfg.door(door_arg) or self.cfg.door_by_lock_entity(door_arg)
        if door is None:
            raise HTTPException(400, proximity.UNKNOWN_DOOR)
        if not door.lock_entity:
            raise HTTPException(400, proximity.DOOR_HAS_NO_LOCK)

        door_id = proximity.door_id_for(door.lock_entity)
        try:
            offer = proximity.Offer.from_payload(payload).with_door(door_id)
        except proximity.ProximityError as err:
            raise HTTPException(400, err.reason) from err

        node = self.store.node(door_id.hex())
        if node is None:
            refuse(proximity.UNKNOWN_NODE)
        if not node["enabled"]:
            refuse(proximity.NODE_DISABLED)
        if not offer.verify_node(str(node["pubkey"])):
            refuse(proximity.BAD_NODE_SIGNATURE)

        key = self.store.device_key(device_id)
        if not key:
            refuse(proximity.UNKNOWN_DEVICE_KEY)
        if not offer.verify_device(key, device_id):
            refuse(proximity.BAD_DEVICE_SIGNATURE)

        allowed = device.get("doors")
        if allowed:
            try:
                allowed_doors = (
                    json.loads(allowed) if isinstance(allowed, str) else list(allowed)
                )
            except ValueError:
                allowed_doors = []
            if door.id not in allowed_doors:
                refuse(proximity.DOOR_NOT_ALLOWED)

        epoch_hex = offer.epoch.hex()
        if not self.store.remember_offer(
            door_id.hex(), epoch_hex, offer.counter, device_id, accepted=False, ts=now
        ):
            refuse(proximity.REPLAY)

        # A configured presence entity outranks the node's own sensor: a camera
        # outside the door sees someone *outside*, which is what "at the door"
        # means — and standing in the hall no longer counts.
        door_presence = offer.presence
        require_presence = self.cfg.proximity_require_presence
        if door.presence_entity:
            camera = await self.ha.entity_state(door.presence_entity)
            door_presence = 1 if camera == "on" else 0
            require_presence = True
            if door_presence == 0:
                _LOGGER.info(
                    "proximity: %s is %s — not unlocking on the phone alone",
                    door.presence_entity,
                    camera,
                )

        reason = proximity.decide(
            hour=datetime.now().astimezone().hour,
            now=now,
            last_accepted=self.store.last_proximity_unlock(device_id, door_id.hex()),
            person_home=home,
            presence=door_presence,
            policy=proximity.Policy(
                window_from=self.cfg.proximity_window_from,
                window_to=self.cfg.proximity_window_to,
                rate_seconds=self.cfg.proximity_rate_seconds,
                require_home=self.cfg.proximity_require_home,
                require_presence=require_presence,
            ),
        )
        # Deleting on every request is a commit per unlock for nothing: the
        # cache only needs trimming now and then.
        if now - getattr(self, "_last_proximity_prune", 0.0) > 300:
            self.store.prune_proximity(now - self.cfg.proximity_cache_seconds)
            self._last_proximity_prune = now
        if reason is not None:
            self.store.mark_offer(
                door_id.hex(), epoch_hex, offer.counter, accepted=False, reason=reason
            )
            refuse(reason)

        if not self.cfg.proximity_enabled:
            self.store.mark_offer(
                door_id.hex(), epoch_hex, offer.counter, accepted=False, reason="dry_run"
            )
            _LOGGER.info(
                "proximity: dry run door=%s device=%s counter=%s",
                door.id,
                device_id,
                offer.counter,
            )
            return {
                "ok": True,
                "dry_run": True,
                "door": door.id,
                "counter": offer.counter,
            }

        self.store.mark_offer(door_id.hex(), epoch_hex, offer.counter, accepted=True)
        _LOGGER.info(
            "proximity: unlock door=%s device=%s person=%s counter=%s presence=%s/%s "
            "rssi=%s prep=%.2fs",
            door.id,
            device_id,
            person,
            offer.counter,
            presence.get("state"),
            presence.get("source"),
            payload.get("rssi"),
            time.monotonic() - received,
        )
        started = time.monotonic()
        result = await self.do_action(door.id, "unlock", device)
        _LOGGER.info(
            "proximity: door=%s confirmed=%s in %.2fs",
            door.id,
            result.get("confirmed"),
            time.monotonic() - started,
        )
        return {
            "ok": bool(result.get("ok")),
            "dry_run": False,
            "door": door.id,
            "counter": offer.counter,
            **result,
        }

    async def do_action(self, door_id: str, action: str,
                        device: dict[str, Any] | None = None) -> dict[str, Any]:
        door = self.cfg.door(door_id)
        if door is None:
            raise HTTPException(400, "unknown door")
        if door.is_garage:
            async with self._garage_commands[door.id]:
                return await self._do_garage_action(door, action, device)
        if action not in ("lock", "unlock"):
            raise HTTPException(400, "unknown action")
        if device is not None:
            # Before the service call: the lock may report back first.
            self.note_app_action(door.id, action, device)
        ok = await self.ha.call_service("lock", action, {"entity_id": door.lock_entity})
        if not ok:
            return {"ok": False, "confirmed": False}
        await asyncio.sleep(1.0)
        state = await self.ha.entity_state(door.lock_entity)
        confirmed = state == ("unlocked" if action == "unlock" else "locked")
        return {"ok": True, "confirmed": confirmed}

    async def _entity_on(self, entity_id: str | None) -> bool | None:
        """True/False for a sensor, None when it is absent or unreadable."""
        if not entity_id:
            return None
        state = await self.ha.entity_state(entity_id)
        if state in ("on", "off"):
            return state == "on"
        return None

    async def _garage_state(self, door: Door) -> dict[str, Any]:
        """Where the door is: open, closed, or somewhere between the sensors.

        ``open`` is True only when the open sensor says so and False only when
        the closed one does. Anything else is unknown — a garage door must never
        be reported closed by default.
        """
        closed = await self._entity_on(door.closed_sensor)
        opened = await self._entity_on(door.open_sensor)
        moving = await self._entity_on(door.moving_sensor)
        if opened:
            position: bool | None = True
        elif closed:
            position = False
        else:
            position = None
        return {"open": position, "moving": moving}

    async def _garage_contact_position(self, door: Door, *, settled: bool = False) -> str | None:
        """En dörrkontakt är av vid magneten. För riktning måste ändläget ha stabiliserats."""
        if not (door.closed_contact or door.open_contact):
            return None
        if not door.closed_contact or not door.open_contact or door.closed_contact == door.open_contact:
            return "unknown"
        if not settled:
            return self._contact_position(*await self._garage_contacts(door))
        try:
            details = await asyncio.gather(
                self.ha.entity_details(door.closed_contact), self.ha.entity_details(door.open_contact)
            )
        except HTTPError:
            return "unknown"
        now = time.time()
        if any(not item or item.get("state") not in ("on", "off")
               or now - _to_epoch(item.get("last_changed"), now) < _GARAGE_END_SETTLE
               for item in details):
            return "unknown"
        return self._contact_position(*(item["state"] == "on" for item in details))

    async def _garage_contacts(self, door: Door) -> tuple[bool | None, bool | None]:
        async def read(entity: str | None) -> bool | None:
            try:
                return await self._entity_on(entity)
            except HTTPError:
                return None

        if door.closed_contact == door.open_contact:
            return None, None
        closed, opened = await asyncio.gather(read(door.closed_contact), read(door.open_contact))
        return closed, opened

    @staticmethod
    def _contact_position(closed_end_open: bool | None, open_end_open: bool | None) -> str:
        if closed_end_open is None or open_end_open is None:
            return "unknown"
        if not closed_end_open and not open_end_open:
            return "conflict"
        if not closed_end_open:
            return "closed"
        if not open_end_open:
            return "open"
        return "between"

    async def _do_garage_action(self, door: Door, action: str,
                                device: dict[str, Any] | None) -> dict[str, Any]:
        """Press one of the port's buttons — the device owns the interlocks.

        ESPHome refuses to pulse in the wrong state, so the relay checks first
        and says *why* nothing happened instead of reporting a silent success.
        """
        spec = _GARAGE_ACTIONS.get(action)
        if spec is None:
            raise HTTPException(400, "unknown action")
        field, event_action = spec
        use_contacts = door.has_contact_control and action in ("open", "close")
        if use_contacts:
            field = "pulse_button"  # Samma spärrade knapp som tidigare; aldrig Testpuls.
        entity_id = getattr(door, field, None)
        if not entity_id:
            raise HTTPException(400, f"{door.id} has no {field.replace('_', ' ')}")

        before = await self._garage_state(door)
        if use_contacts:
            expected = "closed" if action == "open" else "open"
            position = await self._garage_contact_position(door, settled=True)
            if (before["moving"] is not False or position != expected
                    or self._garage_origin_unverified(door, position)):
                return {"ok": False, "confirmed": False, "detail": "end position not confirmed"}
        if door.has_contact_control and action == "stop":
            if before["moving"] is not True or await self._garage_contact_position(door) != "between":
                return {"ok": False, "confirmed": False, "detail": "not moving"}
        if door.has_contact_control and action == "pulse":
            if before["moving"] is not False or await self._garage_contact_position(door, settled=True) != "between":
                return {"ok": False, "confirmed": False, "detail": "end position not confirmed"}
        if action == "open" and before["open"] is True:
            return {"ok": False, "confirmed": False, "detail": "already open"}
        if action == "close" and before["open"] is False:
            return {"ok": False, "confirmed": False, "detail": "already closed"}
        if action == "stop" and before["moving"] is False:
            return {"ok": False, "confirmed": False, "detail": "not moving"}
        if action == "pulse" and (before["open"] is not None or before["moving"] is True):
            return {"ok": False, "confirmed": False, "detail": "not between"}

        if device is not None and device.get("id"):
            # Läs om behörigheten efter väntan på kommandolåset och givarna.
            current = self.store.device(device["id"])
            if current is None or not self.can_access_door(dict(current), door):
                raise HTTPException(403, "not your door")
            device = dict(current)
            if not _schedule_ok(device, time.time()):
                raise HTTPException(403, "outside the guest's hours")

        if door.closed_contact and door.open_contact:
            # Stopp eller en ny puls bryter sambandet med en tidigare körning.
            self._garage_app_travel.pop(door.id, None)
            self._pending_attributions.pop((door.id, "lock"), None)
            self._pending_attributions.pop((door.id, "unlock"), None)
        if device is not None and event_action is not None:
            # The end-of-travel event lands a moment later; credit it to whoever
            # pressed, exactly like an app-initiated lock.
            self.note_app_action(door.id, event_action, device)

        try:
            ok = await self.ha.call_service("button", "press", {"entity_id": entity_id})
        except HTTPError:
            ok = False
        if not ok:
            if event_action is not None:
                self._pending_attributions.pop((door.id, event_action), None)
            return {"ok": False, "confirmed": False}

        await asyncio.sleep(_GARAGE_CONFIRM_DELAY)
        after = await self._garage_state(door)
        confirmed: bool | None
        if use_contacts:
            position = await self._garage_contact_position(door)
            confirmed = (None if position in (None, "unknown", "conflict") or after["moving"] is None
                         else after["moving"] and position != expected)
        elif action == "stop":
            confirmed = None if after["moving"] is None else after["moving"] is False
        elif action == "pulse":
            # Impulsen startar porten; rörelseflaggan är kvittot.
            confirmed = None if after["moving"] is None else after["moving"] is True
        elif before["open"] is None:
            # No usable end sensors: never claim the door did something.
            confirmed = None
        elif action == "open":
            # Success means the door left the closed position, not that it has
            # already arrived — an opening takes tens of seconds.
            confirmed = after["open"] is not False
        else:
            confirmed = after["open"] is not True
        if door.closed_contact and door.open_contact:
            if action == "stop" and confirmed is True:
                self._garage_trips.pop(door.id, None)
            elif action != "stop" and after["moving"] is True:
                origin = expected if use_contacts else None
                self._garage_trips.setdefault(door.id, (time.time(), origin))
        return {"ok": True, "confirmed": confirmed}

    async def door_state(self, door: Door) -> dict[str, Any]:
        if door.is_garage:
            garage = await self._garage_state(door)
            contact_position = await self._garage_contact_position(door)
            if self._garage_origin_unverified(door, contact_position):
                contact_position = "unknown"
            return {
                "id": door.id, "name": door.name, "kind": "garage",
                "locked": None,
                "open": garage["open"], "moving": garage["moving"],
                # Kan reläet veta var porten är? Bara med båda ändlägesgivarna.
                # Utan dem är appen blind med flit — och erbjuder "aktivera"
                # i stället för att gissa ett läge.
                "tracking": bool(door.closed_sensor and door.open_sensor),
                "garage_position": contact_position,
                "garage_contact_control": door.has_contact_control,
                "garage_can_stop": bool(door.stop_button),
                "last_event": self.describe_event(self.store.last_event(door.id)),
            }
        locked = None
        state = await self.ha.entity_state(door.lock_entity)
        if state == "locked":
            locked = True
        elif state == "unlocked":
            locked = False
        opened = None
        if door.door_sensor:
            s = await self.ha.entity_state(door.door_sensor)
            if s in ("on", "off"):
                opened = s == "on"
        return {
            "id": door.id, "name": door.name, "kind": "lock",
            "locked": locked, "open": opened,
            "last_event": self.store.last_event(door.id),
        }

    def describe_event(self, event: dict[str, Any] | None) -> dict[str, Any] | None:
        if event is not None:
            door = self.cfg.door(event["door"])
            if door and door.is_garage:
                return {**event, "kind": "garage", "door_name": door.name}
        return event

    # -- slots: the lock's code table ----------------------------------------
    async def slots_snapshot(self, door_id: str) -> dict[str, Any]:
        """One door's slot table, resolved live from Home Assistant's states."""
        door = self.cfg.door(door_id)
        if door is None:
            raise HTTPException(400, "unknown door")
        states = await self.ha.states()
        slots_state = _slot_sensor(states, door, "_slots")
        if slots_state is None:
            # The door exists, the lock has not reported a slot table (yet).
            return {"door": door.id, "name": door.name, "capacity": None, "slots": []}
        attrs = _attributes(slots_state)
        entry_id = str(attrs.get("entry_id") or door.entry_id or "")
        facts = _lock_facts(states, door, slots_state, entry_id)
        return {
            "door": door.id,
            "name": door.name,
            "capacity": _capacity(facts),
            "slots": _slot_rows(attrs, door.id),
        }

    async def access_people(self) -> list[dict[str, Any]]:
        """People who exist only as named slots in Home Assistant.

        A fingerprint or a PIN is access even without the app: the name on the
        slot *is* the person, so Personer must show them (with no device) and
        let an invitation be minted later. One person can be on several doors
        and carry several credential kinds; a nameless slot is nobody.
        """
        states = await self.ha.states()
        found: dict[str, dict[str, set[str]]] = {}
        for door in self.cfg.doors:
            slots_state = _slot_sensor(states, door, "_slots")
            if slots_state is None:
                continue
            for row in _slot_rows(_attributes(slots_state), door.id):
                name = str(row.get("name") or "").strip()
                if not name:
                    continue
                entry = found.setdefault(
                    name, {"doors": set(), "credentials": set()}
                )
                entry["doors"].add(door.id)
                entry["credentials"].update(
                    str(kind) for kind in (row.get("credentials") or [])
                )
        return [
            {
                "name": name,
                "doors": sorted(entry["doors"]),
                "credentials": sorted(entry["credentials"]),
            }
            for name, entry in sorted(found.items())
        ]

    async def slot_entry_id(self, door_id: str) -> str:
        """The live config entry id for a door, read from Home Assistant.

        The integration re-mints an entry id whenever its entry is re-created,
        so the config's value is only a fallback; the slots sensor carries the
        one a service call must use today.
        """
        door = self.cfg.door(door_id)
        if door is None:
            raise HTTPException(400, "unknown door")
        states = await self.ha.states()
        slots_state = _slot_sensor(states, door, "_slots")
        entry_id = ""
        if slots_state is not None:
            entry_id = str(_attributes(slots_state).get("entry_id") or "")
        entry_id = entry_id or door.entry_id or ""
        if not entry_id:
            raise HTTPException(409, "this door's slot table is not known to Home Assistant yet")
        return entry_id

    # -- guest identity: one invitation, matching codes on each door ----------
    async def create_lock_guest(self, door_id: str, name: str, days: list[int],
                                from_time: str | None, to_time: str | None,
                                expires: float | None,
                                code: str | None = None) -> dict[str, Any] | None:
        """Write the guest's code on one door, best-effort.

        Weekdays mean a recurring guest (the integration enforces the window);
        without them, a simple guest. The name rides on the slot, so a later
        keypad event attributes to the person. ``code`` is the guest's one code
        - the caller generates it once and passes the same digits here for every
        door, so the household never ends up with different codes per door.

        Returns ``{"slot", "code", "until"}`` or None when this door's lock
        cannot take it — the invitation still stands, so an unreachable lock
        never blocks it. The code is returned to the caller once and is never
        logged or stored here.
        """
        try:
            entry_id = await self.slot_entry_id(door_id)
        except HTTPException as err:
            _LOGGER.warning("guest %s: no slot table for door %s (%s)",
                            name, door_id, err.detail)
            return None
        until = _iso_until(expires) if expires is not None else None
        if days:
            service = "create_recurring_guest"
            data: dict[str, Any] = {
                "name": name,
                "schedule": [_schedule_window(days, from_time, to_time)],
                "entry_id": entry_id,
            }
        else:
            service = "create_guest_code"
            data = {"name": name, "entry_id": entry_id}
        if until is not None:
            # The end date travels with the code whatever its kind: a weekly
            # window must not let a cleaner's code outlive the arrangement.
            data["until"] = until
        if code:
            data["code"] = code
        ok, response = await self.ha.call_service_result("hemnyckel", service, data)
        if not ok:
            _LOGGER.warning("guest %s: %s refused on door %s", name, service, door_id)
            return None
        row = _service_row(response, entry_id)
        created = str((row or {}).get("code") or "")
        slot = (row or {}).get("slot")
        if not created or slot is None:
            _LOGGER.warning("guest %s: %s returned no code for door %s",
                            name, service, door_id)
            return None
        return {"slot": int(slot), "code": created, "until": (row or {}).get("until")}

    def queue_invite_revocations(self, device_id: str) -> str | None:
        """Spara de återkallelser som ska överleva att enheten tas bort."""
        device = self.store.device(device_id)
        if device is None:
            return None
        invite = self.store.invite_for_device(device_id)
        person = str(device["person"] or (invite["name"] if invite else "") or "")
        if not person:
            return None
        if any(other["id"] != device_id and other["person"] == person
               and not _guest_expired(dict(other)) for other in self.store.devices()):
            return None  # Personens andra enhet behöver fortfarande koderna.
        registry = self.store.guest_slots(person)
        invites = self.store.invites_for_person(person)
        # Registret vinner för en dörr som har redigerats eller bytt plats.
        # Äldre gäster kan ha sina kopplingar enbart i en inbjudan.
        slots = set(registry.items())
        for issued in invites:
            slots.update((door, slot) for door, slot in _json_map(issued["slots"]).items()
                         if door not in registry)
        if not slots:
            return None
        self.store.queue_guest_revocations(person, slots, time.time())
        self.store.set_guest_slots(person, {})
        for invite in invites:
            self.store.clear_invite_slots(str(invite["code"]))
        return person

    async def retry_guest_revocations(self, person: str | None = None) -> list[str]:
        """Behåll varje plats tills integrationen kan ge ett entydigt svar."""
        failed: set[str] = set()
        async with self._guest_revocation_lock:
            for pending in self.store.guest_revocations(person):
                door_id = pending["door"]
                if not await self._revoke_queued_guest(pending):
                    failed.add(door_id)
                    continue
                self.store.finish_guest_revocation(pending)
        return sorted(failed)

    async def _revoke_queued_guest(self, pending: Row) -> bool:
        try:
            entry_id = await self.slot_entry_id(pending["door"])
        except (HTTPException, HTTPError):
            _LOGGER.warning("revoke: no slot table for door %s", pending["door"])
            return False
        ok, response = await self.ha.call_service_result(
            "hemnyckel", "revoke_guest_code",
            {"slot": pending["slot"], "entry_id": entry_id,
             "expected_name": pending["person"],
             "created_before": _iso_until(pending["requested"])},
        )
        row = response.get(entry_id) if ok and isinstance(response, dict) else None
        if isinstance(row, dict) and row.get("slot") == pending["slot"]:
            if row.get("revoked") is True or row.get("already_clear") is True:
                return True
            if row.get("guest_changed") is True:
                _LOGGER.info("revoke: door %s slot %s has a newer guest",
                             pending["door"], pending["slot"])
                return True
        _LOGGER.warning("revoke: door %s slot %s not confirmed; will retry",
                        pending["door"], pending["slot"])
        return False

    async def run_guest_revocations(self) -> None:
        while True:
            await asyncio.sleep(_GUEST_REVOKE_INTERVAL)
            try:
                await self.retry_guest_revocations()
            except Exception:
                _LOGGER.exception("could not retry guest revocations")

    async def revoke_person_codes(self, person: str, *,
                                  skip: set[tuple[str, int]] | None = None) -> list[str]:
        """Clear every lock code a person holds, best-effort.

        For a guest without a phone there is no device to revoke, so the
        person's own registry and every invitation that carried their slots are
        the sources. ``skip`` names slots already cleared as complete slots
        (PIN and fingerprint), so a deletion never asks twice. Returns the
        doors that could not be reached: a guest is never forgotten while a
        code is still live on a lock.
        """
        slots: dict[str, int] = {}
        for invite in self.store.invites_for_person(person):
            slots.update(_json_map(invite["slots"]))
        slots.update(self.store.guest_slots(person))
        failed: list[str] = []
        for door_id, slot in slots.items():
            if self.cfg.door(door_id) is None:
                continue
            if skip is not None and (door_id, int(slot)) in skip:
                continue
            if not await self.revoke_lock_guest(door_id, int(slot)):
                failed.append(door_id)
        if not failed:
            for invite in self.store.invites_for_person(person):
                self.store.clear_invite_slots(str(invite["code"]))
            self.store.set_guest_slots(person, {})
        return failed

    async def clear_person_slots(
        self, person: str
    ) -> tuple[list[tuple[str, int]], list[str]]:
        """Clear every named slot a person holds — PIN, finger and RFID.

        This is the complete deletion: the slot name is what makes a credential
        a person, so leaving a template behind would resurrect them as an
        unnamed access-only row. Returns the cleared slots and the doors that
        failed; a person is never forgotten while a fingerprint is still live.
        """
        states = await self.ha.states()
        cleared: list[tuple[str, int]] = []
        failed: list[str] = []
        for door in self.cfg.doors:
            slots_state = _slot_sensor(states, door, "_slots")
            if slots_state is None:
                continue
            attrs = _attributes(slots_state)
            entry_id = str(attrs.get("entry_id") or door.entry_id or "")
            if not entry_id:
                continue
            for row in _slot_rows(attrs, door.id):
                if str(row.get("name") or "").strip() != person:
                    continue
                ok = await self.ha.call_service(
                    "hemnyckel", "clear_slot",
                    {"slot": int(row["slot"]), "entry_id": entry_id},
                )
                if ok:
                    cleared.append((door.id, int(row["slot"])))
                else:
                    failed.append(door.id)
        return cleared, failed

    # -- editing a guest: the person, and the codes on every lock -------------
    async def guest_kind(self, door_id: str, slot: int) -> str | None:
        """The integration's kind for a guest slot, read live, or None.

        ``list_guests`` is the integration's own view of what the lock holds
        ("recurring" or "simple"); using it instead of a remembered copy means
        an edit does what is true now. None (an unreachable lock, an older
        integration) is treated as "cannot be changed in place".
        """
        try:
            entry_id = await self.slot_entry_id(door_id)
        except HTTPException:
            return None
        ok, response = await self.ha.call_service_result(
            "hemnyckel", "list_guests", {"entry_id": entry_id}
        )
        if not ok:
            return None
        for row in _guest_rows(response, entry_id):
            try:
                if int(row.get("slot", -1)) == int(slot):
                    return str(row.get("kind") or "") or None
            except (TypeError, ValueError):
                continue
        return None

    async def update_lock_guest(self, door_id: str, slot: int, name: str,
                                days: list[int], from_time: str | None,
                                to_time: str | None) -> bool:
        """Change a recurring guest's name and window in place - the code lives."""
        try:
            entry_id = await self.slot_entry_id(door_id)
        except HTTPException:
            return False
        data: dict[str, Any] = {"slot": int(slot), "name": name, "entry_id": entry_id}
        if days:
            data["schedule"] = [_schedule_window(days, from_time, to_time)]
        ok, _response = await self.ha.call_service_result("hemnyckel", "update_guest", data)
        if not ok:
            _LOGGER.warning("edit: %s could not be updated on door %s", name, door_id)
        return ok

    async def revoke_lock_guest(self, door_id: str, slot: int) -> bool:
        """Clear one guest code on one door, best-effort."""
        try:
            entry_id = await self.slot_entry_id(door_id)
        except HTTPException:
            _LOGGER.warning("edit: no slot table for door %s", door_id)
            return False
        ok = await self.ha.call_service(
            "hemnyckel", "revoke_guest_code",
            {"slot": int(slot), "entry_id": entry_id},
        )
        if not ok:
            _LOGGER.warning("edit: door %s slot %s not reached", door_id, slot)
        return ok

    def _code_row(self, door_id: str, created: dict[str, Any]) -> dict[str, Any]:
        door = self.cfg.door(door_id)
        return {
            "door": door_id,
            "door_name": door.name if door is not None else door_id,
            "slot": int(created["slot"]),
            "code": str(created["code"]),
            "until": created.get("until"),
        }

    async def edit_guest_life(self, person: str, *, name: str, doors: list[str],
                              days: list[int], from_time: str | None,
                              to_time: str | None, expires: float) -> dict[str, Any]:
        """A guest's whole life, moved as one: the relay's rows and every lock.

        The person is the unit - the same way ``set_role_for_person`` moves a
        role - so every device row gets the new doors, weekdays, window and end
        date, and the codes are reconciled per door. A recurring guest whose end
        date did not change is updated in place, so the code the guest already
        knows keeps working; anything else (a door added or removed, a simple
        guest turned recurring or back, an end date that moved) is revoked and
        recreated, because the integration cannot change that in place. A fresh
        code is returned once, exactly like an invitation's.
        """
        group = next((g for g in self.store.directory() if g.get("name") == person), None)
        if group is None:
            raise HTTPException(404, "unknown person")
        old_doors = sorted(str(d) for d in (group.get("doors") or []))
        old_days = sorted(int(d) for d in (group.get("days") or []))
        old_from = group.get("from_time")
        old_to = group.get("to_time")
        old_expires = group.get("expires")

        # Every code this person holds: the invitations that created them, and
        # the person-level registry an earlier edit wrote.
        existing: dict[str, int] = {}
        for device in self.store.devices():
            if str(device["person"] or "") != person:
                continue
            invite = self.store.invite_for_device(device["id"])
            if invite is not None:
                existing.update(_json_map(invite["slots"]))
        existing.update(self.store.guest_slots(person))
        for invite in self.store.invites_for_person(person):
            existing.update(_json_map(invite["slots"]))

        schedule_changed = days != old_days or (
            bool(days) and (from_time, to_time) != (old_from, old_to)
        )
        until_changed = (
            old_expires is None or abs(float(expires) - float(old_expires)) > 0.5
        )
        desired = set(doors)

        new_slots: dict[str, int] = {}
        codes: list[dict[str, Any]] = []
        failed: list[str] = []

        # Does any desired door need a new code? A door whose code can be kept
        # (same kind, same end date) is updated in place. But the guest has ONE
        # code, so the moment one door must be rewritten every desired door is
        # rewritten with the same digits - otherwise the household drifts back
        # into a different code per door.
        rewrite: set[str] = set()
        for door_id in desired:
            if self.cfg.door(door_id) is None:
                continue
            slot = existing.get(door_id)
            if slot is None:
                rewrite.add(door_id)
                continue
            target_kind = "recurring" if days else "simple"
            kind = await self.guest_kind(door_id, slot)
            if until_changed or kind != target_kind:
                rewrite.add(door_id)
        shared_code = _guest_code() if rewrite else None
        if rewrite:
            rewrite = {door_id for door_id in desired if self.cfg.door(door_id) is not None}

        for door_id in dict.fromkeys([*existing, *doors]):
            if self.cfg.door(door_id) is None:
                continue  # a door that is no longer configured
            slot = existing.get(door_id)
            if door_id not in desired:
                # A code we cannot clear stays on the lock; keep knowing about it
                # so a later revocation (or expiry) can try again, and say so.
                if slot is not None and not await self.revoke_lock_guest(door_id, slot):
                    new_slots[door_id] = slot
                    failed.append(door_id)
                continue
            if slot is not None and door_id not in rewrite:
                if await self.update_lock_guest(door_id, slot, name, days,
                                                from_time, to_time):
                    new_slots[door_id] = slot
                    continue
                # The in-place update failed. Rotating everyone now would mean
                # rewriting doors already handled, so the honest answer is that
                # this door did not move; the old code is still the guest's.
                new_slots[door_id] = slot
                failed.append(door_id)
                continue
            # The code has to change but the old one must go first: if it will
            # not clear, keep it and say so rather than leaving two codes.
            if slot is not None and not await self.revoke_lock_guest(door_id, slot):
                new_slots[door_id] = slot
                failed.append(door_id)
                continue
            created = await self.create_lock_guest(
                door_id, name, days, from_time, to_time, expires,
                code=shared_code,
            )
            if created is None:
                failed.append(door_id)
                continue
            new_slots[door_id] = int(created["slot"])
            codes.append(self._code_row(door_id, created))

        changed: list[str] = []
        if name != person:
            changed.append("name")
        if doors != old_doors:
            changed.append("doors")
        if days != old_days:
            changed.append("days")
        elif schedule_changed:
            changed.append("window")
        if until_changed:
            changed.append("expires")

        self.store.set_guest_fields_for_person(
            person, doors, days, from_time, to_time, expires
        )
        self.store.set_guest_slots(person, new_slots)
        if name != person:
            self.store.rename_person(person, name)
            self.store.rename_guest_slots(person, name)
            self.mqtt.refresh(person)  # withdraw the old slug
        self.mqtt.refresh(name)
        return {
            "ok": True,
            "person": name,
            "doors": doors,
            "days": days,
            "from_time": from_time,
            "to_time": to_time,
            "expires_at": expires,
            "guest_codes": codes,
            "failed": failed,
            "changed": changed,
        }


_HLS_URI_ATTR = re.compile(r'URI="([^"]+)"')


def _rewrite_playlist(text: str, token: str, absolute_prefix: str = "") -> str:
    """Give every URI in an HLS playlist the device token.

    AVPlayer fetches the playlist without our bearer header, so the token has to
    ride in the URLs. Home Assistant writes them relative to the playlist — which
    is exactly the path our proxy mirrors — so a suffix is all it takes.
    ``absolute_prefix`` sends an absolute ``/api/...`` URI back through that same
    mirror, for servers (go2rtc) that write their paths from the root.
    """
    def with_token(uri: str) -> str:
        if absolute_prefix and uri.startswith("/api/"):
            uri = absolute_prefix + uri.removeprefix("/api/")
        separator = "&" if "?" in uri else "?"
        return f"{uri}{separator}token={token}"

    text = _HLS_URI_ATTR.sub(lambda m: f'URI="{with_token(m.group(1))}"', text)
    lines = [with_token(line) if line and not line.startswith("#") else line
             for line in text.splitlines()]
    return "\n".join(lines) + "\n"


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()
    state = State(cfg)
    camera_sessions: dict[str, str] = {}

    async def require_device(authorization: str = Header(default="")) -> dict:
        token = authorization.removeprefix("Bearer ").strip()
        device = state.store.device(token) if token else None
        if device is None:
            raise HTTPException(401, "invalid device token")
        found = dict(device)
        if _guest_expired(found):
            person = state.queue_invite_revocations(found["id"])
            if person:
                await state.retry_guest_revocations(person)
            raise HTTPException(403, "guest access has expired")
        return found

    async def require_owner(device: dict = Depends(require_device)) -> dict:
        if device.get("role") != "owner":
            raise HTTPException(403, "owner only")
        return device

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logging.basicConfig(level=logging.INFO)
        _LOGGER.info("Pairing code: %s (expires in 10 min)", state.pair_code)
        await state.apns.start()
        await state.mqtt.start()
        task = asyncio.create_task(state.ha.run())
        energy_task = asyncio.create_task(state.run_energy()) if cfg.energy_enabled else None
        machine_task = asyncio.create_task(state.machine_lab.run()) if state.machine_lab.enabled else None
        waste_task = asyncio.create_task(state.run_waste())
        alert_task = asyncio.create_task(state.run_open_alerts())
        revoke_task = asyncio.create_task(state.run_guest_revocations())
        yield
        for arrival in state._garage_arrivals.values():
            arrival.cancel()
        await asyncio.gather(*state._garage_arrivals.values(), return_exceptions=True)
        revoke_task.cancel()
        await asyncio.gather(revoke_task, return_exceptions=True)
        task.cancel()
        if energy_task is not None:
            energy_task.cancel()
        if machine_task is not None:
            machine_task.cancel()
            await asyncio.gather(machine_task, return_exceptions=True)
        waste_task.cancel()
        alert_task.cancel()
        state.cancel_live_ends()
        await state.warmer.stop()
        await state.mqtt.stop()
        await state.apns.stop()

    app = FastAPI(title="Hemnyckel relay", version=__version__, lifespan=lifespan)
    # Expose the runtime state for tests and debugging (app.state.hmk).
    app.state.hmk = state
    # The API lives under /api (as the app and docs expect); /health stays at the
    # root so the add-on and proxies can probe it directly.
    api = APIRouter(prefix="/api")

    async def machine_member(device: dict = Depends(require_device)) -> dict:
        if device.get("role") not in ("owner", "user"):
            raise HTTPException(403, "Household members only")
        if not state.machine_lab.enabled:
            raise HTTPException(404, "Machine lab not enabled")
        return device

    def known_machine(identifier: uuid.UUID) -> dict:
        run = state.store.machine_run(identifier.hex)
        if not run or run["hidden"]:
            raise HTTPException(404, "Machine run not found")
        return run

    @api.get("/energy/machines")
    async def machine_overview(response: Response, device: dict = Depends(machine_member)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return await state.machine_lab.overview(device["id"], time.time())

    @api.post("/energy/machines")
    async def mark_machine(mark: MachineMark, _: dict = Depends(machine_member)) -> dict:
        now = time.time()
        appliance = state.machine_lab.catalog().get(mark.machine)
        if appliance is None or appliance.archived or not now - 7 * 86400 <= mark.start <= now + 60:
            raise HTTPException(422, "Unknown machine or start outside the last week")
        result = state.machine_lab.mark(mark.id.hex, appliance, min(now, mark.start), now)
        return {"ok": True, "id": result["id"]}

    @api.put("/energy/machines/auto")
    async def machine_auto(payload: MachineToggle, device: dict = Depends(machine_member)) -> dict:
        if device.get("role") != "owner":
            raise HTTPException(403, "Owner only")
        if payload.enabled and not state.machine_lab.auto_available:
            raise HTTPException(409, "Dishwasher power meter not configured")
        state.machine_lab.set_auto(payload.enabled, time.time())
        return {"ok": True}

    @api.put("/energy/machines/alert")
    async def machine_alert(payload: MachineToggle, device: dict = Depends(machine_member)) -> dict:
        state.machine_lab.set_alert(device["id"], payload.enabled)
        return {"ok": True}

    @api.put("/energy/machines/ev-auto")
    async def machine_ev_auto(payload: MachineToggle, device: dict = Depends(machine_member)) -> dict:
        if device.get("role") != "owner":
            raise HTTPException(403, "Owner only")
        if payload.enabled and not state.machine_lab.ev_auto_available:
            raise HTTPException(409, "Wall Connector telemetry not configured")
        state.machine_lab.set_ev_auto(payload.enabled, time.time())
        return {"ok": True}

    @api.put("/energy/machines/catalog/{identifier}")
    async def save_machine_entry(
        identifier: str, entry: MachineEntry, device: dict = Depends(machine_member),
    ) -> dict:
        if device.get("role") != "owner":
            raise HTTPException(403, "Owner only")
        catalog = state.machine_lab.catalog()
        existing = catalog.get(identifier)
        if not existing and not re.fullmatch(r"custom_[a-f0-9]{32}", identifier):
            raise HTTPException(422, "Invalid machine id")
        if not existing and len(catalog) >= MAX_MACHINES:
            raise HTTPException(409, "Machine list is full")
        title = " ".join(entry.title.split())
        if not title or any(not char.isprintable() for char in title):
            raise HTTPException(422, "Invalid machine name")
        if any(
            identifier != item.id and title.casefold() == item.title.casefold() for item in catalog.values()
        ):
            raise HTTPException(409, "Machine name is already in use")
        phases = entry.connected_phases
        if "connected_phases" not in entry.model_fields_set and not entry.portable and existing:
            # Äldre appbyggen kan redigera maskinen utan att skriva över fasvalet.
            connected_phases = existing.connected_phases
        else:
            connected_phases = tuple(sorted(phases)) if phases is not None else None
        if phases is not None and (
            entry.portable or len(set(phases)) != len(phases) or any(p not in (0, 1, 2) for p in phases)
            or entry.phase_count not in (None, len(phases))
        ):
            raise HTTPException(422, "Invalid connected phases")
        phase_count = len(connected_phases) if connected_phases else entry.phase_count
        state.machine_lab.save_appliance(Appliance(
            id=identifier, title=title, symbol=existing.symbol if existing else "bolt",
            minutes=entry.minutes, phase_count=phase_count,
            portable=entry.portable, archived=entry.archived, connected_phases=connected_phases,
        ), time.time())
        return {"ok": True}

    @api.put("/energy/machines/{identifier}")
    async def revise_machine(identifier: uuid.UUID, edit: MachineRevision,
                             _: dict = Depends(machine_member)) -> dict:
        run = known_machine(identifier)
        now = time.time()
        if run["source"] == "auto":
            raise HTTPException(409, "A detected run cannot be edited")
        appliance = state.machine_lab.catalog().get(edit.machine)
        if (appliance is None or (appliance.archived and edit.machine != run["machine"])
                or not now - 7 * 86400 <= edit.start <= now + 60
                or not 1 <= edit.end - edit.start <= MAX_WINDOW_MINUTES * 60):
            raise HTTPException(422, "Invalid machine or time window")
        state.store.revise_machine(run["id"], edit.machine, min(now, edit.start), edit.end, now)
        return {"ok": True}

    @api.delete("/energy/machines/{identifier}")
    async def remove_machine(identifier: uuid.UUID, _: dict = Depends(machine_member)) -> dict:
        run = state.store.machine_run(identifier.hex)
        if run and not run["hidden"]:
            state.store.hide_machine(run["id"])
        return {"ok": True}

    @api.get("/health")
    async def health() -> dict[str, Any]:
        return state.health()

    @api.post("/pair")
    async def pair(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        client = request.client.host if request.client else "unknown"
        if not state.pairing_allowed(client):
            raise HTTPException(429, "too many pairing attempts; try again shortly")
        code = str(payload.get("code", "")).upper()
        if not code:
            raise HTTPException(401, "invalid or expired code")

        # An invitation, created by the owner, carries the guest's name, doors
        # and window — it is what the guest redeems.
        invite = state.store.invite(code)
        if invite is not None and not invite["used_by"] and time.time() <= invite["expires"]:
            device_id = uuid.uuid4().hex
            role = str(invite["role"] or "guest")
            invited_name = str(invite["name"] or "").strip()
            state.store.add_invited(
                device_id,
                # The phone names itself; the invitation names the person.
                str(payload.get("name") or invited_name or "Enhet"),
                role,
                [str(d) for d in _json_list(invite["doors"])],
                [int(d) for d in _json_list(invite["days"]) if str(d).isdigit()],
                invite["from_time"],
                invite["to_time"],
                # A family member is permanent; the code's expiry is not theirs.
                None if role == "user" else float(invite["expires"]),
                person=invited_name or None,
            )
            state.store.use_invite(code, device_id)
            if invited_name:
                state.mqtt.refresh(invited_name)
            _LOGGER.info("%s '%s' paired", role, invited_name or payload.get("name"))
            return {"device_token": device_id, "relay_id": "hemnyckel"}

        if code != state.pair_code or time.time() > state.pair_expires:
            raise HTTPException(401, "invalid or expired code")
        device_id = uuid.uuid4().hex
        # The first device to pair owns the install; everyone after is a user.
        role = "owner" if not state.store.devices() else "user"
        state.store.add_device(device_id, str(payload.get("name") or "Enhet"), role)
        # Rotate, and say so, so the log always shows the current code.
        state.new_pair_code()
        _LOGGER.info("Pairing code: %s (expires in 10 min)", state.pair_code)
        return {"device_token": device_id, "relay_id": "hemnyckel"}

    @api.post("/register")
    async def register(payload: dict[str, Any], device: dict = Depends(require_device)) -> dict[str, Any]:
        person = str(payload.get("person") or "").strip() or None
        if (person and person != device.get("person") and device.get("role") != "owner"
                and (device.get("role") == "guest" or state.store.person_by_name(person) is not None)):
            # Befintliga identiteter ansluts med en namngiven ägarinbjudan.
            # Telefonens visningsnamn ger aldrig tillgång till någon annans port.
            person = None
        state.store.set_apns(
            device["id"],
            str(payload.get("apns_token") or ""),
            person,
            payload.get("prefs") or {},
            normalize_env(payload.get("apns_env") or cfg.apns_env),
        )
        # The phone identifies itself; nobody types its model.
        info = payload.get("device") or {}
        state.store.set_device_info(
            device["id"],
            str(info.get("model") or "") or None,
            str(info.get("os") or "") or None,
        )
        # A re-paired phone replaces its older row rather than adding one.
        state.store.replace_duplicates(device["id"])
        person = state.store.device(device["id"])["person"]
        if person:
            state.mqtt.refresh(str(person))
        return {"ok": True}

    @api.post("/proximity/unlock")
    async def proximity_unlock(
        payload: dict[str, Any], device: dict = Depends(require_device)
    ) -> dict[str, Any]:
        return await state.proximity_unlock(payload, device)

    @api.put("/device/key")
    async def put_device_key(
        payload: dict[str, Any], device: dict = Depends(require_device)
    ) -> dict[str, Any]:
        """Bind this phone's signing key to the device its token belongs to."""
        pubkey = str(payload.get("pubkey") or "").lower()
        if len(pubkey) != 130 or not pubkey.startswith("04"):
            raise HTTPException(400, "bad pubkey")
        state.store.set_device_key(str(device["id"]), pubkey)
        return {"ok": True}

    @api.post("/rssi")
    async def report_rssi(
        payload: dict[str, Any], device: dict = Depends(require_device)
    ) -> dict[str, Any]:
        """A phone's walking samples: for choosing a signal threshold."""
        samples: list[tuple[int, float]] = []
        for item in (payload.get("samples") or [])[:500]:
            try:
                samples.append((int(item["rssi"]), float(item["ts"])))
            except (KeyError, TypeError, ValueError):
                continue
        stored = state.store.add_rssi(
            str(device["id"]), str(payload.get("node") or "") or None, samples
        )
        state.store.prune_rssi(time.time() - 7 * 24 * 3600)
        return {"ok": True, "stored": stored}

    @api.get("/nodes")
    async def list_nodes(device: dict = Depends(require_device)) -> dict[str, Any]:
        if device.get("role") == "guest":
            return {"nodes": []}
        return {"nodes": [dict(row) for row in state.store.nodes()]}

    @api.put("/nodes/{door}")
    async def put_node(
        door: str, payload: dict[str, Any], device: dict = Depends(require_owner)
    ) -> dict[str, Any]:
        """Register a door node. The door id is derived, never sent by hand."""
        target = cfg.door(door)
        if target is None or not target.lock_entity:
            raise HTTPException(400, proximity.UNKNOWN_DOOR)
        pubkey = str(payload.get("pubkey") or "").lower()
        if len(pubkey) != 130 or not pubkey.startswith("04"):
            raise HTTPException(400, "bad pubkey")
        door_id = proximity.door_id_for(target.lock_entity).hex()
        state.store.upsert_node(
            door_id,
            str(payload.get("name") or target.id),
            pubkey,
            enabled=bool(payload.get("enabled", True)),
        )
        return {"ok": True, "door_id": door_id, "door": target.id}

    @api.get("/events")
    async def events(device: dict = Depends(require_device), since: float | None = None,
                     before: float | None = None, door: str | None = None,
                     person: str | None = None, limit: int = EVENTS_MAX) -> dict[str, Any]:
        # A guest sees no history at all.
        if device.get("role") == "guest":
            return {"events": []}
        excluded = tuple(d.id for d in cfg.doors
                         if d.is_garage and not state.can_access_door(device, d))
        rows = state.store.events(
            since=since, before=before, door=door, person=person, limit=limit,
            exclude_doors=excluded,
        )
        return {"events": [state.describe_event(row) for row in rows]}

    @api.get("/state")
    async def door_states(device: dict = Depends(require_device)) -> dict[str, Any]:
        doors = [await state.door_state(d) for d in cfg.doors if state.can_access_door(device, d)]
        role = device.get("role", "user")
        presence: dict[str, Any] = {}
        schedule = None
        if role == "guest":
            # Gäster ser aldrig vilka som är hemma.
            schedule = {
                "days": [int(d) for d in _json_list(device.get("days")) if str(d).isdigit()],
                "from": device.get("from_time"),
                "to": device.get("to_time"),
                "until": device.get("expires"),
            }
        else:
            presence = state.store.presence()
        home = state.store.setting("home")
        return {
            "doors": doors,
            "presence": presence,
            # The caller's role, so the app can show only what it may.
            "role": role,
            "device_id": device["id"],
            "person": device.get("person"),
            # Everyone the relay knows, so the app's people pickers stay in sync.
            "people": [] if role == "guest" else state.store.persons(),
            "expires": device.get("expires"),
            "schedule": schedule,
            "home": json.loads(home) if home else None,
            # The journal's ingest truth, so the app can tell "no events" from
            # "the read path is behind" the same way /health can.
            "last_event_at": state.store.last_event_at(),
            "relay": {"online": True, "apns": state.apns.live},
            # Whether the house has turned proximity unlock on. The app only
            # runs its approach monitor when it is true.
            "proximity": cfg.proximity_enabled,
        }

    # -- energy: the cheapest hours (opt-in module) -------------------------
    @api.get("/energy")
    async def energy_plan(device: dict = Depends(require_device)) -> dict[str, Any]:
        """Today's curve and the cheapest window, plus the next one ahead.

        The plan the pulse already computed is served as-is; a device that
        arrives before the first tick gets one computed on the spot. ``enabled``
        tells the app whether the module is on at all.
        """
        if not cfg.energy_enabled:
            return {"enabled": False, "available": False}
        plan = state._energy_plan or await state.compute_energy_plan()
        state._energy_plan = plan
        if plan is None:
            return {"enabled": True, "available": False}
        return {"enabled": True, **plan}

    @api.get("/energy/phases")
    async def phase_currents(response: Response, device: dict = Depends(require_device)) -> dict[str, Any]:
        if device.get("role") == "guest":
            raise HTTPException(403, "Household members only")
        response.headers["Cache-Control"] = "no-store"
        return await state.phase_meter.live()

    @api.get("/energy/phases/history")
    async def phase_history(window: PhaseWindow, response: Response,
                            device: dict = Depends(require_device)) -> dict[str, Any]:
        if device.get("role") == "guest":
            raise HTTPException(403, "Household members only")
        if not cfg.phase_meter_configured:
            raise HTTPException(404, "Phase meter not configured")
        history = await state.phase_meter.history(window)
        if history is None:
            raise HTTPException(503, "Phase history unavailable")
        response.headers["Cache-Control"] = "no-store"
        return history

    @api.post("/energy/window")
    async def set_energy_window(payload: dict[str, Any],
                                _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Set the household's cheap-window length (owner only).

        The length is a household fact, not a per-phone one, so it lives in the
        relay and the scheduler, the briefing and every phone all read the same
        number. The next tick recomputes the plan with it.
        """
        try:
            minutes = int(payload["minutes"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "minutes is required") from None
        minutes = max(_ENERGY_WINDOW_MIN, min(minutes, _ENERGY_WINDOW_MAX))
        state.store.set_setting(_ENERGY_WINDOW_KEY, str(minutes))
        state._energy_plan = None  # recompute with the new length
        return {"ok": True, "minutes": minutes}

    @api.get("/waste")
    async def waste_days(device: dict = Depends(require_device)) -> dict[str, Any]:
        """What is collected today and tomorrow, and when the next one comes.

        The schedule is the household's, so every phone reads the same answer -
        and ``enabled`` tells the app whether anything is set up at all.
        """
        return waste.snapshot(
            state.waste_schedules(), time.time(), state.waste_deadline(),
            state.waste_evening(), state.waste_lead_minutes(),
        )

    @api.post("/waste/settings")
    async def set_waste_settings(payload: dict[str, Any],
                                 _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Set the household's collection days and the deadline (owner only).

        The schedule belongs to the house, not to a phone: the reminders and the
        Live Activity must fire while every phone is asleep, so the relay holds
        it and the app only edits it. A malformed row is dropped rather than
        rejected - a typo on one line must not cost the others their reminders.
        """
        schedules = waste.parse_schedules(
            payload.get("schedules", waste.schedules_to_json(state.waste_schedules()))
        )
        deadline = waste.clean_deadline(payload.get("deadline", state.waste_deadline()))
        evening = waste.clean_evening(payload.get("evening", state.waste_evening()))
        lead = waste.clamp_lead(payload.get("lead_minutes", state.waste_lead_minutes()))
        state.store.set_setting(
            _WASTE_SCHEDULES_KEY, json.dumps(waste.schedules_to_json(schedules))
        )
        state.store.set_setting(_WASTE_DEADLINE_KEY, deadline)
        state.store.set_setting(_WASTE_EVENING_KEY, evening)
        state.store.set_setting(_WASTE_LEAD_KEY, str(lead))
        return {"ok": True, **waste.snapshot(
            schedules, time.time(), deadline, evening, lead
        )}

    # -- people (owner only) -------------------------------------------------
    @api.post("/presence")
    async def report_presence(payload: dict[str, Any],
                              device: dict = Depends(require_device)) -> dict[str, Any]:
        """A phone reports whether it is at home (from the home geofence)."""
        value = str(payload.get("state") or "")
        if value not in ("home", "away"):
            raise HTTPException(400, "state must be home or away")
        person = device.get("person")
        if device.get("role") == "guest" or not person:
            return {"ok": True, "ignored": "no person"}
        state.store.set_presence(str(person), value)
        return {"ok": True}

    @api.post("/settings/home")
    async def set_home(payload: dict[str, Any],
                       _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Where home is, for the phones' geofence (owner only)."""
        try:
            lat = float(payload["lat"])
            lon = float(payload["lon"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "lat and lon are required") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise HTTPException(400, "lat or lon out of range")
        radius = max(100, min(int(payload.get("radius") or 150), 1000))
        state.store.set_setting(
            "home", json.dumps({"lat": lat, "lon": lon, "radius": radius})
        )
        _LOGGER.info("Home set to %.5f, %.5f (r=%d m)", lat, lon, radius)
        return {"ok": True, "radius": radius}

    @api.post("/pair-code")
    async def create_pair_code(_: dict = Depends(require_owner)) -> dict[str, Any]:
        """Mint a fresh pairing code (owner only), for inviting another device."""
        code = state.new_pair_code()
        _LOGGER.info("Pairing code: %s (expires in 10 min)", code)
        return {"code": code, "expires_in": _PAIR_TTL}

    # -- people and their icons ---------------------------------------------
    def person_or_404(ref: str) -> Any:
        """Resolve a person by opaque id, or by name for compatibility."""
        person = state.store.person(ref)
        if person is None:
            raise HTTPException(404, "unknown person")
        return person

    def may_edit_avatar(device: dict, person: Any) -> bool:
        """A device may change its own person's icon; an owner, anyone's."""
        if device.get("role") == "owner":
            return True
        return bool(device.get("person")) and str(device["person"]) == str(person["name"])

    def avatar_body(person: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "id": person["id"],
            "name": person["name"],
            "avatar": state.store.avatar_descriptor(person),
        }

    @api.get("/people")
    async def list_people(device: dict = Depends(require_device)) -> dict[str, Any]:
        """People with their devices and icons — the Personer screen.

        Any paired device may read the icons; a guest still sees no family, the
        same way ``/state`` shows them none. The full row (devices included) is
        for an owner; everyone else gets just the identity and the icon.
        """
        if device.get("role") == "guest":
            return {"people": []}
        people = state.store.directory()
        known = {str(person.get("name") or "") for person in people}
        for access in await state.access_people():
            if access["name"] in known:
                continue
            identity = state.store.person_by_name(access["name"])
            if identity is None:
                # A person found on a lock gets an identity the first time the
                # list is read, so an icon can be set before any invitation.
                state.store.ensure_person(access["name"])
                identity = state.store.person_by_name(access["name"])
            people.append({
                "name": access["name"],
                "role": "user",
                "doors": access["doors"],
                "days": None,
                "from_time": None,
                "to_time": None,
                "expires": None,
                "devices": [],
                # Access without the app: a named fingerprint/PIN/RFID slot.
                "access_only": True,
                "credentials": access["credentials"],
                "id": identity["id"] if identity is not None else None,
                "avatar": state.store.avatar_descriptor(identity),
            })
        people.sort(key=lambda person: (not person.get("name"), person.get("name") or ""))
        if device.get("role") != "owner":
            people = [
                {"id": p["id"], "name": p["name"], "role": p["role"], "avatar": p["avatar"]}
                for p in people
            ]
        else:
            for entry in people:
                grants = state.store.garage_doors(entry["name"])
                entry["garage_doors"] = [d.id for d in cfg.doors
                                         if d.is_garage and (entry["role"] == "owner" or d.id in grants)]
        return {"people": people}

    @api.put("/people/{person}/garage/{door_id}")
    async def set_person_garage_access(person: str, door_id: str, payload: dict[str, Any],
                                       _: dict = Depends(require_owner)) -> dict[str, Any]:
        identity = person_or_404(person)
        door = cfg.door(door_id)
        if door is None or not door.is_garage:
            raise HTTPException(404, "unknown garage")
        allowed = payload.get("allowed")
        if not isinstance(allowed, bool):
            raise HTTPException(400, "allowed must be a boolean")
        name = str(identity["name"])
        if state.store.owner_devices(name):
            raise HTTPException(409, "an owner always has garage access")
        state.store.set_garage_access(name, door.id, allowed)
        if not allowed:
            await state.end_revoked_garage_activities(door)
        return {"ok": True}

    @api.get("/people/{person}/avatar")
    async def get_person_avatar(person: str, request: Request,
                                _: dict = Depends(require_device)) -> Response:
        """A person's photo, with the avatar version as its entity tag.

        Only a photo has bytes; a monogram or a symbol is drawn by the client,
        so anything but a photo is a 404. ``If-None-Match`` is honoured, so a
        client that already has this version gets a 304 and no body.
        """
        row = person_or_404(person)
        if str(row["avatar_kind"]) != "photo":
            raise HTTPException(404, "this person has no photo")
        try:
            with open(state.store.avatar_file(row), "rb") as fh:
                data = fh.read()
        except OSError:
            raise HTTPException(404, "this person has no photo") from None
        version = int(row["avatar_version"])
        etag = avatar.avatar_etag(version)
        if avatar.matches_etag(request.headers.get("if-none-match"), version):
            return Response(status_code=304, headers={"ETag": etag})
        return Response(content=data, media_type="image/jpeg",
                        headers={"ETag": etag, "Cache-Control": "no-cache"})

    @api.put("/people/{person}/avatar")
    async def set_person_avatar(person: str, payload: dict[str, Any],
                                device: dict = Depends(require_device)) -> dict[str, Any]:
        """Choose a monogram or a symbol (a photo has its own upload call)."""
        row = person_or_404(person)
        if not may_edit_avatar(device, row):
            raise HTTPException(403, "you may only change your own icon")
        kind = str(payload.get("kind") or "")
        name = str(row["name"])
        if kind == "monogram":
            state.store.set_avatar(name, kind="monogram")
        elif kind == "symbol":
            symbol = payload.get("symbol")
            if not avatar.valid_symbol(symbol):
                raise HTTPException(400, "unknown symbol")
            try:
                color = avatar.normalize_color(payload.get("color"))
            except ValueError as err:
                raise HTTPException(400, str(err)) from None
            state.store.set_avatar(name, kind="symbol", symbol=str(symbol), color=color)
        elif kind == "photo":
            raise HTTPException(400, "upload a photo with POST .../avatar/photo")
        else:
            raise HTTPException(400, "kind must be monogram, symbol or photo")
        state.mqtt.refresh(name)
        return avatar_body(state.store.person_by_name(name))

    @api.post("/people/{person}/avatar/photo")
    async def set_person_avatar_photo(person: str, request: Request,
                                      device: dict = Depends(require_device)) -> dict[str, Any]:
        """Store a person's JPEG photo (never larger than 512 KB)."""
        row = person_or_404(person)
        if not may_edit_avatar(device, row):
            raise HTTPException(403, "you may only change your own icon")
        data = await request.body()
        if len(data) > avatar.MAX_PHOTO_BYTES:
            raise HTTPException(413, "the photo is larger than 512 KB")
        if not avatar.is_jpeg(data):
            raise HTTPException(415, "the photo must be a JPEG")
        name = str(row["name"])
        state.store.set_avatar_photo(name, data)
        state.mqtt.refresh(name)
        return avatar_body(state.store.person_by_name(name))

    @api.delete("/people/{person}/avatar")
    async def clear_person_avatar(person: str,
                                  device: dict = Depends(require_device)) -> dict[str, Any]:
        """Back to the monogram, and delete the photo."""
        row = person_or_404(person)
        if not may_edit_avatar(device, row):
            raise HTTPException(403, "you may only change your own icon")
        name = str(row["name"])
        state.store.clear_avatar(name)
        state.mqtt.refresh(name)
        return avatar_body(state.store.person_by_name(name))

    @api.post("/people/{person}/role")
    async def set_person_role(person: str, payload: dict[str, Any],
                              _: dict = Depends(require_owner)) -> dict[str, Any]:
        role = str(payload.get("role") or "").lower()
        if role not in _ROLES:
            raise HTTPException(400, f"role must be one of {sorted(_ROLES)}")
        if not state.store.person_exists(person):
            raise HTTPException(404, "unknown person")
        if role != "owner" and state.store.owner_devices() - state.store.owner_devices(person) < 1:
            raise HTTPException(409, "the last owner cannot be demoted")
        state.store.set_role_for_person(person, role)
        state.mqtt.refresh(person)
        return {"ok": True}

    @api.post("/people/{person}/guest")
    async def edit_person_guest(person: str, payload: dict[str, Any],
                                _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Edit a guest's life: name, doors, weekdays, window and end date.

        Owner only. A person is the unit and the lock codes follow, so the
        guest the app edits and the code on the lock stay the same person. A
        code that can be changed in place is; otherwise it is revoked and
        recreated with the new window and returned once.
        """
        group = next((g for g in state.store.directory() if g.get("name") == person), None)
        if group is None:
            raise HTTPException(404, "unknown person")
        if group.get("role") != "guest":
            raise HTTPException(409, "only a guest has a guest life to edit")
        name = str(payload.get("name") or "").strip() or person
        if name != person and state.store.person_exists(name):
            raise HTTPException(409, "a person with that name already exists")
        selected = {str(d) for d in (payload.get("doors") or [])}
        doors = sorted(d.id for d in cfg.doors if d.lock_entity and d.id in selected)
        if not doors and not state.store.garage_doors(person):
            raise HTTPException(400, "choose at least one door")
        days = sorted({int(d) for d in (payload.get("days") or [])
                       if str(d).isdigit() and 1 <= int(d) <= 7})
        from_time = str(payload.get("from_time") or "") or None
        to_time = str(payload.get("to_time") or "") or None
        if bool(from_time) != bool(to_time):
            raise HTTPException(400, "give both a start and an end time, or neither")
        if (from_time and _parse_hhmm(from_time) is None) or \
                (to_time and _parse_hhmm(to_time) is None):
            raise HTTPException(400, "times must be HH:MM")
        try:
            expires = float(payload["expires_at"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "expires_at is required") from None
        now = time.time()
        if not now < expires <= now + _MAX_ACCESS_SECONDS:
            raise HTTPException(400, "expires_at must be within the next five years")
        return await state.edit_guest_life(
            person, name=name, doors=doors, days=days,
            from_time=from_time, to_time=to_time, expires=expires,
        )

    @api.delete("/people/{person}")
    async def delete_person(person: str,
                            _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Remove a guest who has no phone of their own.

        The lock codes are cleared first. If a door cannot be reached the guest
        stays: a forgotten guest with a live code is worse than a visible one.
        A guest who has a device is removed from that device's own screen.
        """
        group = next(
            (g for g in state.store.directory() if g.get("name") == person), None
        )
        if group is None:
            access = next(
                (a for a in await state.access_people() if a["name"] == person),
                None,
            )
            if access is None:
                raise HTTPException(404, "unknown person")
            group = {
                "name": person, "role": "user", "doors": access["doors"],
                "days": None, "from_time": None, "to_time": None,
                "expires": None, "devices": [],
            }
        if group.get("devices"):
            raise HTTPException(409, "remove the person's device instead")
        # Clear the whole slot first (PIN, fingerprint, RFID), so a template
        # cannot resurrect the person as an unnamed row; then clear any code
        # the relay knew about but the slot table no longer names.
        cleared, failed = await state.clear_person_slots(person)
        if failed:
            raise HTTPException(
                502, f"a slot could not be cleared on {', '.join(failed)}"
            )
        failed = await state.revoke_person_codes(person, skip=set(cleared))
        if failed:
            raise HTTPException(
                502, f"the code could not be cleared on {', '.join(failed)}"
            )
        state.store.remove_guest(person)
        _LOGGER.info("Person %s removed", person)
        return {"ok": True, "person": person}

    @api.get("/devices")
    async def list_devices(_: dict = Depends(require_owner)) -> dict[str, Any]:
        return {
            "devices": [
                {
                    "id": d["id"],
                    "name": d["name"],
                    "person": d["person"],
                    "role": d["role"],
                    "doors": _json_list(d["doors"]) or None,
                    "days": _json_list(d["days"]) or None,
                    "from_time": d["from_time"],
                    "to_time": d["to_time"],
                    "device_model": d["device_model"],
                    "device_os": d["device_os"],
                    "expires": d["expires"],
                    "created": d["created"],
                }
                for d in state.store.devices()
            ]
        }

    @api.post("/invites")
    async def create_invite(payload: dict[str, Any],
                            _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Invite a family member (permanent) or a guest (doors, days, times)."""
        name = str(payload.get("name") or "").strip()
        role = str(payload.get("role") or "guest").lower()
        if role not in ("user", "guest"):
            raise HTTPException(400, "role must be user or guest")
        # A family member sets their own name on their device; a guest needs one.
        if role == "guest" and not name:
            raise HTTPException(400, "a name is required")

        doors: list[str] = []
        garages: list[str] = []
        days: list[int] = []
        from_time = to_time = None
        if role == "guest":
            selected = {str(d) for d in (payload.get("doors") or [])}
            doors = [d.id for d in cfg.doors if d.lock_entity and d.id in selected]
            garages = [d.id for d in cfg.doors if d.is_garage and d.id in selected]
            if not doors and not garages:
                raise HTTPException(400, "choose at least one door")
            days = sorted({int(d) for d in (payload.get("days") or [])
                           if str(d).isdigit() and 1 <= int(d) <= 7})
            from_time = str(payload.get("from_time") or "") or None
            to_time = str(payload.get("to_time") or "") or None
            if (from_time and _parse_hhmm(from_time) is None) or \
                    (to_time and _parse_hhmm(to_time) is None):
                raise HTTPException(400, "times must be HH:MM")

        try:
            expires = float(payload["expires_at"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "expires_at is required") from None
        now = time.time()
        if not now < expires <= now + _MAX_ACCESS_SECONDS:
            raise HTTPException(400, "expires_at must be within the next five years")

        code = secrets.token_hex(3).upper()
        # Samma kod på alla valda lås. Garageporten är enbart appåtkomst.
        guest_codes: list[dict[str, Any]] = []
        slots: dict[str, int] = {}
        failed_doors: list[str] = []
        if role == "guest":
            guest_code = _guest_code()
            for door_id in doors:
                try:
                    created = await state.create_lock_guest(
                        door_id, name, days, from_time, to_time, expires,
                        code=guest_code,
                    )
                except Exception as err:  # noqa: BLE001 - a lock must not break the invite
                    _LOGGER.warning("invite %s: door %s failed: %s", name, door_id, err)
                    failed_doors.append(door_id)
                    continue
                if created is None:
                    failed_doors.append(door_id)
                    continue
                door = cfg.door(door_id)
                slots[door_id] = int(created["slot"])
                guest_codes.append({
                    "door": door_id,
                    "door_name": door.name if door is not None else door_id,
                    "slot": int(created["slot"]),
                    "code": str(created["code"]),
                    "until": created.get("until"),
                })
        state.store.add_invite(code, name, role, doors, days, from_time, to_time,
                               expires, slots=slots)
        if role == "guest":
            # The guest exists from now, paired or not: Personer can show and
            # edit their life without waiting for a phone to redeem the code.
            state.store.set_guest_life(
                name, doors, days, from_time, to_time, expires
            )
            for garage in garages:
                state.store.set_garage_access(name, garage, allowed=True)
            known_slots = dict(state.store.guest_slots(name))
            known_slots.update(slots)
            state.store.set_guest_slots(name, known_slots)
        elif name and state.store.person_by_name(name) is None:
            # Ägaren kan tilldela porten innan den inbjudna telefonen ansluter.
            state.store.add_person(name)
        _LOGGER.info("Invite for %s (%s): %s", name, role, code)
        return {"code": code, "role": role, "expires_at": expires,
                "doors": doors, "days": days, "guest_codes": guest_codes,
                "failed": failed_doors}

    @api.post("/people")
    async def create_person(payload: dict[str, Any],
                            _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Create a person who has no device and no code yet.

        They exist so a fingerprint can be enrolled into a slot for them: the
        name is the person, and the enrolment names the slot. A duplicate name
        is refused rather than silently merged, because two "Bella" rows would
        split one person's history.
        """
        name = str(payload.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "a name is required")
        existing = next(
            (g for g in state.store.directory() if g.get("name") == name), None
        )
        if existing is None:
            existing = next(
                (a for a in await state.access_people() if a["name"] == name),
                None,
            )
        if existing is not None:
            raise HTTPException(409, "a person with that name already exists")
        state.store.add_person(name)
        _LOGGER.info("Person %s created without app or code", name)
        return {"ok": True, "person": name}

    @api.post("/people/{person}/invite")
    async def invite_person(person: str,
                            _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Mint a pairing code for someone who already exists — no lock writes.

        A person may already have access without the app: a fingerprint, a PIN,
        a guest code. This is how they get the app later. The code only pairs a
        phone to the person they already are, so their access, history and icon
        stay; a guest inherits the life it already has, and a family member
        becomes a user. No lock code is created or rotated.
        """
        group = next(
            (g for g in state.store.directory() if g.get("name") == person), None
        )
        if group is None:
            access = next(
                (a for a in await state.access_people() if a["name"] == person),
                None,
            )
            if access is None:
                raise HTTPException(404, "unknown person")
            group = {
                "name": person, "role": "user", "doors": access["doors"],
                "days": None, "from_time": None, "to_time": None,
                "expires": None, "devices": [],
            }
        if group.get("devices"):
            raise HTTPException(409, "this person already has the app")

        now = time.time()
        role = "guest" if group.get("role") == "guest" else "user"
        if role == "guest":
            expires = group.get("expires")
            # A guest without an end date is permanent; the pairing window can
            # be long without the guest's life gaining an end it never had.
            expires = float(expires) if expires is not None else now + 364 * 86400
            if expires <= now:
                raise HTTPException(409, "this guest's access has expired")
            doors = [str(d) for d in (group.get("doors") or [])]
            days = [int(d) for d in (group.get("days") or [])]
            from_time = group.get("from_time")
            to_time = group.get("to_time")
        else:
            # The invitation is a pairing window; the device itself is permanent.
            expires = now + 3600
            doors, days, from_time, to_time = [], [], None, None

        # Only one live pairing code per person: a new one retires the old.
        for existing in state.store.invites_for_person(person):
            if not existing["used_by"]:
                state.store.drop_invite(str(existing["code"]))

        code = secrets.token_hex(3).upper()
        state.store.add_invite(
            code, person, role, doors, days, from_time, to_time, expires
        )
        state.store.ensure_person(person)
        _LOGGER.info("Pairing invite for %s (%s)", person, role)
        return {
            "code": code,
            "role": role,
            "expires_at": expires,
            "doors": doors,
            "days": days,
            "guest_codes": [],
            "failed": [],
        }

    @api.post("/people/{person}/code")
    async def create_person_code(person: str, payload: dict[str, Any],
                                 _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Write one fresh code for an existing person, on their doors.

        A code belongs to a person, not to a slot. The person's old code slots
        are cleared first - a code we cannot clear aborts the whole operation,
        so two codes never live side by side - then the SAME digits are written
        to every chosen door. A guest keeps its life: doors, days, window and
        end date are untouched, so a new code never changes when it works.
        """
        group = next(
            (g for g in state.store.directory() if g.get("name") == person), None
        )
        if group is None:
            access = next(
                (a for a in await state.access_people() if a["name"] == person),
                None,
            )
            if access is None:
                raise HTTPException(404, "unknown person")
            group = {
                "name": person, "role": "user", "doors": access["doors"],
                "days": None, "from_time": None, "to_time": None,
                "expires": None, "devices": [],
            }

        guest = group.get("role") == "guest"
        chosen = [str(d) for d in (payload.get("doors") or [])
                  if cfg.door(str(d)) is not None]
        if guest:
            doors = [str(d) for d in (group.get("doors") or [])]
            if not doors:
                doors = [door.id for door in cfg.doors]
            days = [int(d) for d in (group.get("days") or [])]
            from_time = group.get("from_time")
            to_time = group.get("to_time")
            expires = group.get("expires")
            if expires is not None and float(expires) <= time.time():
                raise HTTPException(409, "this guest's access has expired")
        else:
            if not chosen:
                raise HTTPException(400, "choose at least one door")
            doors, days, from_time, to_time = chosen, [], None, None
            expires = None
            if payload.get("expires_at") is not None:
                try:
                    expires = float(payload["expires_at"])
                except (TypeError, ValueError):
                    raise HTTPException(
                        400, "expires_at must be a timestamp"
                    ) from None
                now = time.time()
                if not now < expires <= now + _MAX_ACCESS_SECONDS:
                    raise HTTPException(
                        400, "expires_at must be within the next five years"
                    )

        failed_clear = await state.revoke_person_codes(person)
        if failed_clear:
            raise HTTPException(
                502,
                "the old code could not be cleared on "
                + ", ".join(failed_clear),
            )

        code = str(payload.get("code") or "").strip() or _guest_code()
        if not (code.isdigit() and 4 <= len(code) <= 8):
            raise HTTPException(400, "the code must be 4-8 digits")
        rows: list[dict[str, Any]] = []
        for door_id in dict.fromkeys(doors):
            door = cfg.door(door_id)
            created = await state.create_lock_guest(
                door_id, person, days, from_time, to_time, expires, code=code
            )
            rows.append({
                "door": door_id,
                "door_name": door.name if door is not None else door_id,
                "slot": int(created["slot"]) if created else None,
                "until": created.get("until") if created else None,
                "ok": created is not None,
                "error": None if created else "the lock did not take the code",
            })
        accepted = [row for row in rows if row["ok"]]
        if accepted:
            slots = dict(state.store.guest_slots(person))
            for row in accepted:
                if row["slot"] is not None:
                    slots[str(row["door"])] = int(row["slot"])
            state.store.set_guest_slots(person, slots)
            state.store.ensure_person(person)
        _LOGGER.info(
            "New code for %s written to %s of %s door(s)",
            person, len(accepted), len(rows),
        )
        return {
            "ok": bool(accepted),
            "code": code if accepted else None,
            "doors": rows,
            "failed": [row["door"] for row in rows if not row["ok"]],
        }

    @api.delete("/devices/{device_id}")
    async def revoke_device(device_id: str,
                            device: dict = Depends(require_owner)) -> dict[str, Any]:
        """Revoke a device (a guest that has left, an old phone)."""
        target = state.store.device(device_id)
        if target is None:
            raise HTTPException(404, "unknown device")
        if target["id"] == device["id"]:
            raise HTTPException(409, "you cannot remove your own device")
        if target["role"] == "owner" and state.store.owner_count() <= 1:
            raise HTTPException(409, "the last owner cannot be removed")
        # Telefonen spärras även när låset är offline. Kön sparas först.
        person = str(target["person"]) if target["person"] else None
        queued_person = state.queue_invite_revocations(device_id)
        state.store.remove_device(device_id)
        if person:
            state.mqtt.refresh(person)
        if queued_person:
            failed = await state.retry_guest_revocations(queued_person)
            if failed:
                return {"ok": True, "pending_doors": failed}
        return {"ok": True}

    @api.post("/devices/{device_id}/role")
    async def set_device_role(device_id: str, payload: dict[str, Any],
                              _: dict = Depends(require_owner)) -> dict[str, Any]:
        role = str(payload.get("role") or "").lower()
        if role not in _ROLES:
            raise HTTPException(400, f"role must be one of {sorted(_ROLES)}")
        target = state.store.device(device_id)
        if target is None:
            raise HTTPException(404, "unknown device")
        if (target["role"] == "owner" and role != "owner"
                and state.store.owner_count() <= 1):
            raise HTTPException(409, "the last owner cannot be demoted")
        state.store.set_role(device_id, role)
        if target["person"]:
            state.mqtt.refresh(str(target["person"]))
        return {"ok": True}

    # -- slots & codes (owner only) ------------------------------------------
    # The lock's slots are where the journal gets its attribution: a named slot
    # is what turns "slot 6" into "Elise". Only an owner manages them.
    @api.get("/slots")
    async def list_slots(door: str, _: dict = Depends(require_owner)) -> dict[str, Any]:
        return await state.slots_snapshot(door)

    @api.post("/slots/{slot}/name")
    async def name_slot(slot: int, payload: dict[str, Any],
                        _: dict = Depends(require_owner)) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "a name is required")
        entry_id = await state.slot_entry_id(str(payload.get("door") or ""))
        ok = await state.ha.call_service(
            "hemnyckel", "set_slot_name",
            {"slot": slot, "name": name, "entry_id": entry_id},
        )
        if not ok:
            raise HTTPException(502, _UPSTREAM_ERROR)
        return {"ok": True, "slot": slot, "name": name}

    @api.post("/slots/{slot}/code")
    async def create_slot_code(slot: int, payload: dict[str, Any],
                               _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Write a code to a slot and return it exactly once.

        The code is write-only: it is never read back, logged or stored. When
        the caller supplies none, the lock's own generator makes one and the
        service response carries it — this response is the only place it lives.
        """
        name = str(payload.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "a name is required")
        entry_id = await state.slot_entry_id(str(payload.get("door") or ""))
        data: dict[str, Any] = {"slot": slot, "name": name, "entry_id": entry_id}
        if payload.get("code"):
            data["code"] = str(payload["code"])
        if payload.get("until"):
            data["until"] = str(payload["until"])
        ok, response = await state.ha.call_service_result(
            "hemnyckel", "create_guest_code", data
        )
        if not ok:
            raise HTTPException(502, _UPSTREAM_ERROR)
        created = _service_row(response, entry_id)
        code = str((created or {}).get("code") or "")
        if not code:
            raise HTTPException(502, _UPSTREAM_ERROR)
        return {
            "ok": True,
            "slot": int((created or {}).get("slot") or slot),
            "name": str((created or {}).get("name") or name),
            "until": (created or {}).get("until"),
            "code": code,
        }

    @api.post("/guest-codes")
    async def create_guest_codes(payload: dict[str, Any],
                                 _: dict = Depends(require_owner)) -> dict[str, Any]:
        """One code, written to every chosen door, without an invitation.

        This is the cleaner's case: one person, one code, several doors. There
        is no pairing code and no device - the code on the lock is the whole
        access. The code is returned once and never stored by the relay; every
        door gets the same digits, so nobody has to remember which code belongs
        to which door.
        """
        # Temporary diagnostics for the app's create-person flow. The PIN is
        # never in the payload of a first attempt; keep it out regardless.
        _LOGGER.debug(
            "guest-codes request: %s",
            {k: v for k, v in payload.items() if k != "code"},
        )
        name = str(payload.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "a name is required")
        doors = [str(d) for d in (payload.get("doors") or [])
                 if cfg.door(str(d)) is not None]
        if not doors:
            raise HTTPException(400, "choose at least one door")
        days = sorted({int(d) for d in (payload.get("days") or [])
                       if str(d).isdigit() and 1 <= int(d) <= 7})
        from_time = str(payload.get("from_time") or "") or None
        to_time = str(payload.get("to_time") or "") or None
        if (from_time and _parse_hhmm(from_time) is None) or \
                (to_time and _parse_hhmm(to_time) is None):
            raise HTTPException(400, "times must be HH:MM")
        expires: float | None = None
        if payload.get("expires_at") is not None:
            try:
                expires = float(payload["expires_at"])
            except (TypeError, ValueError):
                raise HTTPException(400, "expires_at must be a timestamp") from None
            now = time.time()
            if not now < expires <= now + _MAX_ACCESS_SECONDS:
                raise HTTPException(400, "expires_at must be within the next five years")

        code = str(payload.get("code") or "").strip() or _guest_code()
        if not (code.isdigit() and 4 <= len(code) <= 8):
            # A retry may pass the code the owner already saw, so the doors
            # that failed can be fixed without rotating the successful ones.
            raise HTTPException(400, "the code must be 4-8 digits")
        rows: list[dict[str, Any]] = []
        for door_id in dict.fromkeys(doors):
            door = cfg.door(door_id)
            created = await state.create_lock_guest(
                door_id, name, days, from_time, to_time, expires, code=code
            )
            rows.append({
                "door": door_id,
                "door_name": door.name if door is not None else door_id,
                "slot": int(created["slot"]) if created else None,
                "until": created.get("until") if created else None,
                "ok": created is not None,
                "error": None if created else "the lock did not take the code",
            })
        accepted = [row for row in rows if row["ok"]]
        if accepted:
            # Remember what the person holds, and give them a life: a code made
            # under Nycklar is a guest too, and must show up in Personer where
            # its schedule and end date can be edited.
            slots = dict(state.store.guest_slots(name))
            for row in accepted:
                if row["slot"] is not None:
                    slots[str(row["door"])] = int(row["slot"])
            state.store.set_guest_slots(name, slots)
            state.store.set_guest_life(
                name, doors, days, from_time, to_time, expires
            )
        _LOGGER.info(
            "Guest code for %s written to %s of %s door(s)",
            name, len(accepted), len(rows),
        )
        return {
            "ok": bool(accepted),
            "code": code if accepted else None,
            "doors": rows,
            "failed": [row["door"] for row in rows if not row["ok"]],
        }

    @api.post("/slots/{slot}/finger")
    async def enroll_finger(slot: int, payload: dict[str, Any],
                            _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Light the lock's reader so the person can touch it at the door.

        ``finger`` is the owner's label for the finger being enrolled (one of
        the fixed vocabulary, or a free word). The integration stores it as a
        claim; the lock reports nothing while enrolling.
        """
        entry_id = await state.slot_entry_id(str(payload.get("door") or ""))
        finger = str(payload.get("finger") or "").strip()
        data: dict[str, Any] = {"slot": slot, "entry_id": entry_id}
        if finger:
            data["finger"] = finger
        ok, _response = await state.ha.call_service_result(
            "hemnyckel", "enroll_fingerprint", data,
        )
        if not ok:
            raise HTTPException(502, _UPSTREAM_ERROR)
        return {"ok": True, "slot": slot, "finger": finger or None}

    @api.post("/slots/{slot}/label")
    async def label_finger(slot: int, payload: dict[str, Any],
                           _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Name a fingerprint the slot already holds — no reader, no template.

        The label is our bookkeeping, not a credential, so a confirmed
        fingerprint that predates labels is named in place instead of being
        enrolled a second time. The integration owns the policy and refuses a
        slot with no fingerprint; that refusal is carried back as a bad request
        rather than hidden behind the outage answer.
        """
        finger = str(payload.get("finger") or "").strip()
        if not finger:
            raise HTTPException(400, "a finger label is required")
        entry_id = await state.slot_entry_id(str(payload.get("door") or ""))
        status, response = await state.ha.call_service_status(
            "hemnyckel", "relabel_fingerprint",
            {"slot": slot, "finger": finger, "entry_id": entry_id},
        )
        if 400 <= status < 500:
            raise HTTPException(
                400, _refusal_reason(response) or "that slot's fingerprint cannot be labelled"
            )
        if status != 200:
            raise HTTPException(502, _UPSTREAM_ERROR)
        row = _service_row(response, entry_id)
        return {
            "ok": True,
            "slot": int((row or {}).get("slot") or slot),
            "finger": str((row or {}).get("finger") or finger),
        }

    @api.delete("/slots/{slot}/finger")
    async def clear_finger(slot: int, door: str,
                           _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Clear the fingerprint template in one slot, and forget its label."""
        entry_id = await state.slot_entry_id(door)
        ok = await state.ha.call_service(
            "hemnyckel", "clear_fingerprint", {"slot": slot, "entry_id": entry_id}
        )
        if not ok:
            raise HTTPException(502, _UPSTREAM_ERROR)
        return {"ok": True, "slot": slot}

    @api.delete("/slots/{slot}")
    async def clear_slot(slot: int, door: str,
                         _: dict = Depends(require_owner)) -> dict[str, Any]:
        """Clear a slot's credential on the lock, and forget its name."""
        entry_id = await state.slot_entry_id(door)
        ok = await state.ha.call_service(
            "hemnyckel", "clear_slot", {"slot": slot, "entry_id": entry_id}
        )
        if not ok:
            raise HTTPException(502, _UPSTREAM_ERROR)
        return {"ok": True, "slot": slot}

    @api.post("/action")
    async def action(payload: dict[str, Any],
                     device: dict = Depends(require_device)) -> dict[str, Any]:
        door_id = str(payload.get("door"))
        door = cfg.door(door_id)
        if door is not None and not state.can_access_door(device, door):
            raise HTTPException(403, "not your door")
        if device.get("role") == "guest":
            if door is None:
                raise HTTPException(403, "not your door")
            if not _schedule_ok(device, time.time()):
                raise HTTPException(403, "outside the guest's hours")
        return await state.do_action(door_id, str(payload.get("action")), device)

    @api.get("/snapshot/{door_id}")
    async def door_snapshot(door_id: str,
                            device: dict = Depends(require_device)) -> Response:
        """A door's camera, one still. The push notification's extension fetches
        this and attaches it, so the reminder shows the garage as it is *now*."""
        door = cfg.door(door_id)
        if door is None:
            raise HTTPException(404, "unknown door")
        _check_camera_access(device, door)
        if not door.snapshot_entity:
            raise HTTPException(404, "no camera for this door")
        image = await state.ha.camera_image(door.snapshot_entity)
        if image is None:
            raise HTTPException(502, "the camera did not answer")
        return Response(content=image, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})

    # -- kamera: levande ström -------------------------------------------------
    def _device_for_camera(raw: str) -> dict[str, Any]:
        """Auth for the camera routes: a bearer header *or* ?token=.

        AVPlayer fetches playlists and segments itself and sends no headers, so
        the token has to be able to ride in the URL.
        """
        token = raw.removeprefix("Bearer ").strip()
        device = state.store.device(token) if token else None
        if device is None:
            raise HTTPException(401, "invalid device token")
        found = dict(device)
        if _guest_expired(found):
            raise HTTPException(403, "guest access has expired")
        return found

    def _check_camera_access(device: dict[str, Any], door: Door) -> None:
        if not state.can_access_door(device, door):
            raise HTTPException(403, "not your door")
        if door.is_garage and not _schedule_ok(device, time.time()):
            raise HTTPException(403, "outside the guest's hours")

    def _camera_door(door_id: str, device: dict[str, Any]) -> Door:
        door = cfg.door(door_id)
        if door is None:
            raise HTTPException(404, "unknown door")
        _check_camera_access(device, door)
        if not door.snapshot_entity:
            raise HTTPException(404, "no camera for this door")
        return door

    @api.get("/camera/{door_id}/stream")
    async def camera_stream(door_id: str, token: str = "",
                            authorization: str = Header(default="")) -> dict[str, Any]:
        """Where the live view starts: an HLS path the app can hand to AVPlayer."""
        device = _device_for_camera(token or authorization)
        door = _camera_door(door_id, device)
        url = await state.ha.camera_stream_url(door.snapshot_entity)
        if not url or not url.startswith("/api/hls/"):
            raise HTTPException(502, "the camera has no stream")
        path = url.removeprefix("/api/hls/")
        session, separator, _ = path.partition("/")
        if not separator or not session:
            raise HTTPException(502, "the camera has no stream")
        camera_sessions[door.id] = session
        return {"path": f"/api/camera/{door.id}/hls/{path}",
                "source": "homeassistant"}

    @api.get("/camera/{door_id}/hls/{path:path}")
    async def camera_hls(door_id: str, path: str, request: Request,
                         token: str = "") -> Response:
        """Proxy Home Assistant's HLS — playlists and segments — unchanged in
        shape, so relative URIs keep working, with the token added to each.

        The player's ``_HLS_*`` query is handed on as it is: low-latency HLS
        asks for a blocking reload (``_HLS_msn``), and a proxy that swallows
        it answers "nothing new" at once — a player then sits on its last
        frame instead of playing.
        """
        device = _device_for_camera(token)
        _camera_door(door_id, device)
        if ".." in path or not re.fullmatch(r"[A-Za-z0-9._/-]+", path):
            raise HTTPException(400, "bad path")
        if path.partition("/")[0] != camera_sessions.get(door_id):
            raise HTTPException(403, "not this camera's stream")
        hls_params = {k: v for k, v in request.query_params.items()
                      if k.startswith("_HLS_")}
        result = await state.ha.hls(path, hls_params or None)
        if result is None:
            raise HTTPException(502, "the stream did not answer")
        state.warmer.touch(door_id, path)
        body, media_type = result
        if path.endswith(".m3u8") or "mpegurl" in media_type:
            body = _rewrite_playlist(body.decode("utf-8", "replace"), token).encode()
            media_type = "application/vnd.apple.mpegurl"
        return Response(content=body, media_type=media_type,
                        headers={"Cache-Control": "no-store"})

    # -- live activities (Lock Screen / Dynamic Island) ---------------------
    @api.post("/live/start-token")
    async def live_start_token(payload: dict[str, Any],
                               device: dict = Depends(require_device)) -> dict[str, Any]:
        """The device's push-to-start token (lets the relay start an activity).

        ``kind`` picks the activity type: a door (the default), the energy
        module's cheap window, or the bins. Each type has its own push-to-start
        token, so they never collide.
        """
        if device.get("role") == "guest":
            return {"ok": True}  # guests receive no pushes; ignore the token
        token = str(payload.get("apns_token") or "")
        kind = str(payload.get("kind") or "door")
        if kind == "energy":
            state.store.set_live_energy_start_token(device["id"], token)
        elif kind == "waste":
            state.store.set_live_waste_start_token(device["id"], token)
        else:
            state.store.set_live_start_token(device["id"], token)
        return {"ok": True}

    @api.post("/live/activity")
    async def live_activity(payload: dict[str, Any],
                            device: dict = Depends(require_device)) -> dict[str, Any]:
        """The per-activity update token the app reports once an activity exists."""
        if device.get("role") == "guest":
            return {"ok": True}
        kind = str(payload.get("kind") or "door")
        if kind == "energy":
            state.store.set_energy_activity(device["id"], str(payload.get("apns_token") or ""))
            return {"ok": True}
        if kind == "waste":
            state.store.set_waste_activity(device["id"], str(payload.get("apns_token") or ""))
            return {"ok": True}
        door_id = str(payload.get("door") or "")
        door = cfg.door(door_id)
        if door is None:
            raise HTTPException(400, "unknown door")
        if door.is_garage and not state.can_access_door(device, door):
            raise HTTPException(403, "not your door")
        token = str(payload.get("apns_token") or "")
        state.store.set_live_activity(device["id"], door_id, token)
        if door.is_garage and token and door.closed_contact and door.open_contact:
            position = await state._garage_contact_position(door)
            if position == "closed":
                # En fördröjd push-to-start kan registrera kortet efter att
                # stängningshändelsen redan passerat.
                content = live.content_state(locked=True, open_=False, since=time.time())
                content["garagePosition"] = "closed"
                await state._end_live_for_device(device["id"], door, content)
        return {"ok": True}

    @api.delete("/live/activity")
    async def live_activity_end(door: str | None = None, kind: str = "door",
                                device: dict = Depends(require_device)) -> dict[str, Any]:
        if kind == "energy":
            state.store.drop_energy_activity(device["id"])
            return {"ok": True}
        if kind == "waste":
            state.store.drop_waste_activity(device["id"])
            return {"ok": True}
        if not door:
            raise HTTPException(400, "a door is required")
        state.store.drop_live_activity(device["id"], door)
        return {"ok": True}

    @api.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        state.sockets.add(websocket)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            state.sockets.discard(websocket)

    # The same health handler at the root, for probes.
    app.add_api_route("/health", health)
    app.include_router(api)
    return app
