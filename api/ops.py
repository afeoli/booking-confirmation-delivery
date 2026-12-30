"""Operator access: one optional shared key for the operator endpoints.

Set OPS_API_KEY to require the ``x-ops-key`` header on GET /bookings,
GET /bookings/{reservationId}, POST /bookings/{reservationId}/retry and
GET /metrics. Leave it unset and those routes stay open (local demo mode).
"""
from __future__ import annotations

import hmac

from fastapi import HTTPException, Request

OPS_KEY_HEADER = "x-ops-key"


def require_ops_key(request: Request) -> None:
    """Raise 401 unless the request carries the configured key; no-op when unset."""
    expected = request.app.state.config.ops_key
    if not expected:
        return
    provided = request.headers.get(OPS_KEY_HEADER, "")
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Missing or invalid operator key")
