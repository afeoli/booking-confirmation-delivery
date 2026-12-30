"""Booking business rules: creation, idempotency, ACK transition, summaries.

Every function here takes the store's candidate state dict and mutates it in
place. They are synchronous on purpose: they run inside JsonFileStore.mutate()
under the store lock, and must never await network I/O.
"""
from __future__ import annotations

import copy
import secrets
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from .codes import generate_unique_code
from .errors import Conflict, NotFound
from .store import StoreCorruptError


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def now_iso() -> str:
    return to_iso(utcnow())


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def ensure_state_shape(state: dict) -> None:
    """Validator passed to JsonFileStore.load for the API store."""
    if not isinstance(state.get("bookings"), dict) or not isinstance(state.get("codes"), dict):
        raise StoreCorruptError("api store must have 'bookings' and 'codes' objects")
    for rid, booking in state["bookings"].items():
        if booking.get("reservationId") != rid:
            raise StoreCorruptError(f"booking key {rid!r} does not match its reservationId")
        delivery = booking.get("delivery")
        if not isinstance(delivery, dict) or "messageId" not in delivery or "status" not in delivery:
            raise StoreCorruptError(f"booking {rid!r} is missing its delivery record")
        code = booking.get("confirmationCode")
        if state["codes"].get(code) != rid:
            raise StoreCorruptError(f"booking {rid!r} is not reachable from the code index")


def new_booking(reservation_id: str, guest: str, code: str, now: datetime) -> dict:
    created = to_iso(now)
    return {
        "reservationId": reservation_id,
        "guest": guest,
        "confirmationCode": code,
        "createdAt": created,
        "delivery": {
            "deliveryId": str(uuid4()),
            "messageId": str(uuid4()),  # stable across every retry
            "status": "PENDING",
            "attempts": 0,
            "nextAttemptAt": created,
            "leaseUntil": None,
            "leaseOwner": None,
            "ackedAt": None,
            "ackId": None,
            "lastError": None,
        },
    }


def create_booking(
    state: dict,
    reservation_id: str,
    guest: str,
    now: datetime,
    rng: Callable[[str], str] = secrets.choice,
) -> tuple[dict, bool]:
    """Idempotent booking creation. Returns (booking, is_replay).

    The code is generated and inserted in the same mutation as the booking and
    its pending delivery, so uniqueness and atomicity come from the store lock.
    """
    existing = state["bookings"].get(reservation_id)
    if existing is not None:
        if existing["guest"] != guest:
            raise Conflict(
                f"reservationId {reservation_id!r} already exists with a different guest"
            )
        return existing, True

    code = generate_unique_code(state["codes"], rng=rng)
    booking = new_booking(reservation_id, guest, code, now)
    state["bookings"][reservation_id] = booking
    state["codes"][code] = reservation_id
    return booking, False


def acknowledge(
    state: dict,
    code: str,
    message_id: str,
    reservation_id: str,
    ack_id: str | None,
    now: datetime,
) -> dict:
    """Apply a guest ACK. Only a matching messageId can move a delivery to DELIVERED."""
    rid = state["codes"].get(code)
    if rid is None:
        raise NotFound("Confirmation code not found")
    booking = state["bookings"][rid]
    delivery = booking["delivery"]
    if reservation_id != rid or message_id != delivery["messageId"]:
        raise Conflict("ACK does not match this confirmation")
    if delivery["status"] == "DELIVERED":
        return {"alreadyDelivered": True}
    delivery["status"] = "DELIVERED"
    delivery["ackedAt"] = to_iso(now)
    delivery["ackId"] = ack_id
    delivery["leaseUntil"] = None
    delivery["leaseOwner"] = None
    delivery["lastError"] = None
    return {"alreadyDelivered": False}


def booking_summary(booking: dict) -> dict:
    """Compact operator summary of one booking (no lease/message internals)."""
    delivery = booking["delivery"]
    return {
        "reservationId": booking["reservationId"],
        "guest": booking["guest"],
        "confirmationCode": booking["confirmationCode"],
        "createdAt": booking["createdAt"],
        "deliveryStatus": delivery["status"],
        "attempts": delivery["attempts"],
        "lastError": delivery["lastError"],
    }


def booking_operator_view(booking: dict) -> dict:
    """Full operator view: booking fields plus a copy of the delivery record."""
    return {
        "reservationId": booking["reservationId"],
        "guest": booking["guest"],
        "confirmationCode": booking["confirmationCode"],
        "createdAt": booking["createdAt"],
        "delivery": copy.deepcopy(booking["delivery"]),
    }


def summarize(state: dict) -> dict:
    bookings = list(state["bookings"].values())
    pending = [b for b in bookings if b["delivery"]["status"] == "PENDING"]
    in_flight = [b for b in bookings if b["delivery"]["status"] == "IN_FLIGHT"]
    delivered = [b for b in bookings if b["delivery"]["status"] == "DELIVERED"]
    undelivered = pending + in_flight
    return {
        "bookings": len(bookings),
        "pending": len(pending),
        "inFlight": len(in_flight),
        "delivered": len(delivered),
        "oldestUndeliveredCreatedAt": min((b["createdAt"] for b in undelivered), default=None),
    }
