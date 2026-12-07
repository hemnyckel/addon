from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.config import Door
from app.main import create_app
from app.store import EVENTS_MAX


def test_http_surface(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk

        # Health is open, at the root (for probes) and under /api.
        for path in ("/health", "/api/health"):
            health = client.get(path)
            assert health.status_code == 200
            assert health.json()["apns"] is True  # the test config has a key

        # Everything else needs a paired device, and lives under /api.
        assert client.get("/api/state").status_code == 401

        hmk.store.add_device("dev1", "Claes' iPhone")
        auth = {"Authorization": "Bearer dev1"}

        # Register with a sandbox device (a debug build).
        registered = client.post(
            "/api/register",
            headers=auth,
            json={"apns_token": "abc", "person": "claes", "apns_env": "sandbox", "prefs": {}},
        )
        assert registered.json() == {"ok": True}
        assert hmk.store.device("dev1")["apns_env"] == "development"

        state = client.get("/api/state", headers=auth)
        assert state.status_code == 200
        body = state.json()
        assert body["relay"] == {"online": True, "apns": True}
        assert [d["id"] for d in body["doors"]] == ["front"]

        # Live Activities: push-to-start token, per-activity token, and cleanup.
        assert client.post("/api/live/start-token", headers=auth,
                           json={"apns_token": "start"}).json() == {"ok": True}
        assert hmk.store.device("dev1")["live_start_token"] == "start"
        assert client.post("/api/live/activity", headers=auth,
                           json={"door": "front", "apns_token": "act"}).json() == {"ok": True}
        assert hmk.store.live_activities("front")[0]["token"] == "act"
        assert client.post("/api/live/activity", headers=auth,
                           json={"door": "back", "apns_token": "x"}).status_code == 400
        assert client.delete("/api/live/activity?door=front", headers=auth).json() == {"ok": True}
        assert hmk.store.live_activities("front") == []


def test_pair_with_a_bad_code_is_rejected(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/pair", json={"code": "NOPE", "name": "x"}).status_code == 401


def test_pairing_is_rate_limited(cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_PAIR_MAX_ATTEMPTS", 3)
    app = create_app(cfg)
    with TestClient(app) as client:
        for _ in range(3):
            assert client.post("/api/pair", json={"code": "NOPE", "name": "x"}).status_code == 401
        assert client.post("/api/pair", json={"code": "NOPE", "name": "x"}).status_code == 429


def test_an_owner_can_mint_a_pairing_code(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = client.post("/api/pair",
                            json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]
        user = client.post("/api/pair",
                           json={"code": hmk.pair_code, "name": "User"}).json()["device_token"]

        # Only an owner may mint a code.
        assert client.post("/api/pair-code",
                           headers={"Authorization": f"Bearer {user}"}).status_code == 403

        minted = client.post("/api/pair-code", headers={"Authorization": f"Bearer {owner}"}).json()
        assert minted["expires_in"] == 600

        # …and it really pairs the next device.
        assert client.post("/api/pair",
                           json={"code": minted["code"], "name": "iPad"}).status_code == 200


def test_the_first_device_is_the_owner_and_manages_people(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk

        first = client.post("/api/pair",
                            json={"code": hmk.pair_code, "name": "First"}).json()["device_token"]
        second = client.post("/api/pair",
                             json={"code": hmk.pair_code, "name": "Second"}).json()["device_token"]
        assert hmk.store.device(first)["role"] == "owner"
        assert hmk.store.device(second)["role"] == "user"

        owner = {"Authorization": f"Bearer {first}"}
        user = {"Authorization": f"Bearer {second}"}

        # The caller's role comes with the state, so the app can adapt.
        assert client.get("/api/state", headers=owner).json()["role"] == "owner"
        assert client.get("/api/state", headers=user).json()["role"] == "user"

        # Only an owner may see the family.
        assert client.get("/api/devices", headers=user).status_code == 403
        names = {d["name"] for d in client.get("/api/devices", headers=owner).json()["devices"]}
        assert names == {"First", "Second"}

        # The owner promotes the second device...
        assert client.post(f"/api/devices/{second}/role", headers=owner,
                           json={"role": "owner"}).json() == {"ok": True}
        assert hmk.store.device(second)["role"] == "owner"

        # ...then the first may step down, leaving a single owner...
        assert client.post(f"/api/devices/{first}/role", headers=user,
                           json={"role": "user"}).json() == {"ok": True}

        # ...and the last owner cannot be demoted.
        assert client.post(f"/api/devices/{second}/role", headers=user,
                           json={"role": "user"}).status_code == 409

        # An unknown role is rejected.
        assert client.post(f"/api/devices/{second}/role", headers=user,
                           json={"role": "king"}).status_code == 400


def test_a_person_registers_even_without_a_push_token(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        hmk.store.add_device("dev1", "iPhone")
        auth = {"Authorization": "Bearer dev1"}

        # No push (a simulator): the relay still learns who this device is, so it
        # can attribute app-initiated lock/unlock.
        assert client.post("/api/register", headers=auth,
                           json={"apns_token": "", "person": "claes"}).json() == {"ok": True}

        device = hmk.store.device("dev1")
        assert device["person"] == "claes"
        assert not device["apns_token"]


# -- guests: a role, a window and chosen doors -------------------------------

def two_door_cfg(cfg):
    cfg.doors.append(Door(id="back", name="Källardörren", lock_entity="lock.back"))
    return cfg


def test_a_phone_reports_presence_and_the_owner_sets_home(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}

        # Without a person the report is ignored, not an error.
        assert client.post("/api/presence", headers=owner,
                           json={"state": "home"}).json() == {"ok": True, "ignored": "no person"}

        client.post("/api/register", headers=owner, json={"apns_token": "", "person": "Claes"})
        assert client.post("/api/presence", headers=owner,
                           json={"state": "away"}).json() == {"ok": True}
        assert hmk.store.presence().get("Claes", {}).get("state") == "away"
        assert client.post("/api/presence", headers=owner,
                           json={"state": "maybe"}).status_code == 400

        # The owner sets home; every device gets it with its state.
        assert client.post("/api/settings/home", headers=owner,
                           json={"lat": 59.33, "lon": 18.06, "radius": 150}
                           ).json() == {"ok": True, "radius": 150}
        assert client.get("/api/state", headers=owner).json()["home"] == {
            "lat": 59.33, "lon": 18.06, "radius": 150,
        }


def test_a_stale_home_is_not_home_on_the_board(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}
        client.post("/api/register", headers=owner,
                    json={"apns_token": "", "person": "Isabelle"})
        client.post("/api/presence", headers=owner, json={"state": "home"})

        # The same row hours later must stop reading as home, and still say when
        # she was last actually there.
        old = time.time() - 6 * 3600
        hmk.store._db.execute(
            "UPDATE presence SET updated = ?, last_home = ? WHERE person = 'Isabelle'",
            (old, old),
        )
        presence = client.get("/api/state", headers=owner).json()["presence"]["Isabelle"]
        assert presence["state"] == "away"
        assert presence["stale"] is True
        assert presence["last_home"] == old


def test_only_the_owner_sets_home(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "O"}).json()["device_token"]}
        user = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "U"}).json()["device_token"]}

        assert client.post("/api/settings/home", headers=user,
                           json={"lat": 1, "lon": 2}).status_code == 403
        assert client.post("/api/settings/home", headers=owner,
                           json={"lat": 999, "lon": 2}).status_code == 400


def test_a_family_member_invitation_makes_a_user(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}

        invite = client.post("/api/invites", headers=owner, json={
            "name": "Elsa", "role": "user", "expires_at": time.time() + 3600,
        }).json()
        assert invite["role"] == "user"

        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "Elsas iPhone"}).json()["device_token"]
        row = hmk.store.device(token)
        assert row["role"] == "user"
        assert row["name"] == "Elsas iPhone"  # the phone names itself
        assert row["person"] == "Elsa"        # the invitation names the person
        assert not row["expires"]             # permanent
        assert client.get("/api/state",
                          headers={"Authorization": f"Bearer {token}"}).json()["role"] == "user"


