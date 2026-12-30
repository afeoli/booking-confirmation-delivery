"""Request/response models for the guest simulator."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    """A confirmation delivery sent by the booking API worker."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "messageId": "2d1c6a3a-1d51-4c3e-9a44-3d9a0c9d77b2",
                    "deliveryId": "f0c2c5e1-8c8f-4c1e-9d0c-8a0f4f1d2c11",
                    "confirmationCode": "K7M2Q",
                    "reservationId": "R123",
                    "attempt": 1,
                }
            ]
        }
    )

    messageId: str = Field(min_length=1, max_length=100, description="Stable across retries; the dedupe key")
    deliveryId: str | None = Field(default=None, description="Delivery task id from the booking API")
    confirmationCode: str = Field(min_length=1, max_length=16, description="The 5-character code")
    reservationId: str = Field(min_length=1, max_length=100, description="Booking this confirmation belongs to")
    attempt: int = Field(default=0, description="Attempt number this copy belongs to (informational)")


class MessageReceipt(BaseModel):
    received: bool = Field(description="Always true on 200; the request was handled")
    duplicate: bool = Field(description="True when this messageId (or code) was already stored; nothing was appended")


class SimulateRequest(BaseModel):
    """Fault switches. Omitted fields are left unchanged."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"offline": False, "dropAck": True, "ackDelayMs": 0}]}
    )

    offline: bool | None = Field(default=None, description="Return 503 for every delivery and store nothing")
    dropAck: bool | None = Field(default=None, description="Store messages but never send the ACK")
    ackDelayMs: int | None = Field(
        default=None, ge=0, le=60_000, description="Delay before the ACK is sent (after the 200)"
    )


class SimulateState(BaseModel):
    offline: bool
    dropAck: bool
    ackDelayMs: int


class SimulateResponse(BaseModel):
    simulate: SimulateState


class InboxMessage(BaseModel):
    messageId: str
    deliveryId: str | None = None
    confirmationCode: str
    reservationId: str
    receivedAt: str
    duplicateDeliveries: int = Field(description="How many retries were acknowledged but not stored again")


class InboxResponse(BaseModel):
    count: int
    messages: list[InboxMessage]


class ResetResponse(BaseModel):
    reset: bool
    inboxCount: int
    simulate: SimulateState


class GuestHealthResponse(BaseModel):
    status: str
    service: str
    inboxCount: int
    simulate: SimulateState
    time: str
