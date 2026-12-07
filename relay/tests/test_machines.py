import asyncio
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import replace

from fastapi.testclient import TestClient

from app.config import Config
from app.machines import APPLIANCES, MachineLab, _analyse, _profile
from app.main import create_app
from app.store import Store
from app.wall_connector import _status


def samples(start=1000, end=1300):
    return [
        {"at": at, "l1": 4.0, "l2": 14.0 + (7.0 if start + 90 <= at < end - 30 else 0),
         "l3": 3.0, "watts": None}
        for at in range(start - 120, end, 5)
    ]


def test_delayed_heat_and_replay_use_matched_readings():
    rows = samples()
    result = _analyse(rows, 1000, 1300, 20)
    assert result["delta"] == [0, 7, 0]
    assert 90 <= result["peak_after"] <= 100
    assert result["replays"][1]["peak"] == 21
    assert result["replays"][2]["peak"] == 14
    runs = [{"analysis": result, "active": False}] * 3
    profile = _profile(APPLIANCES["dryer"], runs, [4, 14, 3], 20)
    assert profile["prediction"] == [4, 21, 3]
    assert profile["status"] == "risk"
    assert profile["replay"]["phase"] != 1
    assert _profile(APPLIANCES["dryer"], runs[:2], [4, 14, 3], 20)["status"] == "learning"
    assert _profile(APPLIANCES["dryer"], runs, [4, None, 3], 20)["status"] == "offline"
    assert _analyse(rows[:30], 1000, 1300, 20)["quality"] == "missing"


def test_recorded_phase_does_not_replace_observation_and_new_wiring_needs_new_runs(tmp_path):
    dryer = APPLIANCES["dryer"]
    lab = MachineLab(Config(), None, Store(tmp_path), None)
    analysis = _analyse(samples(), 1000, 1300, 20)
    runs = [{"analysis": analysis, "active": False, "start": at} for at in (4000, 2500, 1000)]
    amps = [4, 14, 3]
    profile = _profile(replace(dryer, phase_count=1, connected_phases=(0,)), runs, amps, 20)
    assert profile["connected_phases"] == (0,) and profile["observed_phases"] == (1,)
    assert profile["status"] == "phase_mismatch"
    assert profile["allowance"] is None and profile["replay"] is None

    lab.save_appliance(replace(dryer, phase_count=1, connected_phases=(1,)), 5000)
    match = _profile(lab.catalog()["dryer"], runs, amps, 20)
    assert match["used"] == 3 and match["replay"] is not None
    lab.save_appliance(replace(dryer, phase_count=1, connected_phases=(2,)), 6000)
    reloaded = MachineLab(Config(), None, Store(tmp_path), None).catalog()["dryer"]
    new = _profile(reloaded, runs, amps, 20)
    assert new["connected_phases"] == (2,) and new["observations"] == 3
    assert new["used"] == 0 and new["replay"] is None


def test_existing_catalog_migrates_without_assuming_connected_phases(tmp_path):
    with closing(sqlite3.connect(tmp_path / "hemnyckel.db")) as db:
        db.executescript("""
            CREATE TABLE machine_catalog (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, symbol TEXT NOT NULL, minutes INTEGER NOT NULL,
                phase_count INTEGER, portable INTEGER NOT NULL, archived INTEGER NOT NULL
            );
            INSERT INTO machine_catalog VALUES ('hob', 'Vår häll', 'cooktop', 60, 2, 0, 0);
        """)
    hob = MachineLab(Config(), None, Store(tmp_path), None).catalog()["hob"]
    assert hob.title == "Vår häll" and hob.phase_count == 2 and hob.connected_phases is None


def test_multiphase_requires_evidence_on_each_phase_and_never_replays_one_leg():
    hob = APPLIANCES["hob"]
    amps = [4, 14, 3]
    primary = _analyse(samples(), 1000, 1300, 20)
    one_phase = {"analysis": primary, "active": False}
    profile = _profile(hob, [one_phase] * 4, amps, 20)
    assert profile["status"] == "partial"
    assert profile["prediction"] is None and profile["replay"] is None

    left = {"analysis": primary | {"delta": [7, 5, 0.1], "phase": 0}, "active": False}
    right = {"analysis": primary | {"delta": [5, 7, 0.1], "phase": 1}, "active": False}
    profile = _profile(hob, [left, right, left, one_phase], amps, 20)
    assert profile["observed_phases"] == (0, 1)
    assert profile["prediction"] == [11, 21, 3.1] and profile["replay"] is None
    portable = _profile(APPLIANCES["vacuum"], [one_phase] * 3, amps, 20)
    assert portable["replay"] is None


