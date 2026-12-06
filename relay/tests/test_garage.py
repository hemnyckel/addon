from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest

from app.apns import PushResult
from app.config import Config, Door
from app.events import from_ha, garage_arrival
from app.main import State

from .test_main import FakeApns

CLOSED_SENSOR = "binary_sensor.port_stangd"
OPEN_SENSOR = "binary_sensor.port_oppen"
CLOSED_CONTACT = "binary_sensor.port_stangd_kontakt"
OPEN_CONTACT = "binary_sensor.port_oppen_kontakt"
MOVING_SENSOR = "binary_sensor.port_i_rorelse"
OPEN_BUTTON = "button.port_oppna"
CLOSE_BUTTON = "button.port_stang"
STOP_BUTTON = "button.port_stopp"
PULSE_BUTTON = "button.port_puls"


@pytest.fixture
def garage_cfg(apns_key, tmp_path) -> Config:
    path, _ = apns_key
    return Config(
        apns_key_path=path,
        apns_key_id="ABC123DEFG",
        apns_team_id="TEAM123456",
        data_dir=str(tmp_path / "data"),
        doors=[
            Door(
                id="garage",
                name="Garageport",
                kind="garage",
                closed_sensor=CLOSED_SENSOR,
                open_sensor=OPEN_SENSOR,
                moving_sensor=MOVING_SENSOR,
                open_button=OPEN_BUTTON,
                close_button=CLOSE_BUTTON,
                stop_button=STOP_BUTTON,
                pulse_button=PULSE_BUTTON,
            )
        ],
    )


class FakeHa:
    """The piece of HaClient these tests need: read a sensor, press a button."""

    def __init__(self, states: dict[str, str], on_press=None) -> None:
        self.states = dict(states)
        self.calls: list[tuple[str, str, dict]] = []
        self.connected = True
        self._on_press = on_press

    async def run(self) -> None:  # pragma: no cover - parity with HaClient
        return

    async def call_service(self, domain: str, service: str, data: dict) -> bool:
        self.calls.append((domain, service, dict(data)))
        if self._on_press is not None:
            self._on_press(self, str(data.get("entity_id")))
        return True

    async def entity_state(self, entity_id: str) -> str | None:
        return self.states.get(entity_id)

    async def entity_details(self, entity_id: str) -> dict | None:
        if entity_id in self.states:
            return {"state": self.states[entity_id], "last_changed": datetime.fromtimestamp(100, timezone.utc).isoformat()}
        return None


def make_state(cfg, ha: FakeHa) -> State:
    state = State(cfg)
    state.apns = FakeApns(PushResult(ok=True, status=200))
    state.ha = ha  # type: ignore[assignment]
    return state


def closed() -> dict[str, str]:
    return {CLOSED_SENSOR: "on", OPEN_SENSOR: "off", MOVING_SENSOR: "off"}


# -- state -------------------------------------------------------------------

def test_a_garage_reports_its_kind_and_position(garage_cfg):
    state = make_state(garage_cfg, FakeHa(closed()))

    door = asyncio.run(state.door_state(garage_cfg.doors[0]))

    assert door["kind"] == "garage"
    assert door["tracking"] is True
    assert door["open"] is False
    assert door["moving"] is False
    assert door["locked"] is None
    assert door["garage_position"] is None


@pytest.mark.parametrize(("closed", "opened", "expected"), [
    ("off", "on", "closed"),
    ("on", "off", "open"),
    ("on", "on", "between"),
    ("off", "off", "conflict"),
    ("off", "unavailable", "unknown"),
    ("unknown", "off", "unknown"),
])
def test_wireless_contacts_report_display_position(garage_cfg, closed, opened, expected):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    state = make_state(garage_cfg, FakeHa({CLOSED_CONTACT: closed, OPEN_CONTACT: opened}))

    snapshot = asyncio.run(state.door_state(door))

    assert snapshot["garage_position"] == expected


def test_a_partial_contact_pair_does_not_report_an_end_position(garage_cfg):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    state = make_state(garage_cfg, FakeHa({CLOSED_CONTACT: "off"}))

    assert asyncio.run(state.door_state(door))["garage_position"] == "unknown"


def test_wireless_contacts_do_not_override_the_wired_position_for_commands(garage_cfg):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    ha = FakeHa({**closed(), CLOSED_CONTACT: "on", OPEN_CONTACT: "off"})
    state = make_state(garage_cfg, ha)

    snapshot = asyncio.run(state.door_state(door))
    result = asyncio.run(state.do_action("garage", "close"))

    assert snapshot["garage_position"] == "open"
    assert snapshot["open"] is False
    assert result == {"ok": False, "confirmed": False, "detail": "already closed"}
    assert ha.calls == []


