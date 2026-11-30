"""Proximity unlock: the wire format, the policy, and the refusal reasons."""

from __future__ import annotations

import asyncio

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed
from fastapi import HTTPException

from app import proximity
from app.config import Config, Door
from app.main import State

DEVICE_ID = "dev-claes"
PERSON = "Claes"
EPOCH = bytes.fromhex("0011223344556677")
NODE_NONCE = bytes.fromhex("8899aabbccddeeff8899aabbccddeeff")
CLIENT_NONCE = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")


def pub_hex(key: ec.EllipticCurvePrivateKey) -> str:
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    ).hex()


def sign(key: ec.EllipticCurvePrivateKey, digest: bytes) -> str:
    return key.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256()))).hex()


def payload(
    node_key: ec.EllipticCurvePrivateKey,
    device_key: ec.EllipticCurvePrivateKey,
    door_id: bytes,
    *,
    counter: int = 1,
    presence: int = 0xFF,
    device_id: str = DEVICE_ID,
) -> dict:
    node_digest = proximity.offer_digest(door_id, counter, EPOCH, NODE_NONCE, presence)
    device_digest = proximity.unlock_digest(
        door_id, counter, EPOCH, NODE_NONCE, CLIENT_NONCE, device_id.encode()
    )
    return {
        "door": "front",
        "counter": counter,
        "node_epoch": EPOCH.hex(),
        "node_nonce": NODE_NONCE.hex(),
        "client_nonce": CLIENT_NONCE.hex(),
        "presence": None if presence == 0xFF else bool(presence),
        "node_sig": sign(node_key, node_digest),
        "sig": sign(device_key, device_digest),
    }


# --- protocol ---------------------------------------------------------------


class TestProtocol:
    def test_door_id_is_derived_from_the_lock_entity(self) -> None:
        assert proximity.door_id_for("lock.ytterdorren").hex() == "ed506b18f77420db"

    def test_offer_digest_vector_matches_the_firmware(self) -> None:
        assert (
            proximity.offer_digest(
                bytes.fromhex("ed506b18f77420db"), 7, EPOCH, NODE_NONCE, 0xFF
            ).hex()
            == "6e6c52f94dfba4621417ddb9cff2b7188d231d6403ef749ec3155f660b6ae925"
        )

    def test_unlock_digest_vector_matches_the_firmware(self) -> None:
        assert (
            proximity.unlock_digest(
                bytes.fromhex("ed506b18f77420db"),
                7,
                EPOCH,
                NODE_NONCE,
                CLIENT_NONCE,
                b"poc-device",
            ).hex()
            == "e8db5c4d1f3a3ba9fc448e59b57011a7a970cb8713aa0d4b459c528aafd83707"
        )

    def test_unknown_presence_parses_as_unknown(self) -> None:
        node = ec.generate_private_key(ec.SECP256R1())
        device = ec.generate_private_key(ec.SECP256R1())
        offer = proximity.Offer.from_payload(
            payload(node, device, b"\x00" * 8, presence=0xFF)
        )
        assert offer.presence == proximity.PRESENCE_UNKNOWN

    def test_bad_frames_are_refused_with_a_reason(self) -> None:
        with pytest.raises(proximity.ProximityError) as err:
            proximity.Offer.from_payload({"counter": 1})
        assert err.value.reason == proximity.BAD_OFFER

        with pytest.raises(proximity.ProximityError):
            proximity.Offer.from_payload(
                {
                    "counter": 1,
                    "node_epoch": "00",
                    "node_nonce": NODE_NONCE.hex(),
                    "client_nonce": CLIENT_NONCE.hex(),
                }
            )


# --- policy -----------------------------------------------------------------


class TestPolicy:
    def test_window_wraps_midnight(self) -> None:
        assert proximity.in_window(23, 22, 6)
        assert proximity.in_window(3, 22, 6)
        assert not proximity.in_window(12, 22, 6)
        assert proximity.in_window(12, 0, 0)  # 0..0 means always

    def test_policy_reasons(self) -> None:
        now = 1_000.0
        base = {"hour": 12, "now": now, "last_accepted": None, "person_home": True, "presence": 1}

        assert proximity.decide(**base, policy=proximity.Policy()) is None
        assert (
            proximity.decide(**base, policy=proximity.Policy(window_from=20, window_to=6))
            == proximity.OUTSIDE_WINDOW
        )
        assert (
            proximity.decide(
                **{**base, "person_home": False}, policy=proximity.Policy()
            )
            == proximity.NOT_HOME
        )
        assert (
            proximity.decide(
                **{**base, "last_accepted": now - 5},
                policy=proximity.Policy(rate_seconds=30),
            )
            == proximity.RATE_LIMITED
        )
        assert (
            proximity.decide(
                **{**base, "presence": proximity.PRESENCE_UNKNOWN},
                policy=proximity.Policy(require_presence=True),
            )
            == proximity.PRESENCE_ABSENT
        )
        # unknown presence is not consent, but it is not a "no" either
        assert (
            proximity.decide(
                **{**base, "presence": proximity.PRESENCE_UNKNOWN},
                policy=proximity.Policy(require_presence=False),
            )
            is None
        )


