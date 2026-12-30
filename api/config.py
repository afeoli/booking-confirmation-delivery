"""Environment-driven configuration for the booking API process."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    port: int = 3000
    data_file: Path = Path("data/api_store.json")
    guest_url: str = "http://127.0.0.1:3001"
    poll_ms: int = 250
    base_backoff_ms: int = 500
    max_backoff_ms: int = 30000
    jitter_ms: int = 250
    ack_timeout_ms: int = 1000
    lease_ms: int = 5000
    max_concurrent_sends: int = 8
    send_timeout_s: float = 2.0
    attention_after_attempts: int = 8
    attempt_log_limit: int = 25
    shutdown_drain_s: float = 8.0
    rate_limit_per_minute: int = 120
    ops_key: str | None = None
    require_ops_key: bool = False
    worker_enabled: bool = True
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            port=_env_int("PORT", cls.port),
            data_file=Path(os.environ.get("DATA_FILE", str(cls.data_file))),
            guest_url=os.environ.get("GUEST_URL", cls.guest_url),
            poll_ms=_env_int("POLL_MS", cls.poll_ms),
            base_backoff_ms=_env_int("BASE_BACKOFF_MS", cls.base_backoff_ms),
            max_backoff_ms=_env_int("MAX_BACKOFF_MS", cls.max_backoff_ms),
            jitter_ms=_env_int("JITTER_MS", cls.jitter_ms),
            ack_timeout_ms=_env_int("ACK_TIMEOUT_MS", cls.ack_timeout_ms),
            lease_ms=_env_int("LEASE_MS", cls.lease_ms),
            max_concurrent_sends=_env_int("MAX_CONCURRENT_SENDS", cls.max_concurrent_sends),
            send_timeout_s=_env_float("SEND_TIMEOUT_S", cls.send_timeout_s),
            attention_after_attempts=_env_int("ATTENTION_AFTER_ATTEMPTS", cls.attention_after_attempts),
            attempt_log_limit=_env_int("ATTEMPT_LOG_LIMIT", cls.attempt_log_limit),
            shutdown_drain_s=_env_float("SHUTDOWN_DRAIN_S", cls.shutdown_drain_s),
            rate_limit_per_minute=_env_int("RATE_LIMIT_PER_MINUTE", cls.rate_limit_per_minute),
            ops_key=(os.environ.get("OPS_API_KEY") or None),
            require_ops_key=_env_bool("REQUIRE_OPS_KEY", cls.require_ops_key),
            worker_enabled=_env_bool("WORKER_ENABLED", cls.worker_enabled),
            log_level=os.environ.get("LOG_LEVEL", cls.log_level),
        )


def load_config() -> Config:
    return Config.from_env()