@pytest.mark.parametrize(("action", "closed", "opened", "moving", "allowed"), [
    ("open", "off", "on", "off", True),
    ("close", "on", "off", "off", True),
    ("close", "off", "on", "off", False),
    ("open", "on", "on", "off", False),
    ("open", "off", "off", "off", False),
    ("open", "off", "unavailable", "off", False),
    ("open", "off", "on", "on", False),
    ("close", "on", "off", "unavailable", False),
])
def test_directed_contact_command_requires_the_correct_end_and_idle_motor(
    garage_cfg, monkeypatch, action, closed, opened, moving, allowed,
):
    door = garage_cfg.doors[0]
    door.closed_sensor = door.open_sensor = None
    door.open_button = door.close_button = None
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    door.contact_control = True
    monkeypatch.setattr("app.main._GARAGE_CONFIRM_DELAY", 0)

    def motor_started(fake, _button):
        fake.states.update({CLOSED_CONTACT: "on", OPEN_CONTACT: "on", MOVING_SENSOR: "on"})

    ha = FakeHa({CLOSED_CONTACT: closed, OPEN_CONTACT: opened, MOVING_SENSOR: moving},
                on_press=motor_started)
    state = make_state(garage_cfg, ha)
    result = asyncio.run(state.do_action(door.id, action))

    assert result["ok"] is allowed
    assert result["confirmed"] is allowed
    assert ha.calls == ([("button", "press", {"entity_id": PULSE_BUTTON})] if allowed else [])


def test_wireless_arrival_notifies_only_at_the_confirmed_end(garage_cfg, monkeypatch):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    monkeypatch.setattr("app.main._GARAGE_END_SETTLE", 0)
    ha = FakeHa({CLOSED_CONTACT: "on", OPEN_CONTACT: "off"})
    state = make_state(garage_cfg, ha)
    monkeypatch.setattr(state.mqtt, "publish_state", lambda: None)
    state.store.add_device("family", "Family phone", "owner")
    state.store.set_apns("family", "notification-token", "Family", {})
    state.store.set_live_start_token("family", "live-start-token")

    async def report_open():
        await state.on_ha_event({
            "event_type": "state_changed",
            "data": {"entity_id": OPEN_CONTACT, "old_state": {"state": "on"},
                     "new_state": {"state": "off"}},
        })
        await state._garage_arrivals[door.id]

    asyncio.run(report_open())
    asyncio.run(report_open())
    assert state.store.last_event(door.id)["door_open"] is True
    pushes = [entry["payload"] for entry in state.apns.sent]
    assert len(pushes) == 2  # En vanlig notis och en Live Activity, ingen dubblett.
    assert pushes[0]["garage_event"]["kind"] == "garage"
    assert pushes[1]["aps"]["attributes"]["kind"] == "garage"
    assert pushes[1]["aps"]["content-state"]["garagePosition"] == "open"

    ha.states[CLOSED_CONTACT] = "off"  # Båda givarna aktiva: ingen ny ändlägesnotis.
    asyncio.run(report_open())
    assert len(state.apns.sent) == 2


def test_wireless_contacts_journal_anonymous_travel_and_return_to_same_end(garage_cfg, monkeypatch):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    monkeypatch.setattr("app.main._GARAGE_END_SETTLE", 0)
    ha = FakeHa({CLOSED_CONTACT: "off", OPEN_CONTACT: "on"})
    state = make_state(garage_cfg, ha)
    monkeypatch.setattr(state.mqtt, "publish_state", lambda: None)
    state.store.add_device("family", "Family phone", "owner")
    state.store.set_apns("family", "push-token", "Family", {})
    start = time.time()
    state.store.add_event(garage_arrival(door, False, start - 1))

    async def report(entity, old, new, at):
        ha.states[entity] = new
        await state.on_ha_event({
            "event_type": "state_changed", "time_fired_ts": at,
            "data": {"entity_id": entity, "old_state": {"state": old}, "new_state": {"state": new}},
        })
        await state._garage_arrivals[door.id]

    async def trip():
        # A contact reconnecting at the closed end is not a departure.
        await report(CLOSED_CONTACT, "unavailable", "off", start)
        await report(CLOSED_CONTACT, "off", "on", start + 1)
        await report(CLOSED_CONTACT, "off", "on", start + 2)  # repeated edge
        assert state.apns.sent == []
        await report(CLOSED_CONTACT, "on", "off", start + 3)  # partial opening followed by closing
        await report(CLOSED_CONTACT, "off", "on", start + 4)
        await report(OPEN_CONTACT, "on", "off", start + 5)
        await report(OPEN_CONTACT, "off", "on", start + 6)
        await report(CLOSED_CONTACT, "on", "off", start + 7)

    asyncio.run(trip())
    events = state.store.events()[1:]
    assert [event["action"] for event in events] == [
        "garage_opening", "lock", "garage_opening", "unlock", "garage_closing", "lock",
    ]
    assert all(event["person"] is None and event["source"] == "garage_local" for event in events)
    assert [push["payload"]["aps"]["alert"]["subtitle"] for push in state.apns.sent] == [
        "Fysisk knapp (antagen)",
    ] * 3


