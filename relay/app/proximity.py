"""Proximity unlock — the door node's signed offer, verified here.

The node next to a door has no network. It hands a signed, single-use *offer*
(counter, epoch, nonce and — if it has a sensor — whether a body is standing
there) to the phone over BLE. The phone signs a challenge built from that offer
and posts both to ``/proximity/unlock``.

Nothing in the request is trusted on its own:

- the door identity is derived from the lock entity, never from the caller,
- the offer must verify against a **node** key registered for that door,
- the request must verify against the **device** key registered for that phone,
- the counter must be one the relay has never seen (replay),
- and policy decides the rest: presence, home, time window, rate.

Two signatures, one fresh counter, and a policy that refuses to be clever.
Presence ``unknown`` is not consent, and a phone that is not home cannot open a
door from town.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

PROTO_VERSION = 1
PRESENCE_UNKNOWN = 0xFF

# Reasons. Kept short and stable - they are logged, never shown to a passer-by.
UNKNOWN_DOOR = "unknown_door"
DOOR_HAS_NO_LOCK = "door_has_no_lock"
DOOR_NOT_ALLOWED = "door_not_allowed"
UNKNOWN_NODE = "unknown_node"
NODE_DISABLED = "node_disabled"
BAD_OFFER = "bad_offer"
BAD_NODE_SIGNATURE = "bad_node_signature"
UNKNOWN_DEVICE_KEY = "unknown_device_key"
BAD_DEVICE_SIGNATURE = "bad_device_signature"
REPLAY = "replay"
PRESENCE_ABSENT = "presence_absent"
NOT_HOME = "not_home"
OUTSIDE_WINDOW = "outside_window"
RATE_LIMITED = "rate_limited"


class ProximityError(ValueError):
    """A request the relay refuses, carrying a stable reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- Protocol (identical to proximity_protocol.py in the integration) --------


def door_id_for(lock_entity_id: str) -> bytes:
    """A door's identity is derived from its lock entity, never invented."""
    return hashlib.sha256(f"hemnyckel-door:{lock_entity_id}".encode()).digest()[:8]


def offer_digest(
    door_id: bytes, counter: int, epoch: bytes, nonce: bytes, presence: int
) -> bytes:
    return hashlib.sha256(
        b"HKN1-offer"
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + nonce
        + bytes([presence])
    ).digest()


def unlock_digest(
    door_id: bytes,
    counter: int,
    epoch: bytes,
    node_nonce: bytes,
    client_nonce: bytes,
    device_id: bytes,
) -> bytes:
    return hashlib.sha256(
        b"HKN1-unlock"
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + node_nonce
        + client_nonce
        + device_id
    ).digest()


def _verify(pubkey_hex: str, signature_hex: str, digest: bytes) -> bool:
    try:
        key = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), bytes.fromhex(pubkey_hex)
        )
        key.verify(
            bytes.fromhex(signature_hex), digest, ec.ECDSA(Prehashed(hashes.SHA256()))
        )
    except Exception:  # noqa: BLE001 - any failure is "does not verify"
        return False
    return True


@dataclass(frozen=True)
class Offer:
    door_id: bytes
    counter: int
    epoch: bytes
    node_nonce: bytes
    presence: int
    node_sig: str
    client_nonce: bytes
    device_sig: str

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Offer:
        """Parse and validate shapes. Raises BAD_OFFER, never a raw exception."""
        try:
            epoch = bytes.fromhex(payload["node_epoch"])
            node_nonce = bytes.fromhex(payload["node_nonce"])
            client_nonce = bytes.fromhex(payload["client_nonce"])
            counter = int(payload["counter"])
        except (KeyError, TypeError, ValueError) as err:
            raise ProximityError(BAD_OFFER) from err

        if len(epoch) != 8 or len(node_nonce) != 16 or len(client_nonce) != 16:
            raise ProximityError(BAD_OFFER)
        if not 0 <= counter < 2**32:
            raise ProximityError(BAD_OFFER)

        raw_presence = payload.get("presence")
        presence = PRESENCE_UNKNOWN if raw_presence is None else int(bool(raw_presence))

        return cls(
            door_id=b"",  # filled in by the caller, from the door's lock entity
            counter=counter,
            epoch=epoch,
            node_nonce=node_nonce,
            presence=presence,
            node_sig=str(payload.get("node_sig", "")),
            client_nonce=client_nonce,
            device_sig=str(payload.get("sig", "")),
        )

    def with_door(self, door_id: bytes) -> Offer:
        return Offer(
            door_id=door_id,
            counter=self.counter,
            epoch=self.epoch,
            node_nonce=self.node_nonce,
            presence=self.presence,
            node_sig=self.node_sig,
            client_nonce=self.client_nonce,
            device_sig=self.device_sig,
        )

    def verify_node(self, node_pubkey_hex: str) -> bool:
        return _verify(
            node_pubkey_hex,
            self.node_sig,
            offer_digest(
                self.door_id, self.counter, self.epoch, self.node_nonce, self.presence
            ),
        )

    def verify_device(self, device_pubkey_hex: str, device_id: str) -> bool:
        return _verify(
            device_pubkey_hex,
            self.device_sig,
            unlock_digest(
                self.door_id,
                self.counter,
                self.epoch,
                self.node_nonce,
                self.client_nonce,
                device_id.encode(),
            ),
        )


# --- Policy -----------------------------------------------------------------


def in_window(hour: int, start: int, end: int) -> bool:
    """A local hour inside [start, end), where start > end wraps midnight."""
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


@dataclass(frozen=True)
class Policy:
    window_from: int = 6
    window_to: int = 23
    rate_seconds: float = 30.0
    require_home: bool = True
    # Until a mmWave sensor is fitted the node reports "unknown", which is not
    # consent - so this stays off until the sensor exists. With it on, only
    # `presence: true` (a body at the door) passes.
    require_presence: bool = False


def decide(
    *,
    hour: int,
    now: float,
    last_accepted: float | None,
    person_home: bool,
    presence: int,
    policy: Policy,
) -> str | None:
    """The policy half of the decision. Returns a reason, or None to allow."""
    if policy.require_presence and presence != 1:
        return PRESENCE_ABSENT
    if not in_window(hour, policy.window_from, policy.window_to):
        return OUTSIDE_WINDOW
    if policy.require_home and not person_home:
        return NOT_HOME
    if last_accepted is not None and now - last_accepted < policy.rate_seconds:
        return RATE_LIMITED
    return None