def test_a_guest_schedule_is_enforced(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}

        today = time.localtime().tm_wday + 1          # ISO weekday
        other = 1 if today != 1 else 2
        invite = client.post("/api/invites", headers=owner, json={
            "name": "Städ", "role": "guest", "doors": ["front"],
            "days": [other], "expires_at": time.time() + 3600,
        }).json()
        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "Städ"}).json()["device_token"]
        assert hmk.store.device(token)["days"] == f"[{other}]"

        # Today is not an allowed day. The guest can read their state (so the app
        # can explain), but acting is refused.
        auth = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/state", headers=auth).status_code == 200
        assert client.get("/api/state", headers=auth).json()["schedule"]["days"] == [other]
        refused = client.post("/api/action", headers=auth,
                              json={"door": "front", "action": "unlock"})
        assert refused.status_code == 403
        assert refused.json()["detail"] == "outside the guest's hours"


def test_a_guest_time_window_is_enforced(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}

        later = datetime.now() + timedelta(hours=3)
        invite = client.post("/api/invites", headers=owner, json={
            "name": "Städ", "role": "guest", "doors": ["front"],
            "from_time": later.strftime("%H:00"), "to_time": later.strftime("%H:01"),
            "expires_at": time.time() + 3600,
        }).json()
        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "Städ"}).json()["device_token"]

        refused = client.post("/api/action", headers={"Authorization": f"Bearer {token}"},
                              json={"door": "front", "action": "unlock"})
        assert refused.status_code == 403
        assert refused.json()["detail"] == "outside the guest's hours"


def test_people_group_devices_and_set_a_role_once(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Pappas iPhone"}).json()["device_token"]}
        client.post("/api/register", headers=owner, json={"apns_token": "", "person": "Pappa"})

        # Ägaren kopplar båda telefonerna till samma person med namngivna inbjudningar.
        for name in ("Elsas iPhone", "Elsas iPad"):
            invite = client.post("/api/invites", headers=owner,
                                 json={"name": "Elsa", "role": "user",
                                       "expires_at": time.time() + 3600}).json()
            token = client.post("/api/pair",
                                json={"code": invite["code"], "name": name}).json()["device_token"]
            client.post("/api/register", headers={"Authorization": f"Bearer {token}"},
                        json={"apns_token": "", "person": "Elsa"})

        people = client.get("/api/people", headers=owner).json()["people"]
        elsa = next(p for p in people if p["name"] == "Elsa")
        assert [d["name"] for d in elsa["devices"]] == ["Elsas iPhone", "Elsas iPad"]
        assert elsa["role"] == "user"

        # The role is set once for the person, and the last owner is protected.
        assert client.post("/api/people/Pappa/role", headers=owner,
                           json={"role": "user"}).status_code == 409

        assert client.post("/api/people/Elsa/role", headers=owner,
                           json={"role": "owner"}).json() == {"ok": True}
        assert all(hmk.store.device(d["id"])["role"] == "owner" for d in elsa["devices"])

        # With two owners, one may step down.
        assert client.post("/api/people/Pappa/role", headers=owner,
                           json={"role": "user"}).json() == {"ok": True}


def test_re_pairing_the_same_phone_replaces_its_old_row(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Pappas iPhone"}).json()["device_token"]}
        device = {"model": "iPhone", "os": "iOS 26.0"}
        client.post("/api/register", headers=owner,
                    json={"apns_token": "", "person": "Pappa", "device": device})

        # The same phone pairs again (a reinstall, a re-connect).
        invite = client.post("/api/invites", headers=owner,
                             json={"name": "Pappa", "role": "user",
                                   "expires_at": time.time() + 3600}).json()
        again = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": invite["code"], "name": "Pappas iPhone"}).json()["device_token"]}
        client.post("/api/register", headers=again,
                    json={"apns_token": "", "person": "Pappa", "device": device})

        people = client.get("/api/people", headers=again).json()["people"]
        pappa = next(p for p in people if p["name"] == "Pappa")
        assert len(pappa["devices"]) == 1                      # replaced, not added
        assert pappa["role"] == "owner"                        # the role survived
        assert pappa["devices"][0]["id"] == again["Authorization"].removeprefix("Bearer ")
        # …and the replaced device's token is gone with it.
        assert client.get("/api/state", headers=owner).status_code == 401


def test_a_nameless_family_invitation_is_fine(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}

        invite = client.post("/api/invites", headers=owner, json={
            "role": "user", "expires_at": time.time() + 3600,
        }).json()

        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "Elsas iPhone"}).json()["device_token"]
        row = hmk.store.device(token)
        assert row["role"] == "user"
        assert row["name"] == "Elsas iPhone"   # the phone names itself
        assert not row["person"]               # she sets her own name later


def test_the_device_identifies_itself_without_wiping_a_person(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}
        invite = client.post("/api/invites", headers=owner, json={
            "name": "Elsa", "role": "user", "expires_at": time.time() + 3600,
        }).json()
        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "x"}).json()["device_token"]
        auth = {"Authorization": f"Bearer {token}"}

        # An empty person on register must not wipe the one the invitation set…
        client.post("/api/register", headers=auth, json={
            "apns_token": "", "person": "",
            "device": {"model": "iPhone", "os": "iOS 26.0"},
        })
        row = hmk.store.device(token)
        assert row["person"] == "Elsa"
        # …and the model was stored (nobody typed it).
        assert row["device_model"] == "iPhone"
        assert row["device_os"] == "iOS 26.0"

        mine = next(d for d in client.get("/api/devices", headers=owner).json()["devices"]
                    if d["id"] == token)
        assert mine["device_model"] == "iPhone"

        # The relay lists everyone it knows, for the app's pickers.
        assert "Elsa" in client.get("/api/state", headers=auth).json()["people"]


def test_a_guest_invitation_restricts_the_device(cfg):
    app = create_app(two_door_cfg(cfg))
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}

        invite = client.post("/api/invites", headers=owner, json={
            "name": "Städning", "role": "guest", "doors": ["front"],
            "expires_at": time.time() + 3600,
        }).json()
        assert invite["doors"] == ["front"]

        guest = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": invite["code"], "name": "Städ"}).json()["device_token"]}
        row = hmk.store.device(guest["Authorization"].removeprefix("Bearer "))
        assert row["role"] == "guest"
        assert row["doors"] == '["front"]'
        assert row["expires"] > time.time()

        # No history, no presence, and only their door.
        assert client.get("/api/events", headers=guest).json() == {"events": []}
        state = client.get("/api/state", headers=guest).json()
        assert [d["id"] for d in state["doors"]] == ["front"]
        assert state["presence"] == {}
        assert state["role"] == "guest"

        # They may act on their door, never on another.
        assert client.post("/api/action", headers=guest,
                           json={"door": "front", "action": "unlock"}).status_code == 200
        assert client.post("/api/action", headers=guest,
                           json={"door": "back", "action": "unlock"}).status_code == 403

        # The invitation is single use.
        assert client.post("/api/pair", json={"code": invite["code"], "name": "igen"}).status_code == 401


