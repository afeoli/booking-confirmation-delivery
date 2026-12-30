"""Request/response models for the guest simulator."""
from __future__ import annotations

from pydantic import BaseModel, Field


class Message(BaseModel):
    messageId: str = Field(min_length=1, max_length=100)
    deliveryId: str | None = None
    confirmationCode: str = Field(min_length=1, max_length=16)
    reservationId: str = Field(min_length=1, max_length=100)
    attempt: int = 0


class MessageReceipt(BaseModel):
    received: bool
    duplicate: bool


class SimulateRequest(BaseModel):
    offline: bool | None = None
    dropAck: bool | None = None
    ackDelayMs: int | None = Field(default=None, ge=0, le=60_000)
