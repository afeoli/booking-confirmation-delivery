"""Unit tests for code generation: shape, alphabet, entropy source, collisions."""
import inspect
import secrets

import pytest

from api.codes import (
    ALPHABET,
    CODE_LENGTH,
    CODE_SPACE,
    CodeAllocationError,
    generate_code,
    generate_unique_code,
    is_valid_code,
)


def seq_rng(codes):
    """An rng that replays whole codes character by character (5 rng calls per code)."""
    chars = iter("".join(codes))
    return lambda alphabet: next(chars)


def test_alphabet_is_36_unique_uppercase_alnum():
    assert ALPHABET == "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    assert len(ALPHABET) == 36
    assert len(set(ALPHABET)) == 36


def test_code_space_is_36_pow_5():
    assert len(ALPHABET) ** CODE_LENGTH == CODE_SPACE == 60_466_176


def test_generated_codes_have_shape_and_alphabet():
    for _ in range(500):
        code = generate_code()
        assert len(code) == 5
        assert all(char in ALPHABET for char in code)
        assert is_valid_code(code)


def test_default_rng_is_secrets_choice():
    assert inspect.signature(generate_code).parameters["rng"].default is secrets.choice


@pytest.mark.parametrize(
    "value,expected",
    [("K7M2Q", True), ("k7m2q", False), ("K7M2", False), ("K7M2Q1", False), ("", False), ("K7M2-", False), (None, False), (123, False)],
)
def test_is_valid_code(value, expected):
    assert is_valid_code(value) is expected


def test_collision_retries_until_unique():
    rng = seq_rng(["AAAAA", "AAAAA", "BBBBB"])
    assert generate_unique_code({"AAAAA": "R1"}, rng=rng) == "BBBBB"


def test_exhaustion_raises():
    rng = seq_rng(["AAAAA"] * 3)
    with pytest.raises(CodeAllocationError):
        generate_unique_code({"AAAAA": "R1"}, rng=rng, max_tries=3)