def test_an_invitation_needs_a_door_and_an_owner(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}
        user = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "User"}).json()["device_token"]}

        assert client.post("/api/invites", headers=user,
                           json={"name": "x", "doors": ["front"]}).status_code == 403
        assert client.post("/api/invites", headers=owner,
                           json={"name": "x", "doors": []}).status_code == 400


def test_an_expired_guest_is_refused(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]}
        invite = client.post("/api/invites", headers=owner, json={
            "name": "Gäst", "role": "guest", "doors": ["front"],
            "expires_at": time.time() + 600,
        }).json()
        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "G"}).json()["device_token"]

        hmk.store._db.execute("UPDATE devices SET expires = ? WHERE id = ?",
                              (time.time() - 1, token))
        hmk.store._db.commit()

        assert client.get("/api/state",
                          headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_the_owner_can_revoke_a_device(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner_token = client.post("/api/pair",
                                  json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]
        user_token = client.post("/api/pair",
                                 json={"code": hmk.pair_code, "name": "User"}).json()["device_token"]
        owner = {"Authorization": f"Bearer {owner_token}"}
        user = {"Authorization": f"Bearer {user_token}"}

        assert client.delete(f"/api/devices/{user_token}", headers=owner).json() == {"ok": True}
        assert client.get("/api/state", headers=user).status_code == 401
        # An owner cannot remove their own device, nor the last owner.
        assert client.delete(f"/api/devices/{owner_token}", headers=owner).status_code == 409


# -- one guest identity: the invitation and the lock code together -----------

class FakeHa:
    """A stand-in for HaClient: canned states and recorded service calls."""

    def __init__(self, states: list[dict] | None = None, response=None,
                 ok: bool = True, responses: dict | None = None) -> None:
        self._states = list(states or [])
        self.calls: list[tuple[str, str, dict]] = []
        self.ok = ok
        self.response = response
        # Per-service canned responses, for the calls that read a result back
        # (list_guests returns a list, not the create services' dict).
        self.responses = dict(responses or {})
        self.connected = False

    async def run(self) -> None:  # pragma: no cover - parity with HaClient
        pass

    async def states(self) -> list[dict]:
        return self._states

    async def entity_state(self, entity_id: str) -> str | None:
        return None

    async def call_service(self, domain: str, service: str, data: dict) -> bool:
        self.calls.append((domain, service, data))
        if self.ok and service == "clear_slot":
            # The integration clears the slot's credentials and forgets its
            # name; mirror that so a name cannot linger in a later read.
            self._clear_slot(int(data.get("slot", -1)), str(data.get("entry_id") or ""))
        return self.ok

    def _clear_slot(self, slot: int, entry_id: str) -> None:
        for state in self._states:
            attrs = state.get("attributes") or {}
            if entry_id and str(attrs.get("entry_id") or "") != entry_id:
                continue
            rows = attrs.get("slots") or []
            attrs["slots"] = [
                row for row in rows
                if int(row.get("slot", -1)) != slot
            ]

    async def call_service_result(self, domain: str, service: str, data: dict):
        self.calls.append((domain, service, data))
        if service in self.responses:
            return self.ok, self.responses[service]
        if service == "revoke_guest_code":
            return self.ok, {data["entry_id"]: {"slot": data["slot"], "revoked": True}}
        response = self.response
        # The integration writes the code it is given; mirror that so a test can
        # tell one guest code from a per-door lottery.
        if isinstance(response, dict) and data.get("code"):
            response = {
                key: ({**value, "code": data["code"]} if isinstance(value, dict) else value)
                for key, value in response.items()
            }
        return self.ok, response


def guest_sensor_states(*doors: tuple[str, str, str]) -> list[dict]:
    """A slots sensor per door: the lock's name plus the live entry id."""
    return [
        {
            "entity_id": f"sensor.{door_id}_slots",
            "state": "0 occupied",
            "attributes": {"lock": name, "entry_id": entry, "slots": []},
        }
        for door_id, name, entry in doors
    ]


def guest_client(cfg, fake: FakeHa, *, two_doors: bool = False):
    if two_doors:
        cfg.doors.append(Door(id="back", name="Källardörren", lock_entity="lock.back"))
    app = create_app(cfg)
    app.state.hmk.ha = fake
    return app


def pair_owner(client: TestClient, hmk) -> dict:
    token = client.post("/api/pair",
                        json={"code": hmk.pair_code, "name": "Owner"}).json()["device_token"]
    return {"Authorization": f"Bearer {token}"}


def guest_invite(client: TestClient, owner: dict, **overrides) -> dict:
    body = {"name": "Städ", "role": "guest", "doors": ["front"],
            "expires_at": time.time() + 7 * 86400}
    body.update(overrides)
    return client.post("/api/invites", headers=owner, json=body).json()


def test_a_guest_invitation_writes_a_code_on_each_chosen_door(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        response={
            "ent-front": {"slot": 6, "code": "111111", "name": "Städ"},
            "ent-back": {"slot": 7, "code": "222222", "name": "Städ"},
        },
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        invite = guest_invite(client, owner, doors=["front", "back"],
                              days=[1, 3], from_time="08:00", to_time="17:00")

        # Every chosen door gets a recurring guest, with the invite's window
        # mapped to the integration's schedule shape (ISO weekday -> day code).
        assert [(c[1], c[2]["entry_id"]) for c in fake.calls] == [
            ("create_recurring_guest", "ent-front"),
            ("create_recurring_guest", "ent-back"),
        ]
        assert fake.calls[0][2]["name"] == "Städ"
        assert fake.calls[0][2]["schedule"] == [
            {"days": ["mon", "wed"], "start": "08:00", "end": "17:00"}
        ]
        # ONE code, given to every door: the cleaner must not have to remember
        # which code belongs to which door.
        assert fake.calls[0][2]["code"] == fake.calls[1][2]["code"]
        assert invite["guest_codes"][0]["code"] == invite["guest_codes"][1]["code"]
        # …and the arrangement's end date travels with it, so a weekly window
        # cannot leave the cleaner's code on the lock for ever.
        until = fake.calls[0][2]["until"]
        assert until == datetime.fromtimestamp(
            invite["expires_at"], UTC
        ).isoformat()

        # The code comes back once, with every door it was written to…
        written = fake.calls[0][2]["code"]
        assert invite["guest_codes"] == [
            {"door": "front", "door_name": "Ytterdörren", "slot": 6,
             "code": written, "until": None},
            {"door": "back", "door_name": "Källardörren", "slot": 7,
             "code": written, "until": None},
        ]
        # …and only the slots are stored, never a code.
        stored = dict(app.state.hmk.store.invite(invite["code"]))
        assert json.loads(stored["slots"]) == {"front": 6, "back": 7}
        assert "111111" not in json.dumps(stored)
        assert "222222" not in json.dumps(stored)


def test_a_guest_invitation_without_weekdays_writes_a_simple_code(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 5, "code": "123456", "name": "Städ",
                                "until": "2026-10-01T12:00:00+00:00"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        expires = time.time() + 86400
        invite = guest_invite(client, owner, expires_at=expires)

        service, data = fake.calls[-1][1], fake.calls[-1][2]
        assert service == "create_guest_code"
        assert data["until"] == datetime.fromtimestamp(expires, tz=UTC).isoformat()
        assert data["entry_id"] == "ent-front"
        assert invite["guest_codes"][0]["code"] == data["code"]


def test_a_door_whose_lock_is_unreachable_does_not_break_the_invitation(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")), ok=False)
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        response = client.post("/api/invites", headers=owner, json={
            "name": "Städ", "role": "guest", "doors": ["front"],
            "expires_at": time.time() + 3600,
        })

        assert response.status_code == 200
        assert response.json()["guest_codes"] == []
        assert response.json()["failed"] == ["front"]
        assert app.state.hmk.store.invite(response.json()["code"])["slots"] is None


def test_only_an_owner_creates_a_guest_and_nothing_reaches_the_lock(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        pair_owner(client, hmk)
        user = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "User"}).json()["device_token"]}

        assert client.post("/api/invites", headers=user, json={
            "name": "Städ", "role": "guest", "doors": ["front"],
            "expires_at": time.time() + 3600,
        }).status_code == 403
        assert fake.calls == []


def test_revoking_a_guest_revokes_the_lock_codes(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111", "name": "Städ"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite = guest_invite(client, owner)
        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "Städ"}).json()["device_token"]

        fake.calls.clear()
        assert client.delete(f"/api/devices/{token}", headers=owner).json() == {"ok": True}

        [(domain, service, data)] = fake.calls
        assert (domain, service) == ("hemnyckel", "revoke_guest_code")
        assert data["slot"] == 6 and data["entry_id"] == "ent-front"
        assert data["expected_name"] == "Städ"
        assert datetime.fromisoformat(data["created_before"]).tzinfo == UTC
        assert hmk.store.invite(invite["code"])["slots"] is None
        assert hmk.store.guest_revocations() == []
        assert client.get("/api/state",
                          headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_unconfirmed_revocation_survives_restart_without_retrying_confirmed_doors(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        response={
            "ent-front": {"slot": 6, "code": "111111"},
            "ent-back": {"slot": 7, "code": "111111"},
        },
        responses={"revoke_guest_code": {"ent-front": {"slot": 6, "revoked": True}}},
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        invite = guest_invite(client, owner, doors=["front", "back"])
        token = client.post("/api/pair", json={"code": invite["code"], "name": "Städ"}).json()[
            "device_token"
        ]
        result = client.delete(f"/api/devices/{token}", headers=owner)
        assert result.json() == {"ok": True, "pending_doors": ["back"]}
        assert client.get("/api/state", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        [pending] = app.state.hmk.store.guest_revocations()
        assert (pending["door"], pending["slot"]) == ("back", 7)
        cutoff = _call_cutoff(fake, "ent-back")

    restarted = guest_client(cfg, fake).state.hmk
    fake.calls.clear()
    fake.ok = False
    assert asyncio.run(restarted.retry_guest_revocations()) == ["back"]
    assert len(restarted.store.guest_revocations()) == 1
    assert _call_cutoff(fake, "ent-back") == cutoff

    fake.calls.clear()
    fake.ok = True
    fake.responses["revoke_guest_code"] = {"ent-back": {"slot": 7, "already_clear": True}}
    assert asyncio.run(restarted.retry_guest_revocations()) == []
    assert restarted.store.guest_revocations() == []
    assert _call_cutoff(fake, "ent-back") == cutoff


def test_removing_one_phone_keeps_the_shared_code_until_the_last_phone(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        state = app.state.hmk
        owner = pair_owner(client, state)
        invite = guest_invite(client, owner)
        first = client.post("/api/pair", json={"code": invite["code"], "name": "First"}).json()[
            "device_token"
        ]
        second = "second-guest-device"
        state.store.add_guest(second, "Städ", ["front"], invite["expires_at"])
        fake.calls.clear()
        assert client.delete(f"/api/devices/{first}", headers=owner).json() == {"ok": True}
        assert fake.calls == []
        assert state.store.guest_slots("Städ") == {"front": 6}
        assert client.delete(f"/api/devices/{second}", headers=owner).json() == {"ok": True}
        assert _call_cutoff(fake, "ent-front")


def _call_cutoff(fake: FakeHa, entry_id: str) -> str:
    [data] = [data for _, service, data in fake.calls
              if service == "revoke_guest_code" and data["entry_id"] == entry_id]
    return data["created_before"]


def test_an_expired_guest_revokes_its_code_once(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111", "name": "Städ"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite = guest_invite(client, owner)
        token = client.post("/api/pair",
                            json={"code": invite["code"], "name": "Städ"}).json()["device_token"]
        hmk.store._db.execute("UPDATE devices SET expires = ? WHERE id = ?",
                              (time.time() - 1, token))
        hmk.store._db.commit()

        auth = {"Authorization": f"Bearer {token}"}
        fake.calls.clear()
        assert client.get("/api/state", headers=auth).status_code == 403
        cutoff = _call_cutoff(fake, "ent-front")
        assert cutoff

        # The refusal is honest: it revokes when it refuses, not on every request.
        fake.calls.clear()
        assert client.get("/api/state", headers=auth).status_code == 403
        assert [c for c in fake.calls if c[1] == "revoke_guest_code"] == []


# -- editing a guest: the person, and the codes on every lock ----------------

def edit_body(name="Stad", **overrides):
    body = {"name": name, "doors": ["front"], "expires_at": time.time() + 7 * 86400}
    body.update(overrides)
    return body


def paired_guest(client, hmk, owner, invite_name="Stad", **invite_overrides):
    """Invite, pair and return (invite, token) for a guest called ``invite_name``."""
    invite = guest_invite(client, owner, name=invite_name, **invite_overrides)
    token = client.post("/api/pair",
                        json={"code": invite["code"], "name": invite_name}).json()["device_token"]
    return invite, token


def test_editing_a_recurring_guest_updates_the_schedule_in_place(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        response={"ent-front": {"slot": 6, "code": "111111", "name": "Stad"},
                  "ent-back": {"slot": 7, "code": "222222", "name": "Stad"}},
        responses={"list_guests": {
            "ent-front": [{"slot": 6, "kind": "recurring"}],
            "ent-back": [{"slot": 7, "kind": "recurring"}],
        }},
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite, _token = paired_guest(
            client, hmk, owner, doors=["front", "back"],
            days=[1, 3], from_time="08:00", to_time="17:00",
        )

        fake.calls.clear()
        body = client.post("/api/people/Stad/guest", headers=owner, json={
            "name": "Stad", "doors": ["front", "back"],
            "days": [2], "from_time": "09:00", "to_time": "10:00",
            "expires_at": invite["expires_at"],
        }).json()

        assert body["changed"] == ["days"]
        assert body["guest_codes"] == []            # the code survived
        assert [c[1] for c in fake.calls] == ["list_guests", "list_guests",
                                              "update_guest", "update_guest"]
        assert fake.calls[2][2]["schedule"] == [
            {"days": ["tue"], "start": "09:00", "end": "10:00"}
        ]
        assert hmk.store.guest_slots("Stad") == {"front": 6, "back": 7}


def test_turning_a_simple_guest_recurring_recreates_the_code(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 5, "code": "123456", "name": "Stad"}},
        responses={"list_guests": {"ent-front": [{"slot": 5, "kind": "simple"}]}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite, _token = paired_guest(client, hmk, owner)

        fake.calls.clear()
        body = client.post("/api/people/Stad/guest", headers=owner, json={
            "name": "Stad", "doors": ["front"], "days": [1],
            "from_time": "08:00", "to_time": "17:00",
            "expires_at": invite["expires_at"],
        }).json()

        assert body["changed"] == ["days"]
        assert [c[1] for c in fake.calls] == [
            "list_guests", "revoke_guest_code", "create_recurring_guest",
        ]
        assert body["guest_codes"] == [{
            "door": "front", "door_name": "Ytterdörren", "slot": 5,
            "code": fake.calls[-1][2]["code"], "until": None,
        }]
        assert hmk.store.guest_slots("Stad") == {"front": 5}


def test_editing_doors_adds_and_revokes_codes(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        response={"ent-front": {"slot": 6, "code": "111111", "name": "Stad"},
                  "ent-back": {"slot": 7, "code": "222222", "name": "Stad"}},
        responses={"list_guests": {
            "ent-front": [{"slot": 6, "kind": "simple"}],
            "ent-back": [{"slot": 7, "kind": "simple"}],
        }},
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite, _token = paired_guest(client, hmk, owner, doors=["front"])

        fake.calls.clear()
        body = client.post("/api/people/Stad/guest", headers=owner, json={
            "name": "Stad", "doors": ["back"],
            "expires_at": invite["expires_at"],
        }).json()

        assert body["changed"] == ["doors"]
        assert [c[1] for c in fake.calls] == ["revoke_guest_code", "create_guest_code"]
        assert body["guest_codes"][0]["door"] == "back"
        assert hmk.store.guest_slots("Stad") == {"back": 7}


def test_a_code_that_cannot_be_cleared_stays_known(cfg):
    """An unreachable lock must not make the relay forget a live code."""
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        ok=False,
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite, _token = paired_guest(client, hmk, owner, doors=["front", "back"])
        # With every call failing, the invite wrote no code; seed the registry
        # with what the person holds so the removal path is exercised.
        hmk.store.set_guest_slots("Stad", {"front": 6, "back": 7})

        body = client.post("/api/people/Stad/guest", headers=owner, json={
            "name": "Stad", "doors": ["front"],
            "expires_at": invite["expires_at"],
        }).json()

        assert body["changed"] == ["doors"]
        assert "back" in body["failed"]
        # The code on `back` is still on the lock, so the relay still knows it.
        assert hmk.store.guest_slots("Stad") == {"front": 6, "back": 7}


def test_editing_a_guest_name_moves_the_person_and_the_slot(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 5, "code": "123456", "name": "Stad"}},
        responses={"list_guests": {"ent-front": [{"slot": 5, "kind": "simple"}]}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite, _token = paired_guest(client, hmk, owner)

        fake.calls.clear()
        body = client.post("/api/people/Stad/guest", headers=owner, json={
            "name": "Städhjälpen", "doors": ["front"],
            "expires_at": invite["expires_at"],
        }).json()

        assert body["person"] == "Städhjälpen"
        assert body["changed"] == ["name"]
        assert hmk.store.person_exists("Städhjälpen")
        assert not hmk.store.person_exists("Stad")
        assert hmk.store.invite(invite["code"])["name"] == "Städhjälpen"
        updates = [c for c in fake.calls if c[1] == "update_guest"]
        assert updates and updates[0][2]["name"] == "Städhjälpen"


def test_editing_a_legacy_ha_guest_gives_them_a_life(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 5, "code": "123456", "name": "Isabelle"}},
        responses={"list_guests": {"ent-front": []}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        # A role set from Home Assistant before guests stopped being a bridge
        # role: no doors, no window, no end date - and no invitation either.
        hmk.store.add_invited("legacy", "Isabelle", "guest", [], [], None, None, None,
                              person="Isabelle")

        body = client.post("/api/people/Isabelle/guest", headers=owner, json={
            "name": "Isabelle", "doors": ["front"], "days": [1, 2, 3, 4, 5],
            "from_time": "07:00", "to_time": "08:00",
            "expires_at": time.time() + 7 * 86400,
        }).json()

        assert body["changed"] == ["doors", "days", "expires"]
        assert [c[1] for c in fake.calls] == ["create_recurring_guest"]
        assert hmk.store.guest_slots("Isabelle") == {"front": 5}
        # The role itself is never touched by an edit.
        assert hmk.store.device("legacy")["role"] == "guest"


def test_editing_a_guest_is_guarded_and_validated(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        client.post("/api/register", headers=owner, json={"apns_token": "", "person": "Owner"})
        user = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "User"}).json()["device_token"]}
        client.post("/api/register", headers=user, json={"apns_token": "", "person": "Bo"})

        body = edit_body("Bo")
        assert client.post("/api/people/Bo/guest", headers=user, json=body).status_code == 403
        assert client.post("/api/people/Nobody/guest", headers=owner, json=body).status_code == 404
        # Only a guest has a guest life.
        assert client.post("/api/people/Bo/guest", headers=owner, json=body).status_code == 409
        assert client.post("/api/people/Owner/guest", headers=owner, json=body).status_code == 409

        _invite, _token = paired_guest(client, hmk, owner)
        # A door is required, times come as a pair, and the end date must be ahead.
        assert client.post("/api/people/Stad/guest", headers=owner,
                           json=edit_body("Stad", doors=[])).status_code == 400
        assert client.post("/api/people/Stad/guest", headers=owner, json=edit_body(
            "Stad", from_time="08:00")).status_code == 400
        assert client.post("/api/people/Stad/guest", headers=owner, json=edit_body(
            "Stad", expires_at=time.time() - 10)).status_code == 400
        assert client.post("/api/people/Stad/guest", headers=owner, json=edit_body(
            "Stad", expires_at=time.time() + 6 * 366 * 86400)).status_code == 400
        # A rename onto another person's name is refused, not merged.
        assert client.post("/api/people/Stad/guest", headers=owner,
                           json=edit_body("Bo")).status_code == 409


def _event(i: int) -> dict:
    return {
        "id": f"e{i}", "ts": float(i), "door": "front", "person": "claes",
        "slot": 1, "action": "unlock", "source": "keypad",
        "method": "Kod", "door_open": None,
    }


def test_the_events_endpoint_returns_the_newest_window(cfg):
    """The app reads history in one call; it must end at the latest event."""
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        hmk.store.add_device("dev1", "Claes' iPhone")
        auth = {"Authorization": "Bearer dev1"}
        for i in range(5):
            hmk.store.add_event(_event(i))

        body = client.get("/api/events?limit=2", headers=auth).json()

        assert [e["id"] for e in body["events"]] == ["e3", "e4"]  # newest, ascending


def test_health_carries_the_journal_pulse(cfg):
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        empty = client.get("/health").json()
        assert empty["last_event_at"] is None
        # An empty journal is not a divergence: there is nothing to read, so
        # the read side is not "behind".
        assert empty["journal_read_at"] is None
        assert empty["journal_ok"] is True
        assert empty["events"] == 0

        hmk.store.add_event(_event(1700000000))

        body = client.get("/health").json()
        assert body["last_event_at"] == 1700000000.0
        # The read path hands back the same newest event, so the read-side pulse
        # is healthy even though it is measured separately from ingest.
        assert body["journal_read_at"] == 1700000000.0
        assert body["journal_ok"] is True
        assert body["events"] == 1


def test_health_warns_once_when_the_read_path_lags(cfg, caplog):
    """The read side is what broke before: events were stored but the read path
    handed back the oldest window, so /api/events and the app's History froze.

    The forced regression restores exactly that mistake - the window taken from
    the oldest end - and the read-side pulse must catch it, name both
    timestamps, and log once per divergence rather than on every poll.
    """
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        for i in range(3):
            hmk.store.add_event(_event(1700000000 + i * 100))
        real_events = hmk.store.events

        def old_ascending_window(*, since=None, before=None, door=None,
                                 person=None, limit=EVENTS_MAX):
            # The pre-fix window: ascending from the oldest end, so the newest
            # events are ingested but never returned.
            return real_events(limit=EVENTS_MAX)[:limit]

        hmk.store.events = old_ascending_window  # type: ignore[method-assign]

        with caplog.at_level(logging.WARNING, logger="hemnyckel"):
            first = client.get("/health").json()
            second = client.get("/health").json()

    assert first["journal_ok"] is False
    assert first["journal_read_at"] == 1700000000.0
    assert first["last_event_at"] == 1700000200.0
    assert second["journal_ok"] is False

    warnings = [
        record.getMessage() for record in caplog.records
        if "journal read path is behind" in record.getMessage()
    ]
    assert len(warnings) == 1, "a divergence is logged once, not per poll"
    assert "1700000000.0" in warnings[0]
    assert "1700000200.0" in warnings[0]


def test_the_state_endpoint_carries_the_journal_ingest_truth(cfg):
    """/api/state carries last_event_at too, so the app can tell "no events"
    from "the read path is behind" the same way /health can."""
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        hmk.store.add_device("dev1", "Claes' iPhone")
        auth = {"Authorization": "Bearer dev1"}

        assert client.get("/api/state", headers=auth).json()["last_event_at"] is None

        hmk.store.add_event(_event(1700000000))

        body = client.get("/api/state", headers=auth).json()
        assert body["last_event_at"] == 1700000000.0


def test_energy_is_off_by_default(cfg):
    """The public add-on runs outside Sweden: the module must stay silent."""
    app = create_app(cfg)
    with TestClient(app) as client:
        hmk = app.state.hmk
        hmk.store.add_device("dev1", "iPhone")
        auth = {"Authorization": "Bearer dev1"}
        assert client.get("/api/energy", headers=auth).json() == {
            "enabled": False,
            "available": False,
        }


def test_phase_meter_privacy_and_missing_readings(cfg):
    from dataclasses import replace

    entities = ["sensor.phase1", "sensor.phase2", "sensor.phase3"]
    app = create_app(replace(cfg, phase_current_entities=entities))
    with TestClient(app) as client:
        hmk = app.state.hmk
        hmk.store.add_device("family1", "Familjen", role="user")
        hmk.store.add_device("guest1", "Gäst", role="guest")
        family = {"Authorization": "Bearer family1"}
        guest = {"Authorization": "Bearer guest1"}

        async def sample(entity, *, timeout):
            return {"state": ["0", "19.82", "unknown"][entities.index(entity)],
                    "attributes": {"unit_of_measurement": "A"}}

        hmk.ha.entity_details = sample
        assert client.get("/api/energy/phases").status_code == 401
        assert client.get("/api/energy/phases", headers=guest).status_code == 403
        assert client.get("/api/energy/phases/history?window=7d", headers=guest).status_code == 403
        response = client.get("/api/energy/phases", headers=family)
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["amps"] == [0, 19.82, None]
        assert response.json()["main_fuse"] == 25
        assert response.json()["goal"] == 20
        assert client.get("/api/energy/phases/history?window=month", headers=family).status_code == 422


def test_energy_plan_and_live_token_kinds(cfg):
    from dataclasses import replace

    app = create_app(replace(cfg, energy_enabled=True))
    with TestClient(app) as client:
        hmk = app.state.hmk

        async def fake_states():
            return [{"entity_id": "sensor.elpris",
                     "attributes": {"today": [100.0] * 8, "currency": "SEK"}}]

        hmk.ha.states = fake_states
        hmk.store.add_device("dev1", "iPhone")
        auth = {"Authorization": "Bearer dev1"}

        body = client.get("/api/energy", headers=auth).json()
        assert body["enabled"] is True
        assert body["available"] is True
        assert body["days"][0]["cheapest"]["average"] == 1.0

        # The energy push-to-start token is its own column, never the door's.
        assert client.post("/api/live/start-token", headers=auth,
                           json={"apns_token": "s", "kind": "energy"}).json() == {"ok": True}
        assert hmk.store.device("dev1")["live_energy_start_token"] == "s"
        assert hmk.store.device("dev1")["live_start_token"] is None

        assert client.post("/api/live/activity", headers=auth,
                           json={"apns_token": "a", "kind": "energy"}).json() == {"ok": True}
        assert [row["token"] for row in hmk.store.energy_activities()] == ["a"]
        assert client.delete("/api/live/activity?kind=energy",
                             headers=auth).json() == {"ok": True}
        assert hmk.store.energy_activities() == []


def test_the_energy_window_is_an_owner_setting(cfg):
    from dataclasses import replace

    app = create_app(replace(cfg, energy_enabled=True))
    with TestClient(app) as client:
        hmk = app.state.hmk
        hmk.store.add_device("owner1", "Claes' iPhone", role="owner")
        hmk.store.add_device("user1", "Elise", role="user")
        owner = {"Authorization": "Bearer owner1"}
        user = {"Authorization": "Bearer user1"}

        assert client.post("/api/energy/window", headers=user,
                           json={"minutes": 180}).status_code == 403
        assert client.post("/api/energy/window", headers=owner,
                           json={"minutes": 180}).json() == {"ok": True, "minutes": 180}
        assert hmk.store.setting("energy_window_minutes") == "180"
        assert hmk.energy_window_minutes() == 180
        # A length a machine cannot run in is clamped, never obeyed blindly.
        assert client.post("/api/energy/window", headers=owner,
                           json={"minutes": 5}).json()["minutes"] == 15


def test_a_guest_code_is_written_once_to_every_chosen_door(cfg):
    """The cleaner's case: one code, several doors, no invitation.

    No pairing code and no device - the code on the lock is the whole access.
    The same digits are written to every chosen door, and the response carries
    the per-door result so the app can say exactly what happened.
    """
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        response={"ent-front": {"slot": 6, "code": "111111"},
                  "ent-back": {"slot": 7, "code": "222222"}},
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        result = client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front", "back"],
            "days": [5], "from_time": "07:45", "to_time": "12:00",
            "expires_at": time.time() + 7 * 86400,
        }).json()

        assert [c[1] for c in fake.calls] == [
            "create_recurring_guest", "create_recurring_guest",
        ]
        assert fake.calls[0][2]["code"] == fake.calls[1][2]["code"]
        assert result["ok"] is True
        assert result["code"] == fake.calls[0][2]["code"]
        assert result["failed"] == []
        assert [(row["door"], row["ok"], row["slot"]) for row in result["doors"]] == [
            ("front", True, 6), ("back", True, 7),
        ]


def test_a_guest_code_that_no_lock_takes_returns_no_code(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        ok=False,
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        result = client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"],
            "expires_at": time.time() + 86400,
        }).json()

        assert result["ok"] is False
        assert result["code"] is None
        assert result["failed"] == ["front"]
        assert result["doors"][0]["error"]


def test_only_an_owner_creates_a_guest_code(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        pair_owner(client, hmk)
        user = {"Authorization": "Bearer " + client.post(
            "/api/pair", json={"code": hmk.pair_code, "name": "User"}).json()["device_token"]}

        assert client.post("/api/guest-codes", headers=user, json={
            "name": "Städfirma", "doors": ["front"],
        }).status_code == 403
        assert fake.calls == []


def test_an_edit_that_moves_the_end_date_rewrites_every_door_with_one_code(cfg):
    """One code is the guest's code: it cannot move on one door and stay on another."""
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front"),
                                   ("back", "Källardörren", "ent-back")),
        response={"ent-front": {"slot": 6, "code": "111111"},
                  "ent-back": {"slot": 7, "code": "222222"}},
        responses={"list_guests": {
            "ent-front": [{"slot": 6, "kind": "recurring"}],
            "ent-back": [{"slot": 7, "kind": "recurring"}],
        }},
    )
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite, _token = paired_guest(
            client, hmk, owner, doors=["front", "back"],
            days=[5], from_time="07:45", to_time="12:00",
        )

        fake.calls.clear()
        body = client.post("/api/people/Stad/guest", headers=owner, json={
            "name": "Stad", "doors": ["front", "back"],
            "days": [5], "from_time": "07:45", "to_time": "12:00",
            "expires_at": invite["expires_at"] + 86400,
        }).json()

        assert [c[1] for c in fake.calls] == [
            "list_guests", "list_guests",
            "revoke_guest_code", "create_recurring_guest",
            "revoke_guest_code", "create_recurring_guest",
        ]
        codes = [c[2]["code"] for c in fake.calls if c[1] == "create_recurring_guest"]
        assert codes[0] == codes[1] == body["guest_codes"][0]["code"]
        assert body["guest_codes"][0]["code"] == body["guest_codes"][1]["code"]


def test_a_retry_reuses_the_code_the_owner_already_saw(cfg):
    """A failed door must be fixable without rotating the working doors.

    The app keeps the code it showed once and passes it back with only the
    doors that did not answer; the relay writes those digits and nothing else.
    """
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "000000"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        result = client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"], "code": "482913",
            "expires_at": time.time() + 86400,
        }).json()

        assert fake.calls[0][2]["code"] == "482913"
        assert result["code"] == "482913"


def test_a_retry_code_must_look_like_a_code(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        response = client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"], "code": "abc",
        })

        assert response.status_code == 400
        assert fake.calls == []


