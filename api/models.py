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
        json_schema_extra={"examples": [{"reservationId": "R123", "guest": "ana@example.com"}]}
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
        json_schema_extra={
            "examples": [
                {
                    "messageId": "2d1c6a3a-1d51-4c3e-9a44-3d9a0c9d77b2",
                    "reservationId": "R123",
                    "ackId": "guest-ack-0001",
                }
            ]
        }
    )

    messageId: str = Field(min_length=1, max_length=100)
    reservationId: str = Field(min_length=1, max_length=100)
    ackId: str | None = Field(default=None, max_length=200)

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


class BookingListResponse(BaseModel):
    count: int
    bookings: list[BookingSummary]


class DeliveryRecord(BaseModel):
    """Durable outbox state of one delivery (the fields the worker reads and writes)."""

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
    oldestPendingAgeMs: int | None
    workerRunning: bool
    workerLastTickAt: str | None
