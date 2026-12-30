"""Pydantic request/response models for the booking API.

Stored records are plain dicts (see api/service.py); these models only shape the
HTTP contract, so internal delivery fields never leak through GET /{code}.
"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


def _trim(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


class BookingRequest(BaseModel):
    reservationId: str = Field(min_length=1, max_length=100)
    guest: str = Field(min_length=1, max_length=254)

    @field_validator("reservationId", "guest", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return _trim(value)


class BookingAccepted(BaseModel):
    reservationId: str
    status: str  # "pending_delivery" | "delivered"
    deliveryId: str
    idempotentReplay: bool | None = None


class BookingDetails(BaseModel):
    reservationId: str
    guest: str
    confirmationCode: str
    createdAt: str
    deliveryStatus: str


class AckRequest(BaseModel):
    messageId: str = Field(min_length=1, max_length=100)
    reservationId: str = Field(min_length=1, max_length=100)
    ackId: str | None = Field(default=None, max_length=200)

    @field_validator("messageId", "reservationId", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return _trim(value)


class AckResponse(BaseModel):
    confirmationCode: str
    deliveryStatus: str
    alreadyDelivered: bool


class HealthResponse(BaseModel):
    status: str
    bookings: int
    pending: int
    inFlight: int
    delivered: int
    oldestPendingAgeMs: int | None
    workerRunning: bool
    workerLastTickAt: str | None