# -- guests are people, not only phones --------------------------------------

def test_an_unredeemed_guest_is_a_person_the_app_can_edit(cfg):
    """A guest exists from their life, not from a paired phone.

    Before this, `people()` was built from devices only: an invitation that had
    not been redeemed vanished from Personer, and the guest editor answered 404
    even though the lock codes existed.
    """
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        invite = guest_invite(client, owner, name="Margareta", days=[5],
                              from_time="07:45", to_time="12:00")

        people = client.get("/api/people", headers=owner).json()["people"]
        guest = next(p for p in people if p["name"] == "Margareta")
        assert guest["role"] == "guest"
        assert guest["devices"] == []
        assert guest["id"]
        assert guest["doors"] == ["front"]
        assert guest["days"] == [5]
        assert guest["from_time"] == "07:45"

        fake.calls.clear()
        body = client.post("/api/people/Margareta/guest", headers=owner, json={
            "name": "Margareta", "doors": ["front"], "days": [6],
            "from_time": "08:00", "to_time": "09:00",
            "expires_at": invite["expires_at"] + 3600,
        }).json()

        assert body["ok"] is True
        assert "front" not in body["failed"]
        life = app.state.hmk.store.guest_life("Margareta")
        assert json.loads(life["days"]) == [6]
        assert life["from_time"] == "08:00"
        assert app.state.hmk.store.guest_slots("Margareta") == {"front": 6}


