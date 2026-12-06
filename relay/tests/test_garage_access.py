from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.apns import PushResult
from app.events import garage_arrival
from app.main import create_app

from .test_camera import FakeHa, cfg
from .test_main import FakeApns


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def pair(client: TestClient, code: str, name: str) -> dict[str, str]:
    response = client.post("/api/pair", json={"code": code, "name": name})
    assert response.status_code == 200
    return auth(response.json()["device_token"])


def doors(client: TestClient, headers: dict[str, str]) -> list[str]:
    return [door["id"] for door in client.get("/api/state", headers=headers).json()["doors"]]


def test_garage_permission_requires_the_owner_and_follows_the_person(cfg, monkeypatch):
    class GarageHa(FakeHa):
        moving = "off"

        async def states(self) -> list:
            return []

        async def entity_state(self, entity_id: str) -> str:
            return self.moving

        async def call_service(self, domain: str, action: str, data: dict) -> bool:
            assert (domain, action, data) == ("button", "press", {"entity_id": "button.puls"})
            self.moving = "on"
            return True

    monkeypatch.setattr("app.main._GARAGE_CONFIRM_DELAY", 0)
    app = create_app(cfg)
    state = app.state.hmk
    state.ha = GarageHa()
    state.store.add_device("owner", "Ägarens telefon", "owner")
    owner = auth("owner")
    with TestClient(app) as client:
        expiry = time.time() + 3600
        invite = client.post("/api/invites", headers=owner,
                             json={"role": "user", "name": "Kim", "expires_at": expiry}).json()
        group = client.get("/api/people", headers=owner).json()["people"][0]
        assert group["name"] == "Kim"
        assert group["devices"] == []
        assert group["garage_doors"] == []
        path = f"/api/people/{group['id']}/garage/garage"
        assert client.put(path, headers=owner, json={"allowed": "true"}).status_code == 400
        assert client.put(path, headers=owner, json={"allowed": True}).status_code == 200
        phone = pair(client, invite["code"], "Kims iPhone")
        invite = client.post("/api/invites", headers=owner,
                             json={"role": "user", "name": "Kim", "expires_at": expiry}).json()
        tablet = pair(client, invite["code"], "Kims iPad")
        assert doors(client, phone) == ["garage", "front"]
        assert doors(client, tablet) == ["garage", "front"]

        other = pair(client, state.pair_code, "Annan telefon")
        client.post("/api/register", headers=other, json={"person": "Kim"})
        assert doors(client, other) == ["front"]
        assert client.put(path, headers=other, json={"allowed": True}).status_code == 403
        assert client.get("/api/snapshot/garage", headers=other).status_code == 403
        for action in ("open", "close", "stop", "pulse"):
            assert client.post("/api/action", headers=other,
                               json={"door": "garage", "action": action}).status_code == 403

        assert client.get("/api/snapshot/garage", headers=phone).content == b"snapshot"
        resumed = client.post("/api/action", headers=phone, json={"door": "garage", "action": "pulse"})
        assert resumed.json() == {"ok": True, "confirmed": True}
        state.store.add_event(garage_arrival(cfg.doors[0], True, time.time()))
        assert client.get("/api/events", headers=phone).json()["events"][0]["door"] == "garage"
        assert client.get("/api/events?door=garage", headers=other).json()["events"] == []
        assert client.put(path, headers=owner, json={"allowed": False}).status_code == 200
        assert doors(client, phone) == doors(client, tablet) == ["front"]
        assert doors(client, owner) == ["garage", "front"]


def test_a_garage_only_guest_has_no_lock_code_and_keeps_guest_hours(cfg):
    app = create_app(cfg)
    state = app.state.hmk
    state.ha = FakeHa()
    state.store.add_device("owner", "Ägarens telefon", "owner")
    owner = auth("owner")
    expiry = time.time() + 3600
    state.store.add_guest("legacy", "Befintlig gäst", ["garage", "front"], expiry)
    with TestClient(app) as client:
        assert doors(client, auth("legacy")) == ["front"]
        response = client.post("/api/invites", headers=owner, json={
            "role": "guest", "name": "Kim", "doors": ["garage"], "expires_at": expiry,
        })
        assert response.status_code == 200
        invite = response.json()
        assert invite["guest_codes"] == invite["failed"] == []
        guest = pair(client, invite["code"], "Kims iPhone")
        assert doors(client, guest) == ["garage"]
        assert client.get("/api/snapshot/garage", headers=guest).status_code == 200
        assert client.get("/api/events", headers=guest).json() == {"events": []}

        # Byt namn och lägg besöket på en annan veckodag utan att skriva en kod.
        other_day = (time.localtime().tm_wday + 1) % 7 + 1
        edit = client.post("/api/people/Kim/guest", headers=owner, json={
            "name": "Kim Ny", "doors": [], "days": [other_day], "expires_at": expiry,
        })
        assert edit.status_code == 200
        assert edit.json()["guest_codes"] == []
        assert doors(client, guest) == ["garage"]
        assert client.get("/api/snapshot/garage", headers=guest).status_code == 403
        assert client.post("/api/action", headers=guest,
                           json={"door": "garage", "action": "open"}).status_code == 403


def test_garage_alerts_and_activities_follow_assignment(cfg):
    app = create_app(cfg)
    state = app.state.hmk
    state.ha = FakeHa()
    push = FakeApns(PushResult(ok=True, status=200))
    state.apns = push
    for token, name, role in (("owner", "Ägare", "owner"), ("allowed", "Kim", "user"),
                              ("hidden", "Max", "user")):
        state.store.add_device(token, name, role)
        state.store.set_apns(token, f"push-{token}", name, {})
        state.store.set_live_start_token(token, f"live-{token}")
    state.store.set_garage_access("Kim", "garage", allowed=True)
    door = cfg.doors[0]
    with TestClient(app) as client:
        client.portal.call(state.notify, garage_arrival(door, True, time.time()))
        client.portal.call(state.send_open_alert, door, 10)
        client.portal.call(state.update_live_activity, garage_arrival(door, True, time.time()))
        assert sorted(item["token"] for item in push.sent) == [
            "live-allowed", "live-owner", "push-allowed", "push-allowed", "push-owner", "push-owner",
        ]
        assert client.post("/api/live/activity", headers=auth("allowed"),
                           json={"door": "garage", "apns_token": "registered"}).status_code == 200
        path = "/api/people/Kim/garage/garage"
        assert client.put(path, headers=auth("owner"), json={"allowed": False}).status_code == 200
        assert push.sent[-1]["token"] == "registered"
        assert push.sent[-1]["payload"]["aps"]["event"] == "end"