@pytest.mark.parametrize("app_age,expected_source", [(2, "app"), (15, "garage_local")])
def test_only_a_recent_app_command_can_credit_wireless_travel(
    garage_cfg, monkeypatch, app_age, expected_source,
):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    monkeypatch.setattr("app.main._GARAGE_END_SETTLE", 0)
    ha = FakeHa({CLOSED_CONTACT: "off", OPEN_CONTACT: "on"})
    state = make_state(garage_cfg, ha)
    monkeypatch.setattr(state.mqtt, "publish_state", lambda: None)
    state.note_app_action(door.id, "unlock", {"person": "Kim"})
    start = time.time() + app_age

    async def trip():
        for entity, old, new, at in (
            (CLOSED_CONTACT, "off", "on", start), (OPEN_CONTACT, "on", "off", start + 18),
        ):
            ha.states[entity] = new
            await state.on_ha_event({
                "event_type": "state_changed", "time_fired_ts": at,
                "data": {"entity_id": entity, "old_state": {"state": old}, "new_state": {"state": new}},
            })
            await state._garage_arrivals[door.id]

    asyncio.run(trip())
    events = state.store.events()
    assert [event["action"] for event in events] == ["garage_opening", "unlock"]
    assert {event["source"] for event in events} == {expected_source}
    assert {event["person"] for event in events} == ({"Kim"} if expected_source == "app" else {None})


def test_garage_fault_notifies_owners_once_and_recovers_after_restart(garage_cfg):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    ha = FakeHa({CLOSED_CONTACT: "unavailable", OPEN_CONTACT: "on"})
    state = make_state(garage_cfg, ha)
    for role in ("owner", "user"):
        state.store.add_device(role, role, role)
        state.store.set_apns(role, f"push-{role}", role, {})
    state.store.set_garage_access("user", door.id, allowed=True)

    for now in (1000, 1119):
        asyncio.run(state._open_alert_tick(now))
    assert state.apns.sent == []
    asyncio.run(state._open_alert_tick(1120))
    assert [push["token"] for push in state.apns.sent] == ["push-owner"]
    fault = state.apns.sent[0]["payload"]
    assert fault["aps"]["alert"]["subtitle"] == "Stängdgivaren svarar inte"
    assert fault["aps"]["category"] == "GARAGE_EVENT"
    assert fault["door"] == door.id

    restarted = make_state(garage_cfg, ha)
    ha.states[OPEN_CONTACT] = "unavailable"
    for now in (1130, 1400):
        asyncio.run(restarted._open_alert_tick(now))
    assert restarted.apns.sent == []

    ha.states.update({CLOSED_CONTACT: "off", OPEN_CONTACT: "on"})
    for now in (1410, 1439, 1440, 1500):
        asyncio.run(restarted._open_alert_tick(now))
    assert [push["token"] for push in restarted.apns.sent] == ["push-owner"]
    recovery = restarted.apns.sent[0]["payload"]["aps"]
    assert recovery["alert"]["subtitle"] == "Portläget kan läsas igen"
    assert recovery["interruption-level"] == "passive"
    assert "sound" not in recovery


def test_garage_conflict_is_debounced(garage_cfg):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    ha = FakeHa({CLOSED_CONTACT: "off", OPEN_CONTACT: "off"})
    state = make_state(garage_cfg, ha)
    state.store.add_device("owner", "Owner", "owner")
    state.store.set_apns("owner", "push-owner", "Owner", {})
    asyncio.run(state._open_alert_tick(1000))
    ha.states[OPEN_CONTACT] = "on"
    asyncio.run(state._open_alert_tick(1015))
    ha.states[OPEN_CONTACT] = "off"
    asyncio.run(state._open_alert_tick(1030))
    asyncio.run(state._open_alert_tick(1059))
    assert state.apns.sent == []
    asyncio.run(state._open_alert_tick(1060))
    assert state.apns.sent[0]["payload"]["aps"]["alert"]["subtitle"] == "Givarna motsäger varandra"