def test_a_code_made_under_keys_becomes_a_guest_in_people(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        result = client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"],
            "expires_at": time.time() + 7 * 86400,
        }).json()

        assert result["ok"] is True
        people = client.get("/api/people", headers=owner).json()["people"]
        guest = next(p for p in people if p["name"] == "Städfirma")
        assert guest["role"] == "guest"
        assert guest["devices"] == []
        assert guest["id"]
        assert guest["doors"] == ["front"]
        assert app.state.hmk.store.guest_slots("Städfirma") == {"front": 6}
        assert app.state.hmk.store.guest_life("Städfirma") is not None


def test_a_guest_without_a_phone_is_removed_with_their_codes(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"],
            "expires_at": time.time() + 7 * 86400,
        })

        fake.calls.clear()
        assert client.delete("/api/people/Städfirma", headers=owner).status_code == 200

        revokes = [c for c in fake.calls if c[1] == "revoke_guest_code"]
        assert revokes == [("hemnyckel", "revoke_guest_code",
                            {"slot": 6, "entry_id": "ent-front"})]
        names = [p["name"] for p in client.get("/api/people", headers=owner).json()["people"]]
        assert "Städfirma" not in names
        assert app.state.hmk.store.guest_life("Städfirma") is None


def test_a_guest_whose_code_cannot_be_cleared_stays(cfg):
    """A forgotten guest with a live code is worse than a visible one."""
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"],
        })

        fake.ok = False
        response = client.delete("/api/people/Städfirma", headers=owner)

        assert response.status_code == 502
        assert app.state.hmk.store.guest_life("Städfirma") is not None
        names = [p["name"] for p in client.get("/api/people", headers=owner).json()["people"]]
        assert "Städfirma" in names


