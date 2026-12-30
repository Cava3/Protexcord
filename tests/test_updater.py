"""Tests unitaires pour updater.py."""

from __future__ import annotations

import pytest

from protexcord.updater import UpdateError, validate_commit_ref


def test_validate_commit_ref_accepts_short_and_full_hex() -> None:
    assert validate_commit_ref("9705A64") == "9705a64"
    assert validate_commit_ref("a1b2") == "a1b2"
    assert validate_commit_ref("a" * 40) == "a" * 40


@pytest.mark.parametrize("bad_ref", ["", "abc", "zzzz", "main; rm -rf /", "1234-foo"])
def test_validate_commit_ref_rejects_invalid(bad_ref: str) -> None:
    with pytest.raises(UpdateError):
        validate_commit_ref(bad_ref)
