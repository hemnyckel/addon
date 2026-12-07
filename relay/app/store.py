"""Small SQLite store: paired devices, APNs tokens and a bounded event cache."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
import uuid
from typing import Any

_LOGGER = logging.getLogger("hemnyckel.store")

# Presence has a shelf life. A phone's geofence is the truth, and a `home` it
# reported is trusted for this long; after that the person stops reading as
# home. Hours, not days: long enough to cover an outing or a school run that the
# phone never explicitly left, short enough that one geofence blip cannot pin
# someone "home" for a whole day.
_PRESENCE_TTL = 4 * 3600
# An unlock is a hint, never a source. It can corroborate a home that has just
# lapsed, for this long - but it never sets presence by itself, and never for
# the hours a geofence does.
_UNLOCK_HINT = 30 * 60
# A Wi-Fi reading is the strongest evidence there is that someone is in the
# house, but it is a *moment*: the router sees a phone join, and the phone's
# SSID sensor updates in minutes. It is trusted this long after the last
# reading, so a phone that reports every few minutes reads as steadily home
# instead of flickering between sources.
_WIFI_TTL = 5 * 60
# Which sighting to keep when two land in the same instant: the router cannot be
# wrong about the phone, so it outranks a network name.
_EVIDENCE_RANK = {"wifi": 1, "router": 2}

# The local journal is bounded: the newest events are kept, the rest are
# dropped. This is also the default query size, so a client that reads history
# in one call gets the whole retained journal rather than an arbitrary window -
# the app never has to guess which slice it is seeing.
EVENTS_MAX = 2000


def _row(row: sqlite3.Row) -> dict[str, Any]:
    """A row as a dict, with `door_open` normalised to a real bool or None."""
    data = dict(row)
    if data.get("door_open") is not None:
        data["door_open"] = bool(data["door_open"])
    return data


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


# The person-level map of the lock slots a guest's codes live in, keyed by
# person name. It exists because a guest is a *person* - their codes may have
# been created by several invitations, or edited after the fact - and the
# invitation is a per-device artifact that may not even exist (a role set from
# Home Assistant before guests stopped being a bridge role). It is a registry,
# not history.
_GUEST_SLOTS_KEY = "guest_slots"


class Store:
    def __init__(self, data_dir: str, *,
                 share_dir: str | None = None,
                 wifi_window: float = _WIFI_TTL) -> None:
        os.makedirs(data_dir, exist_ok=True)
        self._wifi_window = wifi_window
        # A person's photo lives beside the database, in the add-on's /data, so
        # it survives an update and travels in a Home Assistant snapshot.
        self._avatars_dir = os.path.join(data_dir, "avatars")
        os.makedirs(self._avatars_dir, exist_ok=True)
        # A second copy is mirrored into the mapped ``/share`` so Home Assistant
        # can read it from the filesystem. The mirror is best-effort: without the
        # mapping (or in a test) it is simply off, and the app is unaffected.
        self._share_dir = share_dir
        self._share_ready = False
        if share_dir:
            try:
                os.makedirs(share_dir, exist_ok=True)
                self._share_ready = True
            except OSError:
                _LOGGER.info("avatar share mirror off: %s", share_dir)
        # All access happens on the event-loop thread (the API is fully async),
        # but allow other threads so the relay can be driven from tests/tools.
        self._db = sqlite3.connect(
            os.path.join(data_dir, "hemnyckel.db"), check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout=5000")
        self._migrate()
        # An install that set a photo before the mirror existed gets one now, so
        # the filesystem is never a version behind the database.
        self._mirror_existing_avatars()

    def _migrate(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                person TEXT,
                apns_token TEXT,
                apns_env TEXT NOT NULL DEFAULT 'production',
                live_start_token TEXT,
                live_energy_start_token TEXT,
                live_waste_start_token TEXT,
                role TEXT NOT NULL DEFAULT 'user',
                doors TEXT,
                days TEXT,
                from_time TEXT,
                to_time TEXT,
                expires REAL,
                device_model TEXT,
                device_os TEXT,
                prefs TEXT NOT NULL DEFAULT '{}',
                created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'guest',
                doors TEXT,
                days TEXT,
                from_time TEXT,
                to_time TEXT,
                expires REAL NOT NULL,
                created REAL NOT NULL,
                used_by TEXT,
                slots TEXT
            );
            CREATE TABLE IF NOT EXISTS guest_revocations (
                person TEXT NOT NULL,
                door TEXT NOT NULL,
                slot INTEGER NOT NULL,
                requested REAL NOT NULL,
                PRIMARY KEY (person, door, slot)
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS machine_runs (
                id TEXT PRIMARY KEY,
                machine TEXT NOT NULL,
                start REAL NOT NULL,
                "end" REAL NOT NULL,
                source TEXT NOT NULL,
                ended INTEGER NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                analysis TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_machine_runs_start ON machine_runs(start DESC);
            CREATE TABLE IF NOT EXISTS machine_catalog (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                symbol TEXT NOT NULL,
                minutes INTEGER NOT NULL,
                phase_count INTEGER,
                portable INTEGER NOT NULL,
                archived INTEGER NOT NULL,
                connected_phases TEXT,
                phase_changed_at REAL
            );
            CREATE TABLE IF NOT EXISTS machine_samples (
                at INTEGER PRIMARY KEY,
                l1 REAL, l2 REAL, l3 REAL, watts REAL, ev_watts REAL
            );
            CREATE TABLE IF NOT EXISTS presence (
                person TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                updated REAL NOT NULL,
                last_home REAL
            );
            -- The last time a person's phone was seen on the home network, and
            -- what saw it. Separate from ``presence`` because it is a different
            -- kind of fact: a reading with a short shelf life, not a geofence
            -- report with a long one. It never records an away.
            CREATE TABLE IF NOT EXISTS presence_wifi (
                person TEXT PRIMARY KEY,
                seen REAL NOT NULL,
                evidence TEXT
            );
            CREATE TABLE IF NOT EXISTS live_activities (
                device TEXT NOT NULL,
                door TEXT NOT NULL,
                token TEXT,
                started REAL NOT NULL,
                PRIMARY KEY (device, door)
            );
            -- At most one energy Live Activity per device: the cheapest window
            -- of the day, not one per door.
            CREATE TABLE IF NOT EXISTS energy_activities (
                device TEXT PRIMARY KEY,
                token TEXT,
                started REAL NOT NULL
            );
            -- At most one waste Live Activity per device: the morning the bins
            -- go out, which is one event a day and not one per collection.
            CREATE TABLE IF NOT EXISTS waste_activities (
                device TEXT PRIMARY KEY,
                token TEXT,
                started REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                door TEXT NOT NULL,
                person TEXT,
                slot INTEGER,
                action TEXT NOT NULL,
                source TEXT NOT NULL,
                method TEXT,
                door_open INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
            -- Door nodes: one row per physical node, keyed by the door id
            -- derived from the lock entity. The public key is what the phone
            -- pins and what every offer is verified against.
            CREATE TABLE IF NOT EXISTS door_nodes (
                door_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                pubkey TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created REAL NOT NULL
            );
            -- A phone's signing key, bound to the device it paired with. The
            -- bearer token says which device is asking; this key says it was
            -- that device that signed.
            CREATE TABLE IF NOT EXISTS device_keys (
                device_id TEXT PRIMARY KEY,
                pubkey TEXT NOT NULL,
                created REAL NOT NULL
            );
            -- The replay cache: one row per offer the relay has seen. The
            -- primary key is the counter, so a repeated (door, epoch, counter)
            -- is refused by the database, not by a timer.
            CREATE TABLE IF NOT EXISTS proximity_offers (
                door_id TEXT NOT NULL,
                node_epoch TEXT NOT NULL,
                counter INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                ts REAL NOT NULL,
                accepted INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                PRIMARY KEY (door_id, node_epoch, counter)
            );
            CREATE INDEX IF NOT EXISTS idx_proximity_ts ON proximity_offers(ts);
            -- Signal strength samples from a phone walking a route, so a
            -- threshold can be chosen from data instead of from a guess.
            CREATE TABLE IF NOT EXISTS rssi_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                node TEXT,
                rssi INTEGER NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rssi_ts ON rssi_samples(ts);
            -- A person's stable identity, separate from the display name. The
            -- name is authoritative for display; the opaque id is what the
            -- avatar and its photo file hang off, so a rename never detaches
            -- an icon. A row is minted for every name and pruned with the last
            -- device that carried it.
            CREATE TABLE IF NOT EXISTS people (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                avatar_kind TEXT NOT NULL DEFAULT 'monogram'
                    CHECK (avatar_kind IN ('monogram', 'symbol', 'photo')),
                avatar_symbol TEXT,
                avatar_color TEXT,
                avatar_version INTEGER NOT NULL DEFAULT 0,
                avatar_updated REAL,
                -- A person created without a device or a life: a name and a
                -- fingerprint still make them a person in Personer.
                visible INTEGER NOT NULL DEFAULT 0,
                garage_doors TEXT NOT NULL DEFAULT '[]'
            );
            -- A guest's life, whether or not they ever pair a phone: doors,
            -- window and end date. The person is the key, so "Margareta" is one
            -- guest with one code across doors - not one row per invitation.
            CREATE TABLE IF NOT EXISTS guest_lives (
                person TEXT PRIMARY KEY,
                doors TEXT,
                days TEXT,
                from_time TEXT,
                to_time TEXT,
                expires REAL,
                created REAL NOT NULL
            );
            """
        )
        person_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(people)")
        }
        if "visible" not in person_columns:
            self._db.execute(
                "ALTER TABLE people ADD COLUMN visible INTEGER NOT NULL DEFAULT 0"
            )
        if "garage_doors" not in person_columns:
            self._db.execute(
                "ALTER TABLE people ADD COLUMN garage_doors TEXT NOT NULL DEFAULT '[]'"
            )
        # Migration for databases created before apns_env existed.
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(devices)")}
        sample_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(machine_samples)")}
        if "ev_watts" not in sample_columns:
            self._db.execute("ALTER TABLE machine_samples ADD COLUMN ev_watts REAL")
        catalog_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(machine_catalog)")}
        if "connected_phases" not in catalog_columns:
            self._db.execute("ALTER TABLE machine_catalog ADD COLUMN connected_phases TEXT")
        if "phase_changed_at" not in catalog_columns:
            self._db.execute("ALTER TABLE machine_catalog ADD COLUMN phase_changed_at REAL")
        if "apns_env" not in columns:
            self._db.execute(
                "ALTER TABLE devices ADD COLUMN apns_env TEXT NOT NULL DEFAULT 'production'"
            )
        if "live_start_token" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN live_start_token TEXT")
        if "live_energy_start_token" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN live_energy_start_token TEXT")
        if "live_waste_start_token" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN live_waste_start_token TEXT")
        if "role" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
        if "doors" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN doors TEXT")
        if "expires" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN expires REAL")
        if "days" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN days TEXT")
        if "from_time" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN from_time TEXT")
        if "to_time" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN to_time TEXT")
        if "device_model" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN device_model TEXT")
        if "device_os" not in columns:
            self._db.execute("ALTER TABLE devices ADD COLUMN device_os TEXT")
        # Presence gained the last confirmed home, so a lapsed `home` can still
        # say when it was last true ("senast hemma 09:17"). A row that says home
        # right now is its own last home; older rows have no earlier time to
        # recover, and an absent value stays honestly unknown.
        presence_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(presence)")}
        if "last_home" not in presence_columns:
            self._db.execute("ALTER TABLE presence ADD COLUMN last_home REAL")
        self._db.execute(
            "UPDATE presence SET last_home = updated WHERE state = 'home' AND last_home IS NULL"
        )
        invite_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(invites)")}
        for column, ddl in (
            ("role", "ALTER TABLE invites ADD COLUMN role TEXT NOT NULL DEFAULT 'guest'"),
            ("days", "ALTER TABLE invites ADD COLUMN days TEXT"),
            ("from_time", "ALTER TABLE invites ADD COLUMN from_time TEXT"),
            ("to_time", "ALTER TABLE invites ADD COLUMN to_time TEXT"),
            # The lock slot(s) this invitation created, keyed by door id. The
            # slot is the handle a later revocation needs; the code never lands
            # here.
            ("slots", "ALTER TABLE invites ADD COLUMN slots TEXT"),
        ):
            if column not in invite_columns:
                self._db.execute(ddl)
        # Backfill an identity for every name the relay already knows, so an
        # install that predates avatars gets ids without losing its people.
        self._migrate_people()
        self._db.commit()

    def machine_catalog(self) -> list[dict]:
        entries = [dict(row) for row in self._db.execute("SELECT * FROM machine_catalog ORDER BY rowid")]
        for entry in entries:
            if entry["connected_phases"] is not None:
                entry["connected_phases"] = tuple(json.loads(entry["connected_phases"]))
        return entries

    def save_machine(self, appliance: dict) -> None:
        phases = appliance["connected_phases"]
        self._db.execute(
            """INSERT INTO machine_catalog
                   (id,title,symbol,minutes,phase_count,portable,archived,connected_phases,phase_changed_at)
               VALUES
                   (:id,:title,:symbol,:minutes,:phase_count,:portable,:archived,:connected_phases,:phase_changed_at)
               ON CONFLICT(id) DO UPDATE SET title=excluded.title, symbol=excluded.symbol,
                    minutes=excluded.minutes, phase_count=excluded.phase_count,
                    portable=excluded.portable, archived=excluded.archived,
                    connected_phases=excluded.connected_phases, phase_changed_at=excluded.phase_changed_at""",
            appliance | {"connected_phases": json.dumps(phases) if phases is not None else None},
        )
        self._db.commit()

    def machine_runs(self, since: float) -> list[dict]:
        return [dict(row) for row in self._db.execute(
            "SELECT id, machine, start, \"end\", source, ended, analysis FROM machine_runs "
            "WHERE hidden=0 AND start>=? ORDER BY start DESC LIMIT 300", (since,),
        )]

    def machine_run(self, identifier: str) -> dict | None:
        row = self._db.execute("SELECT * FROM machine_runs WHERE id=?", (identifier,)).fetchone()
        return dict(row) if row else None

    def _invalidate_machine_analysis(self, start: float, end: float) -> None:
        # Apparater i samma fönster, inklusive baslinjen, kan ha påverkat varandra.
        self._db.execute(
            'UPDATE machine_runs SET analysis=NULL WHERE "end">? AND start<?',
            (start, end + 120),
        )

    def add_machine_run(self, identifier: str, machine: str, start: float, end: float, now: float) -> dict:
        self._invalidate_machine_analysis(start, end)
        self._db.execute(
            'INSERT INTO machine_runs (id,machine,start,"end",source,ended) VALUES (?,?,?,?,?,?)',
            (identifier, machine, start, end, "manual", int(end <= now)),
        )
        self._db.commit()
        return self.machine_run(identifier)

    def machine_auto_run(self, machine: str = "dishwasher") -> dict | None:
        row = self._db.execute(
            "SELECT * FROM machine_runs WHERE source='auto' AND machine=? AND ended=0 ORDER BY start DESC LIMIT 1",
            (machine,),
        ).fetchone()
        return dict(row) if row else None

    def start_machine_auto(self, identifier: str, start: float, end: float, machine: str = "dishwasher") -> None:
        candidate = self._db.execute(
            "SELECT id,start FROM machine_runs WHERE machine=? AND source='manual' "
            "AND hidden=0 AND start BETWEEN ? AND ? ORDER BY ABS(start-?) LIMIT 1",
            (machine, start - 300, start + 120, start),
        ).fetchone()
        if candidate:
            prev = self.machine_run(candidate["id"])
            self._invalidate_machine_analysis(prev["start"], prev["end"])
            self._db.execute(
                'UPDATE machine_runs SET start=?,"end"=?,source=\'auto\',ended=0 WHERE id=?',
                (start, end, candidate["id"]),
            )
        else:
            self._db.execute(
                'INSERT INTO machine_runs (id,machine,start,"end",source,ended) VALUES (?,?,?,?,\'auto\',0)',
                (identifier, machine, start, end),
            )
        self._invalidate_machine_analysis(start, end)
        self._db.commit()

    def finish_machine_auto(self, identifier: str, end: float, *, complete: bool) -> None:
        run = self.machine_run(identifier)
        self._invalidate_machine_analysis(run["start"], run["end"])
        self._db.execute(
            'UPDATE machine_runs SET "end"=?, ended=? WHERE id=?',
            (max(end, run["start"] + 1), 1 if complete else -1, identifier),
        )
        self._db.commit()

    def revise_machine(self, identifier: str, machine: str, start: float, end: float, now: float) -> None:
        run = self.machine_run(identifier)
        self._invalidate_machine_analysis(run["start"], run["end"])
        self._invalidate_machine_analysis(start, end)
        self._db.execute(
            'UPDATE machine_runs SET machine=?,start=?,"end"=?,ended=? WHERE id=?',
            (machine, start, end, int(end <= now), identifier),
        )
        self._db.commit()

    def hide_machine(self, identifier: str) -> None:
        run = self.machine_run(identifier)
        self._invalidate_machine_analysis(run["start"], run["end"])
        self._db.execute("UPDATE machine_runs SET hidden=1 WHERE id=?", (identifier,))
        self._db.commit()

    def add_machine_sample(self, at: float, amps: list, watts: float | None, ev_watts: float | None = None) -> None:
        self._db.execute("INSERT OR REPLACE INTO machine_samples VALUES (?,?,?,?,?,?)",
                         (int(at), *amps, watts, ev_watts))
        self._db.commit()

    def machine_samples(self, start: float, end: float) -> list[dict]:
        return [dict(row) for row in self._db.execute(
            "SELECT * FROM machine_samples WHERE at>=? AND at<? ORDER BY at", (start, end),
        )]

    def machines_to_analyse(self, until: float) -> list[dict]:
        return [dict(row) for row in self._db.execute(
            'SELECT * FROM machine_runs WHERE "end"<=? AND hidden=0 AND analysis IS NULL AND (source=\'manual\' OR ended!=0) '
            'ORDER BY start DESC LIMIT 4', (until,),
        )]

    def machine_overlap(self, identifier: str, start: float, end: float) -> bool:
        return self._db.execute(
            'SELECT 1 FROM machine_runs WHERE id!=? AND (hidden=0 OR source=\'auto\') AND start<? AND "end">? LIMIT 1',
            (identifier, end, start),
        ).fetchone() is not None

    def set_machine_analysis(self, identifier: str, analysis: dict) -> None:
        self._db.execute(
            "UPDATE machine_runs SET analysis=? WHERE id=?", (json.dumps(analysis), identifier),
        )
        self._db.commit()

    def prune_machines(self, runs_before: float, samples_before: float) -> None:
        self._db.execute('DELETE FROM machine_runs WHERE "end"<?', (runs_before,))
        self._db.execute("DELETE FROM machine_samples WHERE at<?", (samples_before,))
        self._db.commit()

    def _migrate_people(self) -> None:
        """Give every existing person name a stable id (idempotent)."""
        for table in ("devices", "presence"):
            for row in self._db.execute(
                f"SELECT DISTINCT person FROM {table} "
                "WHERE person IS NOT NULL AND person != ''"
            ):
                self._ensure_person(str(row["person"]))

    # -- devices ------------------------------------------------------------
    def add_device(self, device_id: str, name: str, role: str = "user") -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO devices (id, name, role, created) VALUES (?, ?, ?, ?)",
            (device_id, name, role, time.time()),
        )
        self._db.commit()

    def set_device_info(self, device_id: str, model: str | None, os: str | None) -> None:
        """What the phone says it is (it identifies itself; nobody types it)."""
        if not model and not os:
            return
        self._db.execute(
            "UPDATE devices SET device_model = COALESCE(?, device_model), "
            "device_os = COALESCE(?, device_os) WHERE id = ?",
            (model or None, os or None, device_id),
        )
        self._db.commit()

    def persons(self) -> list[str]:
        """The people the relay knows, i.e. those who have a device.

        Deliberately devices-only: the app's pickers must match the Personer
        screen exactly, or they drift.
        """
        return [
            str(row["person"])
            for row in self._db.execute(
                "SELECT DISTINCT person FROM devices "
                "WHERE person IS NOT NULL AND person != '' ORDER BY person"
            )
        ]

    # -- identity: the person behind the name -------------------------------
    def _ensure_person(self, name: str) -> None:
        """Mint an identity for a name, if it does not have one yet.

        Idempotent (``INSERT OR IGNORE`` on the unique name), so it is safe to
        call from every path that introduces or learns a person name.
        """
        if not name:
            return
        self._db.execute(
            "INSERT OR IGNORE INTO people (id, name) VALUES (?, ?)",
            (uuid.uuid4().hex, name),
        )

    def person(self, ref: str) -> sqlite3.Row | None:
        """A person row by opaque id, else by display name (compatibility)."""
        row = self._db.execute("SELECT * FROM people WHERE id = ?", (ref,)).fetchone()
        if row is None:
            row = self._db.execute("SELECT * FROM people WHERE name = ?", (ref,)).fetchone()
        return row

    def person_by_name(self, name: str) -> sqlite3.Row | None:
        return self._db.execute("SELECT * FROM people WHERE name = ?", (name,)).fetchone()

    def garage_doors(self, person: str | None) -> set[str]:
        row = self.person_by_name(person) if person else None
        return set(_json_list(row["garage_doors"])) if row is not None else set()

    def set_garage_access(self, person: str, door: str, allowed: bool) -> None:
        doors = self.garage_doors(person)
        if allowed:
            doors.add(door)
        else:
            doors.discard(door)
        self._db.execute(
            "UPDATE people SET garage_doors = ? WHERE name = ?",
            (json.dumps(sorted(doors)), person),
        )
        self._db.commit()

    def ensure_person(self, name: str) -> None:
        """Give a name an identity now; used when a slot-only person is invited."""
        self._ensure_person(name)
        self._db.commit()

    def add_person(self, name: str) -> None:
        """A person with no device, no code and no guest life: a finger can follow.

        The visible flag is what puts them in Personer; a name alone would stay a
        hidden identity (like the identities older guests left behind).
        """
        self._ensure_person(name)
        self._db.execute("UPDATE people SET visible = 1 WHERE name = ?", (name,))
        self._db.commit()

    def drop_invite(self, code: str) -> None:
        """Throw away an unused invitation, so only one pairing code is live."""
        self._db.execute(
            "DELETE FROM invites WHERE code = ? AND used_by IS NULL", (code,)
        )
        self._db.commit()

    def avatar_descriptor(self, person: sqlite3.Row | None) -> dict[str, Any]:
        """The avatar as clients read it; a person without one is a monogram."""
        if person is None:
            return {"kind": "monogram", "symbol": None, "color": None, "version": 0}
        return {
            "kind": str(person["avatar_kind"]),
            "symbol": person["avatar_symbol"],
            "color": person["avatar_color"],
            "version": int(person["avatar_version"]),
        }

    def avatar_file(self, person: sqlite3.Row) -> str:
        """Where this person's photo lives; the id, never the name, names it."""
        return os.path.join(self._avatars_dir, f"{person['id']}.jpg")

    def _remove_avatar_file(self, person_id: str) -> None:
        """Drop a person's photo, in ``/data`` and in the ``/share`` mirror."""
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(self._avatars_dir, f"{person_id}.jpg"))
        if self._share_ready and self._share_dir:
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(self._share_dir, f"{person_id}.jpg"))

    def _write_share_avatar(self, person_id: str, data: bytes) -> None:
        """Mirror one photo into the mapped ``/share``, written atomically."""
        if not (self._share_ready and self._share_dir):
            return
        try:
            path = os.path.join(self._share_dir, f"{person_id}.jpg")
            tmp = f"{path}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        except OSError:
            _LOGGER.info("could not mirror avatar %s into /share", person_id)

    def _mirror_existing_avatars(self) -> None:
        """Copy every stored photo into ``/share`` (idempotent)."""
        if not self._share_ready:
            return
        for row in self._db.execute(
            "SELECT id FROM people WHERE avatar_kind = 'photo'"
        ):
            person_id = str(row["id"])
            try:
                with open(os.path.join(self._avatars_dir, f"{person_id}.jpg"), "rb") as fh:
                    self._write_share_avatar(person_id, fh.read())
            except OSError:
                continue

    def set_avatar(self, name: str, *, kind: str, symbol: str | None = None,
                   color: str | None = None) -> int:
        """Set an avatar and bump its version, returning the new version.

        Only a photo needs the stored kind alone; any other kind drops the
        photo file, so no orphan bytes are kept behind a monogram or a symbol.
        """
        self._ensure_person(name)
        existing = self.person_by_name(name)
        if kind != "photo" and existing is not None:
            self._remove_avatar_file(str(existing["id"]))
        self._db.execute(
            "UPDATE people SET avatar_kind = ?, avatar_symbol = ?, avatar_color = ?, "
            "avatar_version = avatar_version + 1, avatar_updated = ? WHERE name = ?",
            (kind, symbol if kind == "symbol" else None,
             color if kind == "symbol" else None, time.time(), name),
        )
        self._db.commit()
        row = self.person_by_name(name)
        return int(row["avatar_version"])

    def set_avatar_photo(self, name: str, data: bytes) -> int:
        """Store a JPEG photo for a person and mark the avatar a photo.

        The bytes land at ``/data/avatars/<id>.jpg`` first, written through a
        temporary file so a reader never sees a half-written image; the row is
        updated only once the file is in place.
        """
        self._ensure_person(name)
        person = self.person_by_name(name)
        if person is None:  # pragma: no cover - _ensure_person guarantees one
            raise ValueError(f"unknown person {name!r}")
        path = self.avatar_file(person)
        tmp = f"{path}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        # The same bytes, mirrored where the Home Assistant integration reads
        # them. The row is marked a photo only once both copies are in place.
        self._write_share_avatar(str(person["id"]), data)
        return self.set_avatar(name, kind="photo")

    def clear_avatar(self, name: str) -> int:
        """Back to the monogram, and away with the photo file."""
        return self.set_avatar(name, kind="monogram")

    def set_role(self, device_id: str, role: str) -> None:
        self._db.execute("UPDATE devices SET role = ? WHERE id = ?", (role, device_id))
        self._db.commit()

    def set_role_for_person(self, person: str, role: str) -> None:
        """A role belongs to the person, not to each of their phones."""
        self._db.execute("UPDATE devices SET role = ? WHERE person = ?", (role, person))
        self._db.commit()

    def replace_duplicates(self, device_id: str) -> None:
        """Drop older rows that are the same phone re-paired.

        Matched on name, model and person together, so two family members whose
        phones share a default name are never confused. An owner role is carried
        over to the surviving device.
        """
        row = self.device(device_id)
        if row is None or not row["device_model"] or not row["person"]:
            return
        duplicates = self._db.execute(
            "SELECT id, role FROM devices "
            "WHERE id != ? AND name = ? AND device_model = ? AND person = ? "
            "AND (role = 'guest') = (? = 'guest')",
            (device_id, row["name"], row["device_model"], row["person"], row["role"]),
        ).fetchall()
        if not duplicates:
            return
        if any(duplicate["role"] == "owner" for duplicate in duplicates):
            self.set_role(device_id, "owner")
        for duplicate in duplicates:
            self.remove_device(duplicate["id"])
        _LOGGER.info("replaced %d older row(s) for %s", len(duplicates), row["name"])

    def person_exists(self, person: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM devices WHERE person = ? LIMIT 1", (person,)
        ).fetchone()
        return row is not None

    def owner_devices(self, person: str | None = None) -> int:
        if person is None:
            row = self._db.execute(
                "SELECT COUNT(*) AS c FROM devices WHERE role = 'owner'"
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT COUNT(*) AS c FROM devices WHERE role = 'owner' AND person = ?",
                (person,),
            ).fetchone()
        return int(row["c"])

    def people(self) -> list[dict[str, Any]]:
        """People, each with their devices — the shape the Personer screen needs."""
        groups: dict[str, dict[str, Any]] = {}
        for row in self._db.execute("SELECT * FROM devices ORDER BY created"):
            person = str(row["person"] or "").strip()
            group = groups.get(person) if person else None
            if group is None:
                group = {
                    "name": person,
                    "role": row["role"],
                    "doors": _json_list(row["doors"]) or None,
                    "days": _json_list(row["days"]) or None,
                    "from_time": row["from_time"],
                    "to_time": row["to_time"],
                    "expires": row["expires"],
                    "devices": [],
                }
                groups[person or f"#{row['id']}"] = group
            elif row["role"] == "owner" or (row["role"] == "guest"
                                            and group["role"] == "user"):
                # A person's role is the strongest of their devices.
                group["role"] = row["role"]
            group["devices"].append({
                "id": row["id"],
                "name": row["name"],
                "person": row["person"],
                "role": row["role"],
                "device_model": row["device_model"],
                "device_os": row["device_os"],
                "created": row["created"],
            })
        people = [self._with_identity(group) for group in groups.values()]
        return sorted(
            people,
            key=lambda group: (not group["name"], group["name"] or group["devices"][0]["name"]),
        )

    def _with_identity(self, group: dict[str, Any]) -> dict[str, Any]:
        """Attach the stable id and avatar to a person group (name stays king)."""
        name = str(group.get("name") or "")
        person = self.person_by_name(name) if name else None
        group["id"] = person["id"] if person is not None else None
        group["avatar"] = self.avatar_descriptor(person)
        return group

    # -- the Personer screen: people, not only phones ------------------------
    def guest_life(self, person: str) -> sqlite3.Row | None:
        """A guest's life - doors, window, end date - whether or not they pair."""
        return self._db.execute(
            "SELECT * FROM guest_lives WHERE person = ?", (person,)
        ).fetchone()

    def set_guest_life(
        self, person: str, doors: list[str], days: list[int],
        from_time: str | None, to_time: str | None, expires: float | None,
    ) -> None:
        """Write a guest's life once, keyed by the person.

        This is what makes a guest exist before (and without) a phone: the row
        is the guest, and an invitation or a code made under Nycklar both leave
        one behind. Updating it never moves `created`.
        """
        self._ensure_person(person)
        self._db.execute(
            "INSERT INTO guest_lives "
            "(person, doors, days, from_time, to_time, expires, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(person) DO UPDATE SET doors = excluded.doors, "
            "days = excluded.days, from_time = excluded.from_time, "
            "to_time = excluded.to_time, expires = excluded.expires",
            (
                person, json.dumps(doors), json.dumps(days),
                from_time, to_time, expires, time.time(),
            ),
        )
        self._db.commit()

    def directory(self) -> list[dict[str, Any]]:
        """Everyone the Personer screen shows - people, not only their phones.

        Built from devices (family), guest lives (a guest exists from the moment
        their life is written, paired or not) and - for rows that predate guest
        lives - unredeemed guest invitations. The life is the source of truth
        for a guest's doors, window and end date; devices stay the rows beneath
        a person who has a phone.
        """
        groups: dict[str, dict[str, Any]] = {
            str(group.get("name") or ""): group for group in self.people()
        }
        for life in self._db.execute("SELECT * FROM guest_lives ORDER BY created"):
            name = str(life["person"] or "").strip()
            if not name:
                continue
            group = groups.get(name)
            if group is None:
                group = {
                    "name": name, "role": "guest", "doors": None, "days": None,
                    "from_time": None, "to_time": None, "expires": None,
                    "devices": [],
                }
                groups[name] = group
            elif group.get("role") != "guest":
                continue  # a family member with a stale life row is still family
            group.update({
                "doors": _json_list(life["doors"]) or None,
                "days": _json_list(life["days"]) or None,
                "from_time": life["from_time"],
                "to_time": life["to_time"],
                "expires": life["expires"],
            })
        for invite in self._db.execute(
            "SELECT * FROM invites WHERE used_by IS NULL AND role = 'guest'"
        ):
            name = str(invite["name"] or "").strip()
            if not name or name in groups:
                continue
            groups[name] = {
                "name": name, "role": "guest",
                "doors": _json_list(invite["doors"]) or None,
                "days": _json_list(invite["days"]) or None,
                "from_time": invite["from_time"], "to_time": invite["to_time"],
                "expires": invite["expires"], "devices": [],
            }
        for person in self._db.execute(
            "SELECT * FROM people WHERE visible = 1 ORDER BY name"
        ):
            name = str(person["name"] or "").strip()
            if not name or name in groups:
                continue
            groups[name] = {
                "name": name, "role": "user", "doors": None, "days": None,
                "from_time": None, "to_time": None, "expires": None,
                "devices": [], "access_only": True, "credentials": [],
            }
        people = [self._with_identity(group) for group in groups.values()]
        return sorted(
            people,
            key=lambda group: (not group["name"], group["name"] or ""),
        )

    def invites_for_person(self, person: str) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM invites WHERE name = ?", (person,)
        ).fetchall()

    def remove_guest(self, person: str) -> None:
        """Delete a guest who has no phone; the identity and photo go with it."""
        self._db.execute("DELETE FROM guest_lives WHERE person = ?", (person,))
        self._db.execute("DELETE FROM invites WHERE name = ?", (person,))
        self._db.execute("DELETE FROM presence WHERE person = ?", (person,))
        self._db.execute("DELETE FROM presence_wifi WHERE person = ?", (person,))
        self._db.commit()
        self._prune_person(person)

    # -- guest life: the person's own code slots -----------------------------
    def _all_guest_slots(self) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        for person, raw in self._guest_slots_raw().items():
            slots = _json_map(raw)
            if slots:
                result[str(person)] = slots
        return result

    def _guest_slots_raw(self) -> dict[str, Any]:
        raw = self.setting(_GUEST_SLOTS_KEY)
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _save_guest_slots(self, slots: dict[str, dict[str, int]]) -> None:
        self.set_setting(_GUEST_SLOTS_KEY, json.dumps(slots))

    def guest_slots(self, person: str) -> dict[str, int]:
        """The lock slots this person's guest codes live in, by door."""
        return dict(self._all_guest_slots().get(person, {}))

    def set_guest_slots(self, person: str, slots: dict[str, int]) -> None:
        if not person:
            return
        all_slots = self._all_guest_slots()
        clean = {str(door): int(slot) for door, slot in slots.items() if str(door)}
        if clean:
            all_slots[person] = clean
        else:
            all_slots.pop(person, None)
        self._save_guest_slots(all_slots)

    def rename_guest_slots(self, old: str, new: str) -> None:
        if not old or not new or old == new:
            return
        all_slots = self._all_guest_slots()
        moved = all_slots.pop(old, None)
        if moved:
            all_slots[new] = moved
            self._save_guest_slots(all_slots)

    def queue_guest_revocations(
        self, person: str, slots: set[tuple[str, int]], requested: float,
    ) -> None:
        """Spara återkallelsen innan vi släpper kopplingen till telefonen."""
        self._db.executemany(
            "INSERT INTO guest_revocations (person, door, slot, requested) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(person, door, slot) DO UPDATE SET requested = excluded.requested",
            ((person, door, slot, requested) for door, slot in sorted(slots)),
        )
        self._db.commit()

    def guest_revocations(self, person: str | None = None) -> list[sqlite3.Row]:
        if person is not None:
            return self._db.execute(
                "SELECT * FROM guest_revocations WHERE person = ? ORDER BY door, slot", (person,)
            ).fetchall()
        return self._db.execute(
            "SELECT * FROM guest_revocations ORDER BY requested, door, slot"
        ).fetchall()

    def finish_guest_revocation(self, row: sqlite3.Row) -> None:
        self._db.execute(
            "DELETE FROM guest_revocations WHERE person = ? AND door = ? AND slot = ?"
            " AND requested = ?",
            (row["person"], row["door"], row["slot"], row["requested"]),
        )
        self._db.commit()

    def set_guest_fields_for_person(
        self, person: str, doors: list[str], days: list[int],
        from_time: str | None, to_time: str | None, expires: float | None,
    ) -> None:
        """Move a whole guest life at once - every device, invite and the life."""
        self._ensure_person(person)
        values = (
            json.dumps(doors), json.dumps(days), from_time, to_time, expires,
        )
        self._db.execute(
            "UPDATE devices SET doors = ?, days = ?, from_time = ?, to_time = ?, "
            "expires = ? WHERE person = ?",
            (*values, person),
        )
        self._db.execute(
            "UPDATE invites SET doors = ?, days = ?, from_time = ?, to_time = ?, "
            "expires = ? WHERE name = ? AND used_by IS NULL",
            (*values, person),
        )
        self._db.execute(
            "INSERT INTO guest_lives "
            "(person, doors, days, from_time, to_time, expires, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(person) DO UPDATE SET doors = excluded.doors, "
            "days = excluded.days, from_time = excluded.from_time, "
            "to_time = excluded.to_time, expires = excluded.expires",
            (person, *values, time.time()),
        )
        self._db.commit()

    def rename_person(self, old: str, new: str) -> None:
        """A person is their name: every row that carried it carries the new one.

        The identity moves with the name — the id (and so the avatar and its
        photo) is untouched — so a rename never detaches an icon.
        """
        self._db.execute("UPDATE devices SET person = ? WHERE person = ?", (new, old))
        self._db.execute("UPDATE presence SET person = ? WHERE person = ?", (new, old))
        # The Wi-Fi reading follows the name too, and a merge onto a name that
        # already has one keeps the more recent sighting - never two rows.
        moved_wifi = self._db.execute(
            "SELECT seen, evidence FROM presence_wifi WHERE person = ?", (old,)
        ).fetchone()
        if moved_wifi is not None:
            self._db.execute("DELETE FROM presence_wifi WHERE person = ?", (old,))
            self._db.execute(
                "INSERT INTO presence_wifi (person, seen, evidence) VALUES (?, ?, ?) "
                "ON CONFLICT(person) DO UPDATE SET seen = MAX(seen, excluded.seen), "
                "evidence = CASE WHEN excluded.seen >= seen THEN excluded.evidence "
                "ELSE evidence END",
                (new, float(moved_wifi["seen"]), moved_wifi["evidence"]),
            )
        self._db.execute("UPDATE invites SET name = ? WHERE name = ?", (new, old))
        if self.guest_life(new) is None:
            self._db.execute(
                "UPDATE guest_lives SET person = ? WHERE person = ?", (new, old)
            )
        else:
            # A merge onto an existing guest: the established life wins.
            self._db.execute("DELETE FROM guest_lives WHERE person = ?", (old,))
        moved = self.person_by_name(old)
        taken = self.person_by_name(new)
        if moved is not None and taken is None:
            self._db.execute("UPDATE people SET name = ? WHERE id = ?", (new, moved["id"]))
        elif moved is not None and taken is not None and moved["id"] != taken["id"]:
            # A merge onto a name that already has an identity: keep the
            # established row and drop the other one, photo included.
            self._remove_avatar_file(str(moved["id"]))
            self._db.execute("DELETE FROM people WHERE id = ?", (moved["id"],))
        elif moved is None:
            self._ensure_person(new)
        self._db.commit()

    def other_device_count(self, person: str, device_id: str) -> int:
        """How many of this person's devices are not ``device_id``."""
        row = self._db.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE person = ? AND id != ?",
            (person, device_id),
        ).fetchone()
        return int(row["c"])

    def add_guest(self, device_id: str, name: str, doors: list[str],
                  expires: float) -> None:
        self.add_invited(device_id, name, "guest", doors, [], None, None, expires,
                         person=name)

    def add_invited(self, device_id: str, name: str, role: str, doors: list[str],
                    days: list[int], from_time: str | None, to_time: str | None,
                    expires: float | None, person: str | None = None) -> None:
        """A device created from an owner's invitation (a family member or guest).

        The person may be unknown: a family member sets their own name once their
        phone is paired.
        """
        if person:
            self._ensure_person(person)
        self._db.execute(
            "INSERT OR REPLACE INTO devices "
            "(id, name, person, role, doors, days, from_time, to_time, expires, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (device_id, name, person, role, json.dumps(doors), json.dumps(days),
             from_time, to_time, expires, time.time()),
        )
        self._db.commit()

    # -- invitations (a device is created by the owner in advance) -----------
    def add_invite(self, code: str, name: str, role: str, doors: list[str],
                   days: list[int], from_time: str | None, to_time: str | None,
                   expires: float, slots: dict[str, int] | None = None) -> None:
        """Record an owner's invitation.

        ``slots`` maps each door to the lock slot a matching guest code was
        written to, so the codes can be revoked with the guest. The code itself
        is never stored — only the slot number.
        """
        self._db.execute(
            "INSERT OR REPLACE INTO invites "
            "(code, name, role, doors, days, from_time, to_time, expires, created, slots) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (code, name, role, json.dumps(doors), json.dumps(days),
             from_time, to_time, expires, time.time(),
             json.dumps(slots) if slots else None),
        )
        self._db.commit()

    def invite(self, code: str) -> sqlite3.Row | None:
        return self._db.execute("SELECT * FROM invites WHERE code = ?", (code,)).fetchone()

    def invite_for_device(self, device_id: str) -> sqlite3.Row | None:
        """The invitation a device was created from, if any."""
        return self._db.execute(
            "SELECT * FROM invites WHERE used_by = ?", (device_id,)
        ).fetchone()

    def clear_invite_slots(self, code: str) -> None:
        """Forget an invitation's lock slots once their codes are revoked.

        Cleared after the attempt, not before: this is what keeps a guest's
        revocation (or a refusal at expiry) from being retried on every request.
        """
        self._db.execute("UPDATE invites SET slots = NULL WHERE code = ?", (code,))
        self._db.commit()

    def use_invite(self, code: str, device_id: str) -> None:
        self._db.execute("UPDATE invites SET used_by = ? WHERE code = ?", (device_id, code))
        self._db.commit()

    def owner_count(self) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE role = 'owner'"
        ).fetchone()
        return int(row["c"])

    def ensure_owner(self) -> None:
        """Every install needs an owner: promote the oldest device if none is."""
        if self.owner_count() > 0:
            return
        row = self._db.execute(
            "SELECT id FROM devices ORDER BY created LIMIT 1"
        ).fetchone()
        if row is not None:
            self.set_role(row["id"], "owner")

    def set_apns(self, device_id: str, apns_token: str, person: str | None,
                 prefs: dict[str, Any], env: str = "production") -> None:
        # An empty person never wipes a known one (an invitation may have named
        # this person already).
        row = self.device(device_id)
        old = str(row["person"]) if row is not None and row["person"] else ""
        new = str(person or "")
        if new and new != old:
            # A rename is the *same* device row carrying a new name. When this
            # was the old name's last device and the new name is fresh, the
            # identity moves with it, so the avatar never detaches. Otherwise a
            # genuinely new person is minted.
            if old and not self.other_device_count(old, device_id) \
                    and self.person_by_name(new) is None:
                self.rename_person(old, new)
            else:
                self._ensure_person(new)
        self._db.execute(
            "UPDATE devices SET apns_token = ?, "
            "person = COALESCE(NULLIF(?, ''), person), prefs = ?, apns_env = ? WHERE id = ?",
            (apns_token, person, json.dumps(prefs), env, device_id),
        )
        self._db.commit()

    def disable_apns(self, device_id: str) -> None:
        """Drop a device's push token after Apple says it is dead.

        The device keeps its pairing token, so the app can re-register a fresh
        APNs token on its next launch — it just gets no pushes until then.
        """
        self._db.execute(
            "UPDATE devices SET apns_token = NULL WHERE id = ?", (device_id,)
        )
        self._db.commit()

    def device(self, device_id: str) -> sqlite3.Row | None:
        return self._db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()

    def devices(self) -> list[sqlite3.Row]:
        return list(self._db.execute("SELECT * FROM devices"))

    # -- door nodes (proximity) --------------------------------------------
    def upsert_node(
        self, door_id: str, name: str, pubkey: str, *, enabled: bool = True
    ) -> None:
        """Register (or re-key) a door node. The door is never re-minted."""
        self._db.execute(
            "INSERT INTO door_nodes (door_id, name, pubkey, enabled, created) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(door_id) DO UPDATE SET name = excluded.name, "
            "pubkey = excluded.pubkey, enabled = excluded.enabled",
            (door_id, name, pubkey, 1 if enabled else 0, time.time()),
        )
        self._db.commit()

    def node(self, door_id: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM door_nodes WHERE door_id = ?", (door_id,)
        ).fetchone()

    def nodes(self) -> list[sqlite3.Row]:
        return list(self._db.execute("SELECT * FROM door_nodes ORDER BY name"))

    def set_node_enabled(self, door_id: str, enabled: bool) -> bool:
        cur = self._db.execute(
            "UPDATE door_nodes SET enabled = ? WHERE door_id = ?",
            (1 if enabled else 0, door_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def set_device_key(self, device_id: str, pubkey: str) -> None:
        self._db.execute(
            "INSERT INTO device_keys (device_id, pubkey, created) VALUES (?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET pubkey = excluded.pubkey",
            (device_id, pubkey, time.time()),
        )
        self._db.commit()

    def device_key(self, device_id: str) -> str | None:
        row = self._db.execute(
            "SELECT pubkey FROM device_keys WHERE device_id = ?", (device_id,)
        ).fetchone()
        return str(row["pubkey"]) if row else None

    def remember_offer(
        self,
        door_id: str,
        epoch: str,
        counter: int,
        device_id: str,
        *,
        accepted: bool,
        reason: str | None = None,
        ts: float | None = None,
    ) -> bool:
        """Record an offer. True when it is new — a repeated counter is a replay.

        The primary key does the work: an offer can be recorded once, however
        many times it is posted. ``reason`` is kept so a refusal is auditable.
        """
        moment = time.time() if ts is None else ts
        cur = self._db.execute(
            "INSERT OR IGNORE INTO proximity_offers "
            "(door_id, node_epoch, counter, device_id, ts, accepted, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (door_id, epoch, counter, device_id, moment, 1 if accepted else 0, reason),
        )
        self._db.commit()
        return cur.rowcount == 1

    def mark_offer(
        self,
        door_id: str,
        epoch: str,
        counter: int,
        *,
        accepted: bool,
        reason: str | None = None,
    ) -> None:
        """Settle an already-recorded offer: allowed, or refused with a reason.

        The row exists before policy runs, so a refusal still burns the offer —
        an offer is single-use even when the answer is no.
        """
        self._db.execute(
            "UPDATE proximity_offers SET accepted = ?, reason = ? "
            "WHERE door_id = ? AND node_epoch = ? AND counter = ?",
            (1 if accepted else 0, reason, door_id, epoch, counter),
        )
        self._db.commit()

    def last_proximity_unlock(self, device_id: str, door_id: str) -> float | None:
        row = self._db.execute(
            "SELECT MAX(ts) AS ts FROM proximity_offers "
            "WHERE accepted = 1 AND device_id = ? AND door_id = ?",
            (device_id, door_id),
        ).fetchone()
        return float(row["ts"]) if row and row["ts"] is not None else None

    def prune_proximity(self, before: float) -> None:
        self._db.execute("DELETE FROM proximity_offers WHERE ts < ?", (before,))
        self._db.commit()

    def add_rssi(
        self, device_id: str, node: str | None, samples: list[tuple[int, float]]
    ) -> int:
        """Keep a phone's walking samples; they are a measurement, not state."""
        rows = [
            (device_id, node, int(rssi), float(ts))
            for rssi, ts in samples[:500]
            if -120 < int(rssi) < 0
        ]
        if not rows:
            return 0
        self._db.executemany(
            "INSERT INTO rssi_samples (device_id, node, rssi, ts) VALUES (?, ?, ?, ?)",
            rows,
        )
        self._db.commit()
        return len(rows)

    def prune_rssi(self, before: float) -> None:
        self._db.execute("DELETE FROM rssi_samples WHERE ts < ?", (before,))
        self._db.commit()

    def remove_device(self, device_id: str) -> None:
        row = self.device(device_id)
        self._db.execute("DELETE FROM devices WHERE id = ?", (device_id,))
        self._db.commit()
        if row is not None and row["person"]:
            self._prune_person(str(row["person"]))

    def _prune_person(self, name: str) -> None:
        """A person goes with their last device: identity and photo together."""
        if not name:
            return
        count = self._db.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE person = ?", (name,)
        ).fetchone()
        if int(count["c"]) > 0:
            return
        self._db.execute("DELETE FROM guest_lives WHERE person = ?", (name,))
        # A Wi-Fi reading belongs to the person, not to the phone: with their
        # last device gone there is nobody left to be at home.
        self._db.execute("DELETE FROM presence_wifi WHERE person = ?", (name,))
        person = self.person_by_name(name)
        if person is None:
            self._db.commit()
            return
        self._remove_avatar_file(str(person["id"]))
        self._db.execute("DELETE FROM people WHERE id = ?", (person["id"],))
        self._db.commit()

    # -- live activities ----------------------------------------------------
    def set_live_start_token(self, device_id: str, token: str) -> None:
        """A device's push-to-start token, used to start an activity headlessly."""
        self._db.execute(
            "UPDATE devices SET live_start_token = ? WHERE id = ?", (token, device_id)
        )
        self._db.commit()

    def live_activities(self, door: str) -> list[sqlite3.Row]:
        return list(
            self._db.execute(
                "SELECT * FROM live_activities WHERE door = ? ORDER BY started DESC", (door,)
            )
        )

    def set_live_activity(self, device_id: str, door: str, token: str) -> None:
        """Record the per-activity update token the app reported."""
        self._db.execute(
            "INSERT INTO live_activities (device, door, token, started) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(device, door) DO UPDATE SET token = excluded.token",
            (device_id, door, token, time.time()),
        )
        self._db.commit()

    def touch_live_start(self, device_id: str, door: str) -> None:
        """Note that a push-to-start was sent, before the app reports a token."""
        self._db.execute(
            "INSERT OR IGNORE INTO live_activities (device, door, token, started) "
            "VALUES (?, ?, NULL, ?)",
            (device_id, door, time.time()),
        )
        self._db.commit()

    def drop_live_activity(self, device_id: str, door: str) -> None:
        self._db.execute(
            "DELETE FROM live_activities WHERE device = ? AND door = ?", (device_id, door)
        )
        self._db.commit()

    # -- energy activities (one per device: the cheapest window) ------------
    def set_live_energy_start_token(self, device_id: str, token: str) -> None:
        """A device's push-to-start token for the energy Live Activity."""
        self._db.execute(
            "UPDATE devices SET live_energy_start_token = ? WHERE id = ?", (token, device_id)
        )
        self._db.commit()

    def energy_activities(self) -> list[sqlite3.Row]:
        return list(self._db.execute("SELECT * FROM energy_activities"))

    def set_energy_activity(self, device_id: str, token: str) -> None:
        """Record the per-activity update token the app reported."""
        self._db.execute(
            "INSERT INTO energy_activities (device, token, started) VALUES (?, ?, ?) "
            "ON CONFLICT(device) DO UPDATE SET token = excluded.token",
            (device_id, token, time.time()),
        )
        self._db.commit()

    def touch_energy_start(self, device_id: str) -> None:
        """Note that a push-to-start was sent, before the app reports a token."""
        self._db.execute(
            "INSERT OR IGNORE INTO energy_activities (device, token, started) "
            "VALUES (?, NULL, ?)",
            (device_id, time.time()),
        )
        self._db.commit()

    def drop_energy_activity(self, device_id: str) -> None:
        self._db.execute(
            "DELETE FROM energy_activities WHERE device = ?", (device_id,)
        )
        self._db.commit()

    def set_live_waste_start_token(self, device_id: str, token: str) -> None:
        """A device's push-to-start token for the bins Live Activity."""
        self._db.execute(
            "UPDATE devices SET live_waste_start_token = ? WHERE id = ?", (token, device_id)
        )
        self._db.commit()

    def waste_activities(self) -> list[sqlite3.Row]:
        return list(self._db.execute("SELECT * FROM waste_activities"))

    def set_waste_activity(self, device_id: str, token: str) -> None:
        """Record the per-activity token the app reported, so it can be ended."""
        self._db.execute(
            "INSERT INTO waste_activities (device, token, started) VALUES (?, ?, ?) "
            "ON CONFLICT(device) DO UPDATE SET token = excluded.token",
            (device_id, token, time.time()),
        )
        self._db.commit()

    def touch_waste_start(self, device_id: str) -> None:
        """Note that a push-to-start was sent, before the app reports a token."""
        self._db.execute(
            "INSERT OR IGNORE INTO waste_activities (device, token, started) VALUES (?, NULL, ?)",
            (device_id, time.time()),
        )
        self._db.commit()

    def drop_waste_activity(self, device_id: str) -> None:
        self._db.execute("DELETE FROM waste_activities WHERE device = ?", (device_id,))
        self._db.commit()

    # -- events -------------------------------------------------------------
    def add_event(self, event: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO events "
            "(id, ts, door, person, slot, action, source, method, door_open) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event["id"], event["ts"], event["door"], event.get("person"),
                event.get("slot"), event["action"], event["source"],
                event.get("method"), None if event.get("door_open") is None else int(event["door_open"]),
            ),
        )
        # keep the cache bounded
        self._db.execute(
            "DELETE FROM events WHERE id NOT IN "
            f"(SELECT id FROM events ORDER BY ts DESC LIMIT {EVENTS_MAX})"
        )
        self._db.commit()

    def events(self, *, since: float | None = None, before: float | None = None,
               door: str | None = None, person: str | None = None,
               limit: int = EVENTS_MAX,
               exclude_doors: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """The newest matching events, oldest first for display.

        The window is taken from the *newest* end: when more rows match than
        ``limit``, the oldest are dropped, never the newest. A client that reads
        the journal in a single call therefore always sees the latest event -
        the bug this replaces returned the oldest window and silently froze
        history once the journal outgrew the default.

        ``since`` is inclusive (``ts >= since``); ``before`` is the cursor for
        paging older history (``ts < before``). The result is reversed back to
        ascending order, which is what the app and the docs expect.
        """
        q = "SELECT * FROM events"
        where: list[str] = []
        args: list[Any] = []
        if since is not None:
            where.append("ts >= ?")
            args.append(since)
        if before is not None:
            where.append("ts < ?")
            args.append(before)
        if door:
            where.append("door = ?")
            args.append(door)
        if exclude_doors:
            placeholders = ", ".join("?" for _ in exclude_doors)
            where.append(f"door NOT IN ({placeholders})")
            args.extend(exclude_doors)
        if person:
            where.append("person = ?")
            args.append(person)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        rows = self._db.execute(q, args).fetchall()
        return [_row(row) for row in reversed(rows)]

    def last_event_at(self) -> float | None:
        """When the newest event arrived, or None on an empty journal.

        The journal's pulse, surfaced by ``/health`` and the MQTT relay-state
        document so "is the journal still receiving?" is answerable from
        outside the relay.
        """
        row = self._db.execute("SELECT MAX(ts) AS ts FROM events").fetchone()
        return None if row is None or row["ts"] is None else float(row["ts"])

    def event_count(self) -> int:
        """How many events the relay currently holds (its bounded cache)."""
        row = self._db.execute("SELECT COUNT(*) AS c FROM events").fetchone()
        return int(row["c"])

    def last_event(self, door: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM events WHERE door = ? ORDER BY ts DESC LIMIT 1", (door,)
        ).fetchone()
        return None if row is None else _row(row)

    def last_seen(self, person: str) -> float | None:
        """When this person was last behind an attributed lock event.

        The relay keeps no per-device clock, so this is the person's own last
        activity; the bridge shows it on each of their devices. None means the
        relay has never attributed anything to them.
        """
        row = self._db.execute(
            "SELECT MAX(ts) AS ts FROM events WHERE person = ?", (person,)
        ).fetchone()
        return None if row is None or row["ts"] is None else float(row["ts"])

    def event_persons(self) -> list[str]:
        """Every person name the event history has attributed something to.

        The bridge uses this once, to seed its published-slug registry on an
        install that predates it: a person renamed in the app left the old name
        only in this history, and the old retained discovery must be withdrawn.
        It is a read of history, never a rewrite of it.
        """
        return [
            str(row["person"])
            for row in self._db.execute(
                "SELECT DISTINCT person FROM events "
                "WHERE person IS NOT NULL AND person != '' ORDER BY person"
            )
        ]

    def presence(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Each person's presence, from their geofence and the home network.

        Two independent things can say someone is home, and each has its own
        shelf life.

        The geofence is the phone's own account: an enter/exit report, with a
        ``home`` trusted for ``_PRESENCE_TTL``. Once that window has passed the
        person reads as away again, with the time of the last confirmed home
        kept in ``last_home`` (what the app can show as "senast hemma"). An
        ``away`` never expires - it stays until a later report - because away is
        not a claim that needs a clock.

        A Wi-Fi reading is the house's own account: the router saw the phone, or
        the phone's SSID sensor named the home network. It is trusted for
        ``_WIFI_TTL`` and arrives as ``source: "wifi"``. It is checked first,
        because it is the most immediate truth there is - and it can only ever
        confirm, never deny: the relay records no "not on Wi-Fi", so a phone that
        slept its radio is simply silent, not away.

        An unlock is a hint that travels with ``source: "lock"``: it can keep a
        home that has just lapsed for ``_UNLOCK_HINT``, but it never sets presence
        on its own, never flips an explicit away back to home, and never lasts the
        hours a geofence does. A person the relay has never heard from has no
        presence at all - the board never guesses.
        """
        moment = time.time() if now is None else now
        latest_unlock: dict[str, float] = {}
        for row in self._db.execute(
            "SELECT person, MAX(ts) AS ts FROM events "
            "WHERE person IS NOT NULL AND action = 'unlock' GROUP BY person"
        ):
            latest_unlock[str(row["person"])] = float(row["ts"])

        wifi: dict[str, tuple[float, str | None]] = {
            str(row["person"]): (float(row["seen"]), row["evidence"])
            for row in self._db.execute("SELECT person, seen, evidence FROM presence_wifi")
        }
        rows = {
            str(row["person"]): row
            for row in self._db.execute(
                "SELECT person, state, updated, last_home FROM presence"
            )
        }

        result: dict[str, dict[str, Any]] = {}
        for person in set(rows) | set(wifi):
            row = rows.get(person)
            seen, evidence = wifi.get(person, (None, None))
            state = str(row["state"]) if row is not None else ""
            updated = float(row["updated"]) if row is not None else None
            recorded = row["last_home"] if row is not None else None
            last_home = float(recorded) if recorded is not None else (
                updated if state == "home" else None
            )
            if seen is not None and moment - seen <= self._wifi_window:
                # The house just saw the phone. This outranks a geofence away
                # that is minutes old, because GPS at the edge of the zone is
                # the thing that flickers, and the router is not.
                result[person] = {
                    "state": "home", "source": "wifi", "at": seen,
                    "evidence": evidence,
                    "last_home": seen if last_home is None else max(last_home, seen),
                    "stale": False,
                }
                continue
            if row is None:
                # Only ever seen on Wi-Fi, and that reading has lapsed: there is
                # nothing to say. Silence is not an away.
                continue
            if state == "home" and moment - updated > _PRESENCE_TTL:
                unlock_at = latest_unlock.get(person)
                if unlock_at is not None and moment - unlock_at <= _UNLOCK_HINT:
                    # The geofence home has lapsed; a recent unlock is all that
                    # still holds it, so it is tagged as the hint it is.
                    result[person] = {
                        "state": "home", "source": "lock", "at": unlock_at,
                        "last_home": last_home, "stale": False,
                    }
                    continue
                # Nothing has confirmed this home within its shelf life: it is
                # no longer home, but the last known state and its time remain.
                result[person] = {
                    "state": "away", "source": "geofence", "at": updated,
                    "last_home": last_home, "stale": True,
                }
                continue
            result[person] = {
                "state": state, "source": "geofence", "at": updated,
                "last_home": last_home, "stale": False,
            }
        return result

    def set_presence(self, person: str, state: str) -> None:
        """Record a phone's geofence report, keeping the last confirmed home.

        ``last_home`` only ever moves forward on a home report, so a later away
        does not erase when the person was last actually at home.
        """
        now = time.time()
        # Every presence name is a person: keeping the identity in step here
        # means a rename can never find a presence row with no people row.
        self._ensure_person(person)
        self._db.execute(
            "INSERT INTO presence (person, state, updated, last_home) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(person) DO UPDATE SET state = excluded.state, "
            "updated = excluded.updated, "
            "last_home = CASE WHEN excluded.state = 'home' THEN excluded.updated "
            "ELSE presence.last_home END",
            (person, state, now, now if state == "home" else None),
        )
        self._db.commit()

    def note_wifi(self, person: str, *, evidence: str | None = None,
                  at: float | None = None) -> None:
        """Record that this person's phone was seen on the home network.

        Only a *home* reading ever reaches here. The relay deliberately keeps no
        row for "not on Wi-Fi": a phone with its radio asleep is not evidence of
        being away, so there is nothing to record and nothing to expire.
        """
        moment = time.time() if at is None else at
        # Every reading is a person: same identity rule as set_presence, so a
        # rename can never leave a Wi-Fi row with no people row.
        self._ensure_person(person)
        kept = self._db.execute(
            "SELECT seen, evidence FROM presence_wifi WHERE person = ?", (person,)
        ).fetchone()
        if kept is not None:
            if float(kept["seen"]) > moment:
                return
            # At the same moment a router's sighting outranks an SSID name: the
            # router cannot be wrong about the phone, and the row should say the
            # stronger thing.
            if (float(kept["seen"]) == moment
                    and _EVIDENCE_RANK.get(str(kept["evidence"]), 0)
                    > _EVIDENCE_RANK.get(str(evidence), 0)):
                return
        self._db.execute(
            "INSERT OR REPLACE INTO presence_wifi (person, seen, evidence) "
            "VALUES (?, ?, ?)",
            (person, moment, evidence),
        )
        self._db.commit()

    # -- settings -----------------------------------------------------------
    def set_setting(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value)
        )
        self._db.commit()

    def setting(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])
