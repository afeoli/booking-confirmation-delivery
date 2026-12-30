"""Structured logging setup shared by the API and guest processes."""
from __future__ import annotations

import logging
import time

_FORMAT = "ts=%(asctime)s level=%(levelname)s logger=%(name)s %(message)s"


def setup_logging(level: str = "INFO") -> None:
    logging.Formatter.converter = time.gmtime  # log timestamps in UTC, like stored data
    logging.basicConfig(level=level.upper(), format=_FORMAT, datefmt="%Y-%m-%dT%H:%M:%SZ")
    # httpx logs one INFO line per request; keep the log to our own structured events.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