@pytest.mark.parametrize("stop", [False, True])
def test_garage_travel_alert_detects_a_contact_stuck_at_the_origin(
    garage_cfg, monkeypatch, stop,
):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    door.closed_sensor = door.open_sensor = None
    door.contact_control = True
    monkeypatch.setattr("app.main._GARAGE_CONFIRM_DELAY", 0)
    monkeypatch.setattr("app.main.time.time", lambda: 1000)
    ha = FakeHa({CLOSED_CONTACT: "off", OPEN_CONTACT: "on", MOVING_SENSOR: "off"},
                on_press=lambda fake, button: fake.states.update(
                    {MOVING_SENSOR: "off" if button == STOP_BUTTON else "on"}))
    state = make_state(garage_cfg, ha)
    state.store.add_device("owner", "Owner", "owner")
    state.store.set_apns("owner", "push-owner", "Owner", {})

    assert asyncio.run(state.do_action(door.id, "open")) == {"ok": True, "confirmed": False}
    if stop:
        ha.states[CLOSED_CONTACT] = "on"
        assert asyncio.run(state.do_action(door.id, "stop")) == {"ok": True, "confirmed": True}
    asyncio.run(state._open_alert_tick(1044))
    assert state.apns.sent == []
    asyncio.run(state._open_alert_tick(1045))
    if stop:
        assert state.apns.sent == []
        return
    assert state.apns.sent[0]["payload"]["aps"]["alert"]["subtitle"] == "Porten nådde inget bekräftat ändläge"
    assert asyncio.run(state.door_state(door))["garage_position"] == "unknown"
    ha.states[MOVING_SENSOR] = "off"
    assert asyncio.run(state.do_action(door.id, "open"))["ok"] is False
    restarted = make_state(garage_cfg, ha)
    for now in (1060, 1150):
        asyncio.run(restarted._open_alert_tick(now))
    assert restarted.apns.sent == []


@pytest.mark.parametrize(("closed", "opened", "moving", "allowed"), [
    ("on", "on", "off", True),
    ("off", "on", "off", False),
    ("on", "off", "off", False),
    ("off", "off", "off", False),
    ("unavailable", "on", "off", False),
    ("on", "on", "unavailable", False),
    ("on", "on", "on", False),
])
def test_directed_pulse_requires_a_confirmed_idle_between_position(
    garage_cfg, monkeypatch, closed, opened, moving, allowed,
):
    door = garage_cfg.doors[0]
    door.closed_contact = CLOSED_CONTACT
    door.open_contact = OPEN_CONTACT
    door.contact_control = True
    monkeypatch.setattr("app.main._GARAGE_CONFIRM_DELAY", 0)
    ha = FakeHa({CLOSED_CONTACT: closed, OPEN_CONTACT: opened, MOVING_SENSOR: moving},
                on_press=lambda fake, _: fake.states.update({MOVING_SENSOR: "on"}))
    state = make_state(garage_cfg, ha)
    assert asyncio.run(state.do_action(door.id, "pulse"))["ok"] is allowed
    assert ha.calls == ([("button", "press", {"entity_id": PULSE_BUTTON})] if allowed else [])


def test_a_door_between_the_sensors_is_unknown_not_closed(garage_cfg):
    ha = FakeHa({CLOSED_SENSOR: "off", OPEN_SENSOR: "off", MOVING_SENSOR: "on"})
    state = make_state(garage_cfg, ha)

    door = asyncio.run(state.door_state(garage_cfg.doors[0]))

    assert door["open"] is None      # aldrig "stängd" på en gissning
    assert door["moving"] is True


def test_a_garage_without_end_sensors_is_not_tracked(garage_cfg):
    """Utan givare vet reläet inte var porten är — och säger det."""
    cfg = Config(
        apns_key_path=garage_cfg.apns_key_path,
        apns_key_id=garage_cfg.apns_key_id,
        apns_team_id=garage_cfg.apns_team_id,
        data_dir=garage_cfg.data_dir,
        doors=[Door(id="garage", name="Garageport", kind="garage",
                    moving_sensor=MOVING_SENSOR, pulse_button=PULSE_BUTTON)],
    )
    state = make_state(cfg, FakeHa({MOVING_SENSOR: "off"}))

    door = asyncio.run(state.door_state(cfg.doors[0]))

    assert door["tracking"] is False
    assert door["open"] is None
    assert door["moving"] is False