def test_a_guest_with_a_device_is_removed_from_the_device_screen(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite = guest_invite(client, owner, name="Margareta")
        client.post("/api/pair", json={"code": invite["code"], "name": "Margareta"})

        response = client.delete("/api/people/Margareta", headers=owner)

        assert response.status_code == 409
        assert "device" in response.json()["detail"]


# -- access without the app: slot names are people too -----------------------

def slot_states(*rows: tuple[str, str, str, list[dict]]):
    """One slots sensor per door with the given rows, for access-only people."""
    return [
        {
            "entity_id": f"sensor.{door_id}_slots",
            "state": "1 occupied",
            "attributes": {
                "lock": name,
                "entry_id": entry,
                "slots": [
                    {
                        "slot": row["slot"],
                        "name": row["name"],
                        "has_pin": False,
                        "has_fingerprint": True,
                        "has_rfid": False,
                        "finger_used": True,
                        "finger_state": "confirmed",
                        "fingers": [],
                        "credentials": row["credentials"],
                    }
                    for row in slot_rows
                ],
            },
        }
        for door_id, name, entry, slot_rows in rows
    ]


def test_a_fingerprint_only_person_is_a_person_without_the_app(cfg):
    fake = FakeHa(states=slot_states(
        ("front", "Ytterdörren", "ent-front",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
        ("back", "Källardörren", "ent-back",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
    ))
    app = guest_client(cfg, fake, two_doors=True)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        people = client.get("/api/people", headers=owner).json()["people"]

        bella = next(p for p in people if p["name"] == "Bella")
        assert bella["role"] == "user"
        assert bella["access_only"] is True
        assert bella["devices"] == []
        assert bella["doors"] == ["back", "front"]
        assert bella["credentials"] == ["fingerprint"]


def test_a_person_without_the_app_gets_a_pairing_code_and_no_lock_writes(cfg):
    fake = FakeHa(states=slot_states(
        ("front", "Ytterdörren", "ent-front",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
    ))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        fake.calls.clear()
        result = client.post("/api/people/Bella/invite", headers=owner).json()

        assert result["role"] == "user"
        assert result["guest_codes"] == []
        assert fake.calls == []  # the locks are untouched
        invite = app.state.hmk.store.invite(result["code"])
        assert invite["name"] == "Bella"
        assert invite["role"] == "user"
        assert invite["slots"] is None

        people = client.get("/api/people", headers=owner).json()["people"]
        bella = next(p for p in people if p["name"] == "Bella")
        assert bella["id"]  # an identity, so her icon can be set too


def test_a_guest_pairs_to_the_life_it_already_has(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        expires = time.time() + 7 * 86400
        client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"], "days": [5],
            "from_time": "07:45", "to_time": "12:00", "expires_at": expires,
        })

        fake.calls.clear()
        result = client.post("/api/people/Städfirma/invite", headers=owner).json()

        assert result["role"] == "guest"
        assert result["doors"] == ["front"]
        assert result["days"] == [5]
        assert abs(result["expires_at"] - expires) < 1
        assert fake.calls == []  # no second code, no rotation
        invite = app.state.hmk.store.invite(result["code"])
        assert invite["slots"] is None


def test_a_person_who_already_has_the_app_is_not_invited_again(cfg):
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6, "code": "111111"}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        hmk = app.state.hmk
        owner = pair_owner(client, hmk)
        invite = guest_invite(client, owner, name="Margareta")
        client.post("/api/pair", json={"code": invite["code"], "name": "Margareta"})

        response = client.post("/api/people/Margareta/invite", headers=owner)

        assert response.status_code == 409
        assert "already has the app" in response.json()["detail"]


def test_a_new_code_keeps_the_guests_life(cfg):
    """Rotating a code must not move the window it works in."""
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        expires = time.time() + 7 * 86400
        client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"], "days": [5],
            "from_time": "07:45", "to_time": "12:00", "expires_at": expires,
        })
        before = dict(app.state.hmk.store.guest_life("Städfirma"))

        fake.calls.clear()
        result = client.post("/api/people/Städfirma/code", headers=owner,
                             json={"code": "482913"}).json()

        assert [c[1] for c in fake.calls] == [
            "revoke_guest_code", "create_recurring_guest",
        ]
        assert fake.calls[1][2]["schedule"] == [
            {"days": ["fri"], "start": "07:45", "end": "12:00"}
        ]
        assert result["ok"] is True
        assert fake.calls[1][2]["code"] == "482913"
        assert result["code"] == "482913"
        after = dict(app.state.hmk.store.guest_life("Städfirma"))
        assert after["days"] == before["days"]
        assert after["expires"] == before["expires"]