# --- the endpoint -----------------------------------------------------------


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        data_dir=str(tmp_path / "data"),
        doors=[Door(id="front", name="Ytterdörren", lock_entity="lock.front")],
        proximity_window_from=0,
        proximity_window_to=0,
        proximity_rate_seconds=0.0,
    )


@pytest.fixture
def setup(cfg):
    state = State(cfg)
    node_key = ec.generate_private_key(ec.SECP256R1())
    device_key = ec.generate_private_key(ec.SECP256R1())
    door_id = proximity.door_id_for("lock.front")

    state.store.add_device(DEVICE_ID, "Claes")
    state.store.set_apns(DEVICE_ID, "", PERSON, {}, "production")
    state.store.set_device_key(DEVICE_ID, pub_hex(device_key))
    state.store.upsert_node(door_id.hex(), "HK-ed50", pub_hex(node_key))
    state.store.set_presence(PERSON, "home")
    device = dict(state.store.device(DEVICE_ID))
    return state, node_key, device_key, door_id, device


def run(state: State, body: dict, device: dict) -> dict:
    return asyncio.run(state.proximity_unlock(body, device))


class FakeHa:
    # Only the one call the presence gate makes.
    def __init__(self, state: str | None) -> None:
        self.state = state
        self.seen: list[str] = []

    async def entity_state(self, entity_id: str) -> str | None:
        self.seen.append(entity_id)
        return self.state


class TestUnlock:
    def test_dry_run_verifies_without_touching_the_lock(self, setup) -> None:
        state, node_key, device_key, door_id, device = setup
        result = run(state, payload(node_key, device_key, door_id), device)
        assert result == {"ok": True, "dry_run": True, "door": "front", "counter": 1}

    def test_a_replayed_offer_is_refused(self, setup) -> None:
        state, node_key, device_key, door_id, device = setup
        body = payload(node_key, device_key, door_id)
        run(state, body, device)
        with pytest.raises(HTTPException) as err:
            run(state, body, device)
        assert err.value.detail == proximity.REPLAY

    def test_an_unregistered_node_is_refused(self, setup) -> None:
        state, _node_key, device_key, door_id, device = setup
        other = ec.generate_private_key(ec.SECP256R1())
        with pytest.raises(HTTPException) as err:
            run(state, payload(other, device_key, door_id), device)
        assert err.value.detail == proximity.BAD_NODE_SIGNATURE

    def test_a_phone_without_a_key_is_refused(self, setup, cfg) -> None:
        state, node_key, device_key, door_id, device = setup
        state.store._db.execute("DELETE FROM device_keys")
        state.store._db.commit()
        with pytest.raises(HTTPException) as err:
            run(state, payload(node_key, device_key, door_id), device)
        assert err.value.detail == proximity.UNKNOWN_DEVICE_KEY

    def test_a_phone_that_is_not_home_is_refused(self, setup) -> None:
        state, node_key, device_key, door_id, device = setup
        state.store.set_presence(PERSON, "away")
        with pytest.raises(HTTPException) as err:
            run(state, payload(node_key, device_key, door_id), device)
        assert err.value.detail == proximity.NOT_HOME

    def test_a_door_with_a_camera_needs_someone_outside(self, setup, cfg) -> None:
        state, node_key, device_key, door_id, device = setup
        cfg.doors[0].presence_entity = "binary_sensor.door_person"
        state.ha = FakeHa("off")  # type: ignore[assignment]
        with pytest.raises(HTTPException) as err:
            run(state, payload(node_key, device_key, door_id), device)
        assert err.value.detail == proximity.PRESENCE_ABSENT
        assert state.ha.seen == ["binary_sensor.door_person"]  # type: ignore[attr-defined]

    def test_the_camera_opens_the_gate_when_it_sees_someone(self, setup, cfg) -> None:
        state, node_key, device_key, door_id, device = setup
        cfg.doors[0].presence_entity = "binary_sensor.door_person"
        state.ha = FakeHa("on")  # type: ignore[assignment]
        result = run(state, payload(node_key, device_key, door_id, counter=2), device)
        assert result["dry_run"] is True

    def test_rssi_samples_are_kept_and_bounded(self, setup) -> None:
        state, _node_key, _device_key, _door_id, _device = setup
        stored = state.store.add_rssi("dev", "node", [(-60, 1.0), (-55, 2.0), (0, 3.0)])
        assert stored == 2  # the zero is not a measurement
        state.store.prune_rssi(1.5)
        rows = state.store._db.execute("SELECT rssi FROM rssi_samples").fetchall()  # noqa: SLF001
        assert [r[0] for r in rows] == [-55]

    def test_enabled_unlocks_and_then_rate_limits(self, setup, cfg) -> None:
        state, node_key, device_key, door_id, device = setup
        cfg.proximity_enabled = True
        cfg.proximity_rate_seconds = 30.0

        async def fake_action(door_id: str, action: str, device=None) -> dict:
            return {"ok": True, "confirmed": True}

        state.do_action = fake_action  # type: ignore[assignment]

        first = run(state, payload(node_key, device_key, door_id, counter=1), device)
        assert first["ok"] is True and first["dry_run"] is False

        with pytest.raises(HTTPException) as err:
            run(state, payload(node_key, device_key, door_id, counter=2), device)
        assert err.value.detail == proximity.RATE_LIMITED
