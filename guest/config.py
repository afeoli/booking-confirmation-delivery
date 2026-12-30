"""Environment-driven configuration for the guest simulator process."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GuestConfig:
    port: int = 3001
    data_file: Path = Path("data/guest_store.json")
    api_url: str = "http://127.0.0.1:3000"
    ack_timeout_s: float = 2.0
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "GuestConfig":
        return cls(
            port=int(os.environ.get("PORT") or cls.port),
            data_file=Path(os.environ.get("DATA_FILE", str(cls.data_file))),
            api_url=os.environ.get("API_URL", cls.api_url),
            ack_timeout_s=float(os.environ.get("ACK_REQUEST_TIMEOUT_S") or cls.ack_timeout_s),
            log_level=os.environ.get("LOG_LEVEL", cls.log_level),
        )


def load_guest_config() -> GuestConfig:
    return GuestConfig.from_env()