def test_wall_connector_distinguishes_plugged_from_charging_and_logs_continuous_sessions(tmp_path):
    assert _status("on", "off", 2) == "plugged"
    assert _status("on", "on", None) == "connected_unknown"
    assert _status("on", "on", 7300) == "charging"
    assert _status("off", "off", 1) == "disconnected"
    assert _status(None, None, None) == "unknown"
    store = Store(tmp_path)
    lab = MachineLab(Config(), None, store, None)
    for now in range(1000, 1020, 5):
        lab._observe_ev(now, "plugged")
    assert store.machine_auto_run("ev") is None
    lab._observe_ev(1030, "charging")
    lab._observe_ev(1035, "charging")
    assert store.machine_auto_run("ev") is None
    lab._observe_ev(1040, "charging")
    assert store.machine_auto_run("ev")["start"] == 1030
    dish_id = uuid.uuid4().hex
    store.start_machine_auto(dish_id, 1050, 2000)
    for now in range(1110, 1200, 5):
        lab._observe_ev(now, "unknown")
    assert store.machine_auto_run("ev") is not None
    for now in range(1200, 1260, 5):
        lab._observe_ev(now, "plugged")
    assert store.machine_auto_run("ev") is None
    assert store.machine_auto_run()["id"] == dish_id
    assert next(run for run in store.machine_runs(0) if run["machine"] == "ev")["end"] == 1200


def test_dishwasher_requires_sustained_power_and_merges_manual_mark(tmp_path):
    store = Store(tmp_path)
    cfg = Config(dishwasher_power_entity="sensor.dishwasher")
    lab = MachineLab(cfg, None, store, None)
    dish = APPLIANCES["dishwasher"]
    mark = uuid.uuid4().hex
    lab.set_auto(True, 990)
    lab.mark(mark, dish, 1000, 1000)
    lab._observe_dishwasher(1001, 2000)
    lab._observe_dishwasher(1006, 2)
    assert store.machine_auto_run() is None
    for now in range(1020, 1050, 5):
        lab._observe_dishwasher(now, 45)
    assert store.machine_auto_run()["id"] == mark
    assert lab.mark(uuid.uuid4().hex, dish, 1060, 1060)["id"] == mark

    for now in range(1100, 1100 + 1000, 5):
        lab._observe_dishwasher(now, 1)
    assert store.machine_auto_run() is not None
    lab._observe_dishwasher(2100, None)
    for now in range(2110, 2110 + 1200, 5):
        lab._observe_dishwasher(now, 1)
    assert store.machine_auto_run() is None
    assert store.machine_run(mark)["end"] == 2110


def test_overlapping_marks_keep_history_but_do_not_teach_profile(tmp_path):
    store = Store(tmp_path)
    lab = MachineLab(Config(), None, store, None)
    for row in samples():
        store.add_machine_sample(row["at"], [row["l1"], row["l2"], row["l3"]], None)
    store.add_machine_run("dryer", "dryer", 1000, 1300, 1400)
    store.add_machine_run("oven", "oven", 1100, 1300, 1400)
    lab._maintain(1500)
    overview = store.machine_runs(0)
    assert len(overview) == 2 and all('"quality": "overlap"' in row["analysis"] for row in overview)
    store.hide_machine("oven")
    lab._maintain(1560)
    assert '"quality": "usable"' in store.machine_run("dryer")["analysis"]


def test_phase_alert_requires_continuity_then_rearms_after_cooldown(tmp_path):
    sent = []

    async def push(*args):
        sent.append(args)

    async def measure():
        lab = MachineLab(Config(), None, Store(tmp_path), push)
        for now in range(2000, 2060, 5):
            await lab._phase_alert(now, [21, 0, None])
        assert not sent
        await lab._phase_alert(2060, [21, 0, None])
        for now in range(2065, 4000, 5):
            await lab._phase_alert(now, [21, 0, None])
        assert sent == [(0, 21)]
        for now in range(4000, 4060, 5):
            await lab._phase_alert(now, [18.9, 0, None])
        for now in range(4060, 4130, 5):
            await lab._phase_alert(now, [20.1, 0, None])
        assert sent == [(0, 21), (0, 20.1)]

    asyncio.run(measure())


