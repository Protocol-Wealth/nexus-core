# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for pure-Python accessible SVG chart renderers."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from nexus_core.engine.planning.charts import (
    render_alm_shock_svg,
    render_irmaa_ladder_svg,
    render_ss_claiming_svg,
)
from nexus_core.engine.planning.social_security import social_security_claiming


def test_ss_claiming_svg_is_valid_accessible_xml() -> None:
    res = social_security_claiming(pia_monthly=2500.0, fra_age=67)
    svg = render_ss_claiming_svg(res, title='SS <Benefit> & "Curve"')
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    assert root.attrib["role"] == "img"
    assert "<script" not in svg.lower()
    assert "67*" in svg
    assert "&lt;Benefit&gt;" in svg


def test_alm_shock_svg_renders_surplus_and_deficit() -> None:
    svg = render_alm_shock_svg(
        {
            "scenarios": [
                {"label": "baseline", "monthlySurplusOrDeficit": "3000.00", "runwayMonths": None},
                {
                    "label": "full_loss",
                    "monthlySurplusOrDeficit": "-4500.00",
                    "runwayMonths": "6.7",
                },
            ]
        }
    )
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    assert "6.7 mo" in svg
    assert "-$4,500" in svg


def test_irmaa_ladder_svg_marks_cliff_and_escapes() -> None:
    svg = render_irmaa_ladder_svg(
        magi_before=195000.0,
        magi_after=225000.0,
        next_floor=218000.0,
        buffer=2000.0,
        title="IRMAA <Test>",
    )
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    assert "Cliff $218,000" in svg
    assert "&lt;Test&gt;" in svg
    after = root.find('{*}rect[@opacity="0.88"]')
    assert after is not None
    assert after.attrib["fill"] == "#d55e00"


def test_chart_renderers_reject_empty_or_negative_inputs() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        render_ss_claiming_svg({"byClaimAge": []})
    with pytest.raises(ValueError, match="non-empty"):
        render_alm_shock_svg({"scenarios": []})
    with pytest.raises(ValueError, match="non-negative"):
        render_irmaa_ladder_svg(magi_before=-1.0, magi_after=100.0, next_floor=200.0)
