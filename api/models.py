"""Pydantic request/response models for the booking API.

Stored records are plain dicts (see api/service.py); these models only shape the
HTTP contract, so internal delivery fields never leak through GET /{code}.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _trim(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


class BookingRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"reservationId": "R123", "guest": "ana@example.com"}]},
    )

    reservationId: str = Field(
        min_length=1,
        max_length=100,
        description="Booking identifier from the caller (trimmed). Natural key and idempotency key.",
    )
    guest: str = Field(
        min_length=1,
        max_length=254,
        description="Guest contact/channel target (trimmed, opaque text). Returned by GET /{code}.",
    )

    @field_validator("reservationId", "guest", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return _trim(value)


class BookingAccepted(BaseModel):
    reservationId: str = Field(description="The booking's reservationId")
    status: str = Field(description='"pending_delivery" until the guest ACKs, then "delivered"')
    deliveryId: str = Field(description="Stable id of the delivery task (same on replay)")
    idempotentReplay: bool | None = Field(
        default=None, description="true when this response is a replay of an existing booking"
    )


class BookingDetails(BaseModel):
    reservationId: str = Field(description="The booking's reservationId")
    guest: str = Field(description="Contact/channel target supplied at creation")
    confirmationCode: str = Field(description="The 5-character code looked up")
    createdAt: str = Field(description="Creation time, ISO-8601 UTC")
    deliveryStatus: str = Field(description="PENDING, IN_FLIGHT or DELIVERED")


class AckRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "messageId": "2d1c6a3a-1d51-4c3e-9a44-3d9a0c9d77b2",
                    "reservationId": "R123",
                    "ackId": "guest-ack-0001",
                    "ackSecret": "3f9c0a5e7b1d4c28a6e0f2b8d4c79a1e5f3b0c6d8e2a4f7b9c1d3e5f7a9b0c2d",
                }
            ]
        }
    )

    messageId: str = Field(min_length=1, max_length=100, description="The delivery's stable messageId")
    reservationId: str = Field(min_length=1, max_length=100, description="Booking this confirmation belongs to")
    ackId: str | None = Field(default=None, max_length=200, description="Guest-side acknowledgement id (optional)")
    ackSecret: str | None = Field(
        default=None,
        max_length=200,
        description="Opaque secret delivered with the message; proves the guest received it. Required for deliveries created with a secret (all of them).",
    )

    @field_validator("messageId", "reservationId", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return _trim(value)


class AckResponse(BaseModel):
    confirmationCode: str = Field(description="The code this ACK applied to")
    deliveryStatus: str = Field(description='Always "DELIVERED" once an ACK was accepted')
    alreadyDelivered: bool = Field(description="true when the ACK was a duplicate no-op")


class BookingSummary(BaseModel):
    """Operator view of a booking: one row in GET /bookings."""

    reservationId: str
    guest: str
    confirmationCode: str
    createdAt: str
    deliveryStatus: str
    attempts: int
    lastError: str | None = None
    needsAttention: bool = Field(
        default=False,
        description="Undelivered and attempts reached ATTENTION_AFTER_ATTEMPTS (computed, not stored)",
    )


class BookingListResponse(BaseModel):
    count: int = Field(description="Bookings matching the filters (before limit/offset)")
    bookings: list[BookingSummary]


class AttemptLogEntry(BaseModel):
    """One send attempt and how it ended."""

    attempt: int = Field(description="Claim number this entry belongs to")
    outcome: str = Field(description="awaiting_ack or retry_scheduled")
    at: str = Field(description="When the outcome was recorded, ISO-8601 UTC")
    error: str | None = Field(default=None, description="Transport error for a failed attempt")


class DeliveryRecord(BaseModel):
    """Durable outbox state of one delivery (the fields the worker reads and writes).

    The delivery's ackSecret is intentionally not part of this view: it is the guest's secret.
    """

    deliveryId: str
    messageId: str
    status: str
    attempts: int
    nextAttemptAt: str
    leaseUntil: str | None = None
    leaseOwner: str | None = None
    ackedAt: str | None = None
    ackId: str | None = None
    lastError: str | None = None
    attemptLog: list[AttemptLogEntry] = Field(
        default_factory=list, description="Most recent send outcomes, oldest first (capped at ATTEMPT_LOG_LIMIT)"
    )


class RetryResponse(BaseModel):
    reservationId: str
    scheduled: bool = Field(description="true when a pending delivery was made due now")
    nextAttemptAt: str


class MetricsResponse(BaseModel):
    """Snapshot for the operator endpoint; counters are per process, the rest is derived from the store."""

    pending: int
    inFlight: int
    delivered: int
    needsAttention: int
    attempts: dict[str, int] = Field(description="Bookings by attempts made: 1, 2-5, 6-20, 21+")
    attemptLogEntries: int = Field(default=0, description="Total attempt-log entries currently retained across deliveries")
    timeToAckMs: dict[str, float | None] = Field(description="Nearest-rank percentiles of ackedAt - createdAt: p50, p95, p99")
    workerTicks: int = Field(description="Worker loop iterations since this process started")
    workerLastTickAt: str | None
    transportFailures: int = Field(description="Failed or timed-out sends since this process started")


class OperatorBookingDetail(BaseModel):
    """Operator view of one booking including its full delivery record."""

    reservationId: str
    guest: str
    confirmationCode: str
    createdAt: str
    delivery: DeliveryRecord


class HealthResponse(BaseModel):
    status: str
    bookings: int
    pending: int
    inFlight: int
    delivered: int
    needsAttention: int
    oldestPendingAgeMs: int | None
    workerRunning: bool
    workerHealthy: bool = Field(description="false when the worker loop has not ticked recently (or is disabled)")
    workerLastTickAt: str | None
    storeReadable: bool = Field(description="true when the store file was read for this request")
    storeWritable: bool = Field(description="true when the store directory accepts writes")