def test_an_untracked_garage_can_be_activated(garage_cfg, monkeypatch):
    """Utan givare är "pulse" den enda åtgärden — och den ska gå igenom."""
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)
    cfg = Config(
        apns_key_path=garage_cfg.apns_key_path,
        apns_key_id=garage_cfg.apns_key_id,
        apns_team_id=garage_cfg.apns_team_id,
        data_dir=garage_cfg.data_dir,
        doors=[Door(id="garage", name="Garageport", kind="garage",
                    moving_sensor=MOVING_SENSOR, pulse_button=PULSE_BUTTON)],
    )
    ha = FakeHa({MOVING_SENSOR: "off"},
                on_press=lambda h, _e: h.states.update({MOVING_SENSOR: "on"}))
    state = make_state(cfg, ha)

    result = asyncio.run(state.do_action("garage", "pulse"))

    assert ha.calls == [("button", "press", {"entity_id": PULSE_BUTTON})]
    assert result == {"ok": True, "confirmed": True}


def test_a_lock_door_still_reports_kind_lock(cfg):
    state = make_state(cfg, FakeHa({"lock.front": "locked"}))

    door = asyncio.run(state.door_state(cfg.doors[0]))

    assert door["kind"] == "lock"
    assert door["locked"] is True


# -- actions -----------------------------------------------------------------

def test_open_presses_the_open_button_and_confirms_the_door_left(garage_cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)

    def opened(ha: FakeHa, entity_id: str) -> None:
        # Porten börjar gå: stängdgivaren släpper och rörelseflaggan går på.
        ha.states = {CLOSED_SENSOR: "off", OPEN_SENSOR: "off", MOVING_SENSOR: "on"}

    ha = FakeHa(closed(), on_press=opened)
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "open", {"person": "Claes"}))

    assert ha.calls == [("button", "press", {"entity_id": OPEN_BUTTON})]
    assert result == {"ok": True, "confirmed": True}


def test_close_presses_the_close_button(garage_cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)
    ha = FakeHa(
        {CLOSED_SENSOR: "off", OPEN_SENSOR: "on", MOVING_SENSOR: "off"},
        on_press=lambda h, _e: h.states.update(
            {OPEN_SENSOR: "off", MOVING_SENSOR: "on"}
        ),
    )
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "close"))

    assert ha.calls == [("button", "press", {"entity_id": CLOSE_BUTTON})]
    assert result["ok"] is True
    assert result["confirmed"] is True


def test_opening_an_open_door_is_refused_with_a_reason(garage_cfg):
    ha = FakeHa({CLOSED_SENSOR: "off", OPEN_SENSOR: "on", MOVING_SENSOR: "off"})
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "open"))

    assert result == {"ok": False, "confirmed": False, "detail": "already open"}
    assert ha.calls == []            # inget klick, ingen impuls


def test_closing_a_closed_door_is_refused(garage_cfg):
    ha = FakeHa(closed())
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "close"))

    assert result["detail"] == "already closed"
    assert ha.calls == []


def test_stop_is_refused_while_the_door_stands_still(garage_cfg):
    ha = FakeHa(closed())
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "stop"))

    assert result["detail"] == "not moving"
    assert ha.calls == []


def test_stop_is_allowed_while_the_door_moves(garage_cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)
    ha = FakeHa(
        {CLOSED_SENSOR: "off", OPEN_SENSOR: "off", MOVING_SENSOR: "on"},
        on_press=lambda h, _e: h.states.update({MOVING_SENSOR: "off"}),
    )
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "stop"))

    assert ha.calls == [("button", "press", {"entity_id": STOP_BUTTON})]
    assert result == {"ok": True, "confirmed": True}


def test_pulse_is_refused_at_an_end_position(garage_cfg):
    for states in (
        closed(),
        {CLOSED_SENSOR: "off", OPEN_SENSOR: "on", MOVING_SENSOR: "off"},
    ):
        ha = FakeHa(states)
        state = make_state(garage_cfg, ha)

        result = asyncio.run(state.do_action("garage", "pulse"))

        assert result["detail"] == "not between"
        assert ha.calls == []


