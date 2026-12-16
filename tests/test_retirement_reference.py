# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Pin the money boundary between an inherited tax trace and actual draws."""

import sys
from decimal import Decimal

import pytest

from tests.retirement_reference import case, export


def test_capped_draw_uses_recomputed_tax_and_keeps_the_unrounded_solver_draw() -> None:
    before = sys.getprofile()
    data = export()
    assert sys.getprofile() is before
    capped = next(c for c in data["cases"] if c["name"] == "capped_tax")
    first = capped["input"]["trace"][0]
    year = capped["expected"]["years"][0]
    assert Decimal(first["required_draw"]) > Decimal("98000")
    assert Decimal(first["required_draw"]) != round(Decimal(first["required_draw"]), 2)
    assert year["withdrawal"] == "37000.35"
    assert year["portfolioBalance"] == "0.00"
    assert year["taxes"] == "2260.04"
    assert Decimal(first["tax"]) != Decimal(year["taxes"])
    assert capped["expected"]["aggregate"]["depletionAge"] == 64


def test_trace_hook_restored_after_invalid_projection() -> None:
    before = sys.getprofile()
    with pytest.raises(ValueError, match="expected_return"):
        case("invalid", expected_return="-1")
    assert sys.getprofile() is before
