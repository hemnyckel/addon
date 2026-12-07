import asyncio
import time
import uuid
from fastapi.testclient import TestClient

from app.config import Config
from app.main import create_app
from app.machines import APPLIANCES, MachineLab, _analyse, _profile
from app.store import Store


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