def test_a_new_code_for_a_person_who_only_has_a_finger(cfg):
    fake = FakeHa(states=slot_states(
        ("front", "Ytterdörren", "ent-front",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
    ), response={"ent-front": {"slot": 6}})
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        fake.calls.clear()
        result = client.post("/api/people/Bella/code", headers=owner, json={
            "doors": ["front"], "expires_at": time.time() + 86400,
        }).json()

        assert [c[1] for c in fake.calls] == ["create_guest_code"]
        assert fake.calls[0][2]["name"] == "Bella"
        assert result["ok"] is True
        assert result["code"] == fake.calls[0][2]["code"]


def test_a_new_code_for_a_family_person_needs_a_door(cfg):
    fake = FakeHa(states=slot_states(
        ("front", "Ytterdörren", "ent-front",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
    ))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        response = client.post("/api/people/Bella/code", headers=owner, json={})

        # A family person has no guest life to take doors from.
        assert response.status_code == 400
        assert fake.calls == []


# -- a person before their first credential ---------------------------------

def test_a_person_can_be_created_before_their_first_finger(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        fake.calls.clear()
        result = client.post("/api/people", headers=owner,
                             json={"name": "Nora"}).json()

        assert result == {"ok": True, "person": "Nora"}
        assert fake.calls == []  # nothing reaches a lock
        people = client.get("/api/people", headers=owner).json()["people"]
        nora = next(p for p in people if p["name"] == "Nora")
        assert nora["role"] == "user"
        assert nora["devices"] == []
        assert nora["access_only"] is True
        assert nora["credentials"] == []
        assert nora["id"]


def test_a_person_without_credentials_can_be_removed_again(cfg):
    fake = FakeHa(states=guest_sensor_states(("front", "Ytterdörren", "ent-front")))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        client.post("/api/people", headers=owner, json={"name": "Nora"})

        assert client.delete("/api/people/Nora", headers=owner).status_code == 200
        names = [p["name"] for p in client.get("/api/people", headers=owner).json()["people"]]
        assert "Nora" not in names
        assert fake.calls == []


def test_deleting_a_fingerprint_only_person_clears_the_slot(cfg):
    fake = FakeHa(states=slot_states(
        ("front", "Ytterdörren", "ent-front",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
    ))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        fake.calls.clear()
        assert client.delete("/api/people/Bella", headers=owner).status_code == 200

        clears = [c for c in fake.calls if c[1] == "clear_slot"]
        assert clears == [("hemnyckel", "clear_slot",
                           {"slot": 11, "entry_id": "ent-front"})]
        names = [p["name"] for p in client.get("/api/people", headers=owner).json()["people"]]
        assert "Bella" not in names


def test_a_duplicate_person_name_is_refused(cfg):
    fake = FakeHa(states=slot_states(
        ("front", "Ytterdörren", "ent-front",
         [{"slot": 11, "name": "Bella", "credentials": ["fingerprint"]}]),
    ))
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)

        assert client.post("/api/people", headers=owner,
                           json={"name": "Bella"}).status_code == 409
        assert client.post("/api/people", headers=owner,
                           json={"name": "  "}).status_code == 400


def test_a_guest_can_last_longer_than_a_year(cfg):
    """A cleaner's contract may run past twelve months; the cap is five years."""
    fake = FakeHa(
        states=guest_sensor_states(("front", "Ytterdörren", "ent-front")),
        response={"ent-front": {"slot": 6}},
    )
    app = guest_client(cfg, fake)
    with TestClient(app) as client:
        owner = pair_owner(client, app.state.hmk)
        expires = time.time() + 2 * 366 * 86400
        result = client.post("/api/guest-codes", headers=owner, json={
            "name": "Städfirma", "doors": ["front"], "expires_at": expires,
        }).json()

        assert result["ok"] is True
        life = app.state.hmk.store.guest_life("Städfirma")
        assert abs(float(life["expires"]) - expires) < 0.01
