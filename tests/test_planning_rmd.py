# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Tests for the RMD calculator."""

from __future__ import annotations

from decimal import Decimal

import pytest

from nexus_core.engine.planning import rmd, rmd_start_age
from nexus_core.engine.planning.tax import RMD_START_AGE_POLICY_VERSION, rmd_factor


def test_no_rmd_before_start_age() -> None:
    out = rmd(age=70, balance=500_000.0)
    assert out["applies"] is False
    assert out["rmdAmount"] == 0.0
    assert out["rmdStartAge"] == 73


def test_rmd_at_start_age() -> None:
    out = rmd(age=73, balance=500_000.0)
    assert out["applies"] is True
    assert out["distributionPeriod"] == 26.5
    assert out["rmdAmount"] == round(500_000.0 / 26.5, 2)  # 18867.92
    assert out["effectiveRate"] == round((500_000.0 / 26.5) / 500_000.0, 4)
    assert out["rmdStartAgePolicyVersion"] == RMD_START_AGE_POLICY_VERSION


def test_rmd_start_age_policy_table() -> None:
    assert rmd_start_age(None) == 73
    assert rmd_start_age(1948) == 70.5
    assert rmd_start_age(1949) == 72
    assert rmd_start_age(1950) == 72
    assert rmd_start_age(1951) == 73
    assert rmd_start_age(1959) == 73
    assert rmd_start_age(1960) == 75


def test_rmd_uses_birth_year_policy_for_1960_plus_cohort() -> None:
    age_73 = rmd(age=73, balance=500_000.0, birth_year=1960)
    assert age_73["rmdStartAge"] == 75
    assert age_73["applies"] is False
    assert age_73["rmdAmount"] == 0.0

    age_75 = rmd(age=75, balance=500_000.0, birth_year=1960)
    assert age_75["applies"] is True
    assert age_75["distributionPeriod"] == 24.6
    assert age_75["rmdAmount"] == round(500_000.0 / 24.6, 2)


def test_rmd_uses_good_faith_1959_age_73_policy() -> None:
    out = rmd(age=73, balance=500_000.0, birth_year=1959)
    assert out["rmdStartAge"] == 73
    assert out["rmdStartAgePolicyVersion"] == "secure2.0-goodfaith-73-per-89FR58644"
    assert out["applies"] is True


@pytest.mark.parametrize("birth_year", [True, 1899, 2201])
def test_rmd_start_age_rejects_bad_birth_year(birth_year: object) -> None:
    with pytest.raises(ValueError, match="birthYear"):
        rmd_start_age(birth_year)  # type: ignore[arg-type]


# Treas. Reg. §1.401(a)(9)-9(c) Uniform Lifetime Table (2022+).
@pytest.mark.parametrize(
    ("age", "factor"),
    [
        (70, 27.4),
        (72, 27.4),
        (73, 26.5),
        (100, 6.4),
        (101, 6.0),
        (105, 4.6),
        (110, 3.5),
        (115, 2.9),
        (120, 2.0),
        (125, 2.0),
    ],
)
def test_rmd_factor_follows_the_uniform_lifetime_table(age: int, factor: float) -> None:
    assert rmd_factor(age) == factor


def test_rmd_above_100_uses_its_own_row() -> None:
    out = rmd(age=105, balance=100_000.0)
    assert out["distributionPeriod"] == 4.6
    assert out["rmdAmount"] == round(100_000.0 / 4.6, 2)


def test_rmd_age_76_born_1950() -> None:
    out = rmd(age=76, balance=3_000_000.0, birth_year=1950)
    assert out["distributionPeriod"] == 23.7
    assert out["rmdAmount"] == 126_582.28


def test_rmd_age_120_uses_the_last_row() -> None:
    out = rmd(age=120, balance=3_000_000.0)
    assert out["distributionPeriod"] == 2.0
    assert out["rmdAmount"] == 1_500_000.0


def test_zero_balance() -> None:
    out = rmd(age=75, balance=0.0)
    assert out["rmdAmount"] == 0.0
    assert out["effectiveRate"] == 0.0


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"age": -1, "balance": 100.0}, "age must be non-negative"),
        # A birth year typed as an age once returned the 120 row (50%).
        ({"age": 1950, "balance": 3_000_000.0, "birth_year": 1950}, "age must be at most 120"),
        ({"age": 121, "balance": 3_000_000.0}, "age must be at most 120"),
        ({"age": 75, "balance": -1.0}, "balance must be non-negative"),
    ],
)
def test_validation(kwargs: dict[str, object], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        rmd(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("age", [73.0, 70.0, 125.0])
def test_rmd_factor_accepts_whole_number_floats(age: float) -> None:
    assert rmd_factor(age) == rmd_factor(int(age))


def test_rmd_accepts_whole_number_float_age() -> None:
    assert rmd(age=73.0, balance=500_000.0) == rmd(age=73, balance=500_000.0)  # type: ignore[arg-type]


@pytest.mark.parametrize("age", [73.5, "73", True, False, 1.0 + 1e-12])
def test_rmd_factor_rejects_non_integer_age(age: object) -> None:
    with pytest.raises(ValueError, match="age must be a whole number"):
        rmd_factor(age)  # type: ignore[arg-type]


def test_rmd_rejects_non_integer_age() -> None:
    with pytest.raises(ValueError, match="age must be a whole number"):
        rmd(age=73.5, balance=500_000.0)  # type: ignore[arg-type]


@pytest.mark.parametrize("age", [float("nan"), float("inf"), float("-inf")])
def test_rmd_factor_rejects_non_finite_age(age: float) -> None:
    with pytest.raises(ValueError, match="age must be a whole number"):
        rmd_factor(age)


def test_rmd_uses_decimal_half_even_for_halfway_cents() -> None:
    """9999999.99 / 6.0 is an exact half-cent; Decimal ROUND_HALF_EVEN wins.

    Binary float division rounded with the builtin ``round(..., 2)`` produced
    1666666.67 for this input. The money path now divides in Decimal and
    quantizes with ROUND_HALF_EVEN, which is 1666666.66.
    """
    out = rmd(age=101, balance=9_999_999.99)
    assert out["distributionPeriod"] == 6.0
    assert out["rmdAmount"] == 1_666_666.66


def test_rmd_accepts_decimal_balance() -> None:
    out = rmd(age=73, balance=Decimal("500000"))
    assert out["applies"] is True
    assert out["rmdAmount"] == 18_867.92
    assert out["effectiveRate"] == 0.0377


@pytest.mark.parametrize("balance", [True, float("nan"), float("inf"), float("-inf")])
def test_rmd_rejects_non_money_balance(balance: object) -> None:
    with pytest.raises(ValueError, match="balance must be non-negative"):
        rmd(age=75, balance=balance)  # type: ignore[arg-type]