def test_pulse_continues_a_door_stuck_between_the_sensors(garage_cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)
    ha = FakeHa(
        {CLOSED_SENSOR: "off", OPEN_SENSOR: "off", MOVING_SENSOR: "off"},
        on_press=lambda h, _e: h.states.update({MOVING_SENSOR: "on"}),
    )
    state = make_state(garage_cfg, ha)

    result = asyncio.run(state.do_action("garage", "pulse"))

    assert ha.calls == [("button", "press", {"entity_id": PULSE_BUTTON})]
    assert result == {"ok": True, "confirmed": True}


def test_a_garage_without_end_sensors_cannot_confirm(garage_cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)
    cfg = Config(
        apns_key_path=garage_cfg.apns_key_path,
        apns_key_id=garage_cfg.apns_key_id,
        apns_team_id=garage_cfg.apns_team_id,
        data_dir=garage_cfg.data_dir,
        doors=[Door(id="garage", name="Garageport", kind="garage", open_button=OPEN_BUTTON)],
    )
    state = make_state(cfg, FakeHa({}))

    result = asyncio.run(state.do_action("garage", "open"))

    assert result == {"ok": True, "confirmed": None}


def test_a_lock_action_on_a_garage_is_rejected(garage_cfg):
    from fastapi import HTTPException

    state = make_state(garage_cfg, FakeHa(closed()))

    with pytest.raises(HTTPException) as error:
        asyncio.run(state.do_action("garage", "unlock"))

    assert error.value.status_code == 400


# -- events ------------------------------------------------------------------

def sensor_event(entity_id: str, state: str) -> dict:
    return {
        "event_type": "state_changed",
        "time_fired_ts": 1795534493.9,
        "data": {"entity_id": entity_id, "new_state": {"state": state}},
    }


def test_arriving_at_the_open_position_is_an_event(garage_cfg):
    mapped = from_ha(garage_cfg, sensor_event(OPEN_SENSOR, "on"))

    assert mapped is not None
    assert mapped["door"] == "garage"
    assert mapped["action"] == "unlock"      # "upplåst" = öppnad
    assert mapped["door_open"] is True


def test_arriving_at_the_closed_position_is_an_event(garage_cfg):
    mapped = from_ha(garage_cfg, sensor_event(CLOSED_SENSOR, "on"))

    assert mapped["action"] == "lock"
    assert mapped["door_open"] is False


def test_leaving_a_position_is_not_an_event(garage_cfg):
    """Bara den positiva flanken blir en händelse — annars dubblas varje resa."""
    assert from_ha(garage_cfg, sensor_event(OPEN_SENSOR, "off")) is None
    assert from_ha(garage_cfg, sensor_event(CLOSED_SENSOR, "off")) is None


def test_an_unrelated_sensor_is_ignored(garage_cfg):
    assert from_ha(garage_cfg, sensor_event("binary_sensor.kallare", "on")) is None


def test_a_garage_event_is_credited_to_the_app_that_pressed(garage_cfg, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "_GARAGE_CONFIRM_DELAY", 0)
    ha = FakeHa(closed())
    state = make_state(garage_cfg, ha)

    asyncio.run(state.do_action("garage", "open", {"person": "Claes", "name": "iPhone"}))
    asyncio.run(state.on_ha_event(sensor_event(OPEN_SENSOR, "on")))

    stored = state.store.last_event("garage")
    assert stored["person"] == "Claes"
    assert stored["source"] == "app"
    assert stored["method"] == "App"


def test_closing_right_after_opening_is_not_an_auto_relock(garage_cfg):
    """En port som stängs 10 s efter att den öppnats är bara stängd."""
    state = make_state(garage_cfg, FakeHa(closed()))
    opened = from_ha(garage_cfg, sensor_event(OPEN_SENSOR, "on"))
    closed_event = from_ha(garage_cfg, sensor_event(CLOSED_SENSOR, "on"))
    closed_event["ts"] = opened["ts"] + 10

    state._classify_auto_relock(opened)
    state._track_unlock(opened)
    state._classify_auto_relock(closed_event)

    assert closed_event["source"] == "unattributed"


def test_the_notification_says_opened_not_unlocked(garage_cfg):
    state = make_state(garage_cfg, FakeHa(closed()))
    event = from_ha(garage_cfg, sensor_event(OPEN_SENSOR, "on"))

    payload = state._payload(event, garage_cfg.doors[0])

    assert payload["aps"]["alert"]["title"] == "Garageport"
    assert payload["aps"]["alert"]["body"].startswith("Öppnades")
