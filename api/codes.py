"""Confirmation code alphabet, generation and uniqueness checks.

The code is both a delivery secret and a public lookup key, so it comes from
the OS CSPRNG (secrets) and is checked against the persisted code index before
a booking is committed.
"""
from __future__ import annotations

import re
import secrets
import string
from typing import Callable, Collection

ALPHABET = string.ascii_uppercase + string.digits  # 36 symbols
CODE_LENGTH = 5
CODE_PATTERN = re.compile(r"^[A-Z0-9]{5}$")
CODE_SPACE = len(ALPHABET) ** CODE_LENGTH  # 60_466_176


class CodeAllocationError(RuntimeError):
    """Raised when no unique code could be found within the bounded retry budget."""


def generate_code(rng: Callable[[str], str] = secrets.choice, length: int = CODE_LENGTH) -> str:
    return "".join(rng(ALPHABET) for _ in range(length))


def is_valid_code(value: object) -> bool:
    return isinstance(value, str) and bool(CODE_PATTERN.match(value))


def generate_unique_code(
    existing: Collection[str],
    rng: Callable[[str], str] = secrets.choice,
    max_tries: int = 20,
) -> str:
    """Return a random code that is not in ``existing`` (a set, list or dict keys)."""
    for _ in range(max_tries):
        code = generate_code(rng)
        if code not in existing:
            return code
    raise CodeAllocationError(
        f"could not allocate a unique confirmation code after {max_tries} tries"
    )
