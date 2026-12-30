"""Guest inbox store: dedupe state and fault switches in one JSON file.

The guest reuses the generic atomic JSON file store from api/store.py (same
copy-on-write + temp/fsync/replace guarantees) but owns a separate file and
process. State shape:
    {"version": 1,
     "inbox": [ {messageId, deliveryId, confirmationCode, reservationId,
                 receivedAt, duplicateDeliveries} ],
     "byMessageId": {"<messageId>": "<confirmationCode>"},
     "simulate": {"offline": bool, "dropAck": bool, "dropMessage": bool, "ackDelayMs": int}}
"""
from __future__ import annotations

from pathlib import Path

from api.service import to_iso, utcnow
from api.store import JsonFileStore, StoreCorruptError

DEFAULT_SIMULATE = {"offline": False, "dropAck": False, "dropMessage": False, "ackDelayMs": 0}


def initial_state() -> dict:
    return {"version": 1, "inbox": [], "byMessageId": {}, "simulate": dict(DEFAULT_SIMULATE)}


def ensure_guest_shape(state: dict) -> None:
    if not isinstance(state.get("inbox"), list) or not isinstance(state.get("byMessageId"), dict):
        raise StoreCorruptError("guest store must have an 'inbox' list and a 'byMessageId' object")
    simulate = state.get("simulate")
    if not isinstance(simulate, dict):
        raise StoreCorruptError("guest store must have a 'simulate' object")
    for key, default in DEFAULT_SIMULATE.items():
        simulate.setdefault(key, default)


async def load_guest_store(path: str | Path) -> JsonFileStore:
    return await JsonFileStore.load(path, initial_state(), 1, ensure_guest_shape)


def receive_message(state: dict, message: dict) -> dict:
    """Store the confirmation once. Returns {"duplicate": bool, "inboxCount": int}.

    Primary dedupe key: messageId. Secondary guard: confirmationCode, so even a
    bug that changed the messageId cannot make the guest show one confirmation twice.
    """
    inbox = state["inbox"]
    by_message_id = state["byMessageId"]
    message_id = message["messageId"]
    code = message["confirmationCode"]

    if message_id in by_message_id:
        _note_duplicate(inbox, message_id)
        return {"duplicate": True, "inboxCount": len(inbox)}

    existing_by_code = next((entry for entry in inbox if entry["confirmationCode"] == code), None)
    by_message_id[message_id] = code
    if existing_by_code is not None:
        existing_by_code["duplicateDeliveries"] += 1
        return {"duplicate": True, "inboxCount": len(inbox)}

    inbox.append(
        {
            "messageId": message_id,
            "deliveryId": message.get("deliveryId"),
            "confirmationCode": code,
            "reservationId": message["reservationId"],
            "receivedAt": to_iso(utcnow()),
            "duplicateDeliveries": 0,
        }
    )
    return {"duplicate": False, "inboxCount": len(inbox)}


def _note_duplicate(inbox: list, message_id: str) -> None:
    for entry in inbox:
        if entry["messageId"] == message_id:
            entry["duplicateDeliveries"] += 1
            return
    # The messageId was seen but its inbox entry is gone (e.g. hand-edited file).


def apply_simulate(state: dict, patch: dict) -> dict:
    simulate = state["simulate"]
    for key in ("offline", "dropAck", "dropMessage", "ackDelayMs"):
        if patch.get(key) is not None:
            simulate[key] = patch[key]
    return dict(simulate)


def reset_state(state: dict) -> dict:
    state["inbox"] = []
    state["byMessageId"] = {}
    state["simulate"] = dict(DEFAULT_SIMULATE)
    return {"inboxCount": 0, "simulate": dict(DEFAULT_SIMULATE)}