def test_household_can_mark_and_correct_but_only_owner_can_enable_auto(tmp_path):
    cfg = Config(data_dir=str(tmp_path), machine_lab_enabled=True, dishwasher_power_entity="sensor.dishwasher",
                 phase_current_entities=["sensor.l1", "sensor.l2", "sensor.l3"])
    app = create_app(cfg)
    store = app.state.hmk.store
    for role in ("owner", "user", "guest"):
        store.add_device(role, role, role=role)
    with TestClient(app) as client:
        user = {"Authorization": "Bearer user"}
        owner = {"Authorization": "Bearer owner"}
        guest = {"Authorization": "Bearer guest"}
        path = "/api/energy/machines"
        mark = {"id": str(uuid.uuid4()), "machine": "washer", "start": time.time() - 150}
        assert client.get(path, headers=guest).status_code == 403
        assert client.post(path, headers=guest, json=mark).status_code == 403
        assert client.put(path + "/auto", headers=user, json={"enabled": True}).status_code == 403
        assert client.put(path + "/auto", headers=owner, json={"enabled": True}).status_code == 200
        assert client.put(path + "/alert", headers=user, json={"enabled": True}).status_code == 200
        for _ in range(2):
            assert client.post(path, headers=user, json=mark).status_code == 200
        board = client.get(path, headers=owner).json()
        assert board["auto"] and not board["alert"] and len(board["runs"]) == 1
        assert client.get(path, headers=user).json()["alert"]
        endpoint = path + "/" + board["runs"][0]["id"]
        assert client.put(endpoint, headers=user,
                          json={"machine": "dryer", "start": mark["start"], "end": time.time()}).status_code == 200
        assert client.get(path, headers=owner).json()["runs"][0]["machine"] == "dryer"
        assert client.delete(endpoint, headers=user).status_code == 200
        assert client.get(path, headers=owner).json()["runs"] == []


def test_owner_catalog_edits_preserve_family_history_and_hide_archived_entries(tmp_path):
    cfg = Config(data_dir=str(tmp_path), machine_lab_enabled=True, wall_connector_entity_prefix="box",
                 phase_current_entities=["sensor.l1", "sensor.l2", "sensor.l3"])
    app = create_app(cfg)
    for role in ("owner", "user", "guest"):
        app.state.hmk.store.add_device(role, role, role=role)
    with TestClient(app) as client:
        user = {"Authorization": "Bearer user"}
        owner = {"Authorization": "Bearer owner"}
        path = "/api/energy/machines"
        assert client.put(path + "/ev-auto", headers=user, json={"enabled": True}).status_code == 403
        assert client.put(path + "/ev-auto", headers=owner, json={"enabled": True}).status_code == 200
        default = client.get(path, headers=user).json()
        assert default["phase_assignment_editable"]
        ev = next(item for item in default["appliances"] if item["id"] == "ev")
        assert default["wall_connector"]["status"] == "unknown" and ev["phase_count"] == 3
        identifier = "custom_" + uuid.uuid4().hex
        uri = path + "/catalog/" + identifier
        entry = {"title": "Köksapparat", "minutes": 30, "phase_count": 2}
        assert client.put(uri, headers=user, json=entry).status_code == 403
        for invalid in ([0], [1, 1], [1, 3], [1, True]):
            payload = entry | {"connected_phases": invalid}
            assert client.put(uri, headers=owner, json=payload).status_code == 422
        assert client.put(uri, headers=owner, json=entry | {"connected_phases": [2, 0]}).status_code == 200
        portable = entry | {"connected_phases": [2, 0], "portable": True}
        assert client.put(uri, headers=owner, json=portable).status_code == 422
        mark = {"id": str(uuid.uuid4()), "machine": identifier, "start": time.time() - 150}
        assert client.post(path, headers=user, json=mark).status_code == 200
        assert client.put(uri, headers=owner, json=entry | {"archived": True}).status_code == 200
        board = client.get(path, headers=user).json()
        profile = next(p for p in board["appliances"] if p["id"] == identifier)
        assert profile["archived"] and profile["connected_phases"] == [0, 2]
        assert board["runs"][0]["machine"] == identifier
        assert client.post(path, headers=user, json=mark | {"id": str(uuid.uuid4())}).status_code == 422
        assert client.put(uri, headers=owner, json=entry | {"connected_phases": None}).status_code == 200
        board = client.get(path, headers=user).json()
        assert next(p for p in board["appliances"] if p["id"] == identifier)["connected_phases"] is None
