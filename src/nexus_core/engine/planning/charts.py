# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Pure-Python accessible SVG chart renderers for planning outputs.

Zero third-party dependencies, zero JavaScript, CSP-safe (no inline event
handlers or external resources), escaped text via :func:`html.escape`, and
Okabe-Ito colorblind-safe palette. All charts are deterministic strings ready
for embedding in server-rendered reports or static exports.

Educational illustration only — not investment, tax, or legal advice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
from html import escape
from math import isfinite
from typing import Any

_BG = "#ffffff"
_INK = "#111827"
_MUTED = "#4b5563"
_GRID = "#e5e7eb"
_BLUE = "#0072b2"  # Okabe-Ito blue
_ORANGE = "#e69f00"  # Okabe-Ito orange
_VERMILION = "#d55e00"  # Okabe-Ito vermilion
_GREEN = "#009e73"  # Okabe-Ito bluish green
_FONT = "system-ui, -apple-system, Segoe UI, sans-serif"


def _fmt_money(amount: float) -> str:
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.0f}"


def render_ss_claiming_svg(
    result: Mapping[str, Any],
    *,
    width: int = 640,
    height: int = 280,
    title: str = "Annual Social Security Benefit by Claim Age",
) -> str:
    """Render an accessible bar chart from ``social_security_claiming()`` output."""
    rows: Sequence[Mapping[str, Any]] = result.get("byClaimAge", ())
    if not rows:
        raise ValueError("result['byClaimAge'] must be non-empty")

    fra = result.get("fraAge", 67)
    if not all(isfinite(float(v)) for v in (width, height, fra)):
        raise ValueError("Dimensions and full retirement age must be finite")
    fra_age = int(fra)
    benefits = [float(r["annualBenefit"]) for r in rows]
    if any(not isfinite(v) or v < 0 for v in benefits):
        raise ValueError("Annual benefits must be finite and non-negative")
    if any(not isfinite(float(r["claimAge"])) for r in rows):
        raise ValueError("Claim ages must be finite")
    max_val = max(benefits) or 1.0
    desc = f"Full retirement age is {fra_age}. " + " ".join(
        f"At age {int(row['claimAge'])}, the annual benefit is {_fmt_money(benefits[i])}."
        for i, row in enumerate(rows)
    )
    pad_l, pad_r, pad_t, pad_b = 64, 24, 42, 42
    plot_w = max(1, width - pad_l - pad_r)
    plot_h = max(1, height - pad_t - pad_b)
    step = plot_w / len(rows)
    bar_w = max(8.0, step * 0.68)

    desc_id = "desc-" + sha256(desc.encode()).hexdigest()[:16]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(title)}" '
        f'aria-describedby="{desc_id}">',
        f"<title>{escape(title)}</title>",
        f'<desc id="{desc_id}">{escape(desc)}</desc>',
        f'<rect width="{width}" height="{height}" fill="{_BG}"/>',
        f'<text x="{pad_l}" y="24" font-family="{_FONT}" font-size="14" '
        f'font-weight="600" fill="{_INK}">{escape(title)}</text>',
    ]

    for tick in range(5):
        frac = tick / 4.0
        y = pad_t + plot_h * (1.0 - frac)
        val = max_val * frac
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            f'stroke="{_GRID}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" '
            f'font-family="{_FONT}" font-size="10" fill="{_MUTED}">{escape(_fmt_money(val))}</text>'
        )

    for idx, row in enumerate(rows):
        age = int(row["claimAge"])
        val = benefits[idx]
        bh = (val / max_val) * plot_h
        x = pad_l + idx * step + (step - bar_w) / 2.0
        y = pad_t + plot_h - bh
        color = _GREEN if age == fra_age else (_ORANGE if age > fra_age else _BLUE)
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
            f'rx="3" fill="{color}"><title>Age {age}: {escape(_fmt_money(val))}/yr</title></rect>'
        )
        label = f"{age}*" if age == fra_age else str(age)
        parts.append(
            f'<text x="{x + bar_w / 2.0:.1f}" y="{pad_t + plot_h + 16}" text-anchor="middle" '
            f'font-family="{_FONT}" font-size="11" fill="{_INK}">{escape(label)}</text>'
        )

    parts.append(
        f'<text x="{pad_l}" y="{height - 8}" font-family="{_FONT}" font-size="10" '
        f'fill="{_MUTED}">*Full Retirement Age ({fra_age}). Educational illustration only.</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


def render_alm_shock_svg(
    shock_result: Mapping[str, Any],
    *,
    width: int = 640,
    height: int = 230,
    title: str = "Household Monthly Surplus or Deficit Under Income Shock",
) -> str:
    """Render a diverging horizontal bar chart from ``income_shock()`` output."""
    scenarios: Sequence[Mapping[str, Any]] = shock_result.get("scenarios", ())
    if not scenarios:
        raise ValueError("shock_result['scenarios'] must be non-empty")

    values = [float(s["monthlySurplusOrDeficit"]) for s in scenarios]
    if not all(isfinite(v) for v in (width, height, *values)):
        raise ValueError("Dimensions and monthly amounts must be finite")
    bound = max([*(abs(v) for v in values), 1.0])
    pad_l, pad_r, pad_t, pad_b = 140, 88, 44, 30
    plot_w = max(1, width - pad_l - pad_r)
    plot_h = max(1, height - pad_t - pad_b)
    zero_x = pad_l + plot_w / 2.0
    row_h = plot_h / len(scenarios)
    bar_h = min(28.0, row_h * 0.56)

    descriptions = []
    bars = []
    for idx, scenario in enumerate(scenarios):
        label = str(scenario.get("label", f"scenario_{idx}")).replace("_", " ").title()
        val = values[idx]
        runway = scenario.get("runwayMonths")
        if runway is not None and not isfinite(float(runway)):
            raise ValueError("Runway months must be finite")
        outcome = "surplus" if val >= 0 else "deficit"
        duration = f" with {runway} months of runway" if runway is not None else ""
        descriptions.append(f"{label}: monthly {outcome} of {_fmt_money(abs(val))}{duration}.")
        bw = (abs(val) / bound) * (plot_w / 2.0)
        x = zero_x if val >= 0 else zero_x - bw
        cy = pad_t + idx * row_h + row_h / 2.0
        y = cy - bar_h / 2.0
        color = _GREEN if val >= 0 else _VERMILION
        suffix = f" ({runway} mo)" if runway is not None else ""
        bars.append(
            f'<text x="{pad_l - 10}" y="{cy + 4:.1f}" text-anchor="end" '
            f'font-family="{_FONT}" font-size="11" fill="{_INK}">{escape(label)}</text>'
        )
        bars.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(2.0, bw):.1f}" height="{bar_h:.1f}" '
            f'rx="3" fill="{color}"><title>{escape(label)}: {escape(_fmt_money(val))}{escape(suffix)}</title></rect>'
        )
        tx = x + bw + 6 if val >= 0 else x - 6
        anchor = "start" if val >= 0 else "end"
        bars.append(
            f'<text x="{tx:.1f}" y="{cy + 4:.1f}" text-anchor="{anchor}" '
            f'font-family="{_FONT}" font-size="10" fill="{_INK}">'
            f"{escape(_fmt_money(val) + suffix)}</text>"
        )

    desc = " ".join(descriptions)
    desc_id = "desc-" + sha256(desc.encode()).hexdigest()[:16]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(title)}" '
        f'aria-describedby="{desc_id}">',
        f"<title>{escape(title)}</title>",
        f'<desc id="{desc_id}">{escape(desc)}</desc>',
        f'<rect width="{width}" height="{height}" fill="{_BG}"/>',
        f'<text x="20" y="24" font-family="{_FONT}" font-size="14" '
        f'font-weight="600" fill="{_INK}">{escape(title)}</text>',
        f'<line x1="{zero_x:.1f}" y1="{pad_t}" x2="{zero_x:.1f}" y2="{pad_t + plot_h}" '
        f'stroke="{_MUTED}" stroke-width="1.5"/>',
        *bars,
    ]

    parts.append(
        f'<text x="20" y="{height - 8}" font-family="{_FONT}" font-size="10" '
        f'fill="{_MUTED}">Green = surplus, vermilion = deficit (runway shown in months). Educational illustration only.</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


def render_irmaa_ladder_svg(
    *,
    magi_before: float,
    magi_after: float,
    next_floor: float | None,
    next_is_top_tier: bool = False,
    buffer: float = 0.0,
    width: int = 640,
    height: int = 160,
    title: str = "MAGI vs Next Projected IRMAA Cliff",
) -> str:
    """Render a compact horizontal gauge comparing MAGI before/after against the next cliff.

    Set ``next_is_top_tier`` for an inclusive top-tier floor. Middle floors
    are crossed only above the floor. With ``next_floor=None``, MAGI is
    already in the top IRMAA tier and the after bar is neutral.
    """
    if not all(isfinite(v) for v in (width, height, magi_before, magi_after, buffer)) or (
        next_floor is not None and not isfinite(next_floor)
    ):
        raise ValueError("Dimensions, MAGI, buffer and floor must be finite")
    if magi_before < 0 or magi_after < 0 or buffer < 0:
        raise ValueError("MAGI and buffer values must be non-negative")
    safe_line = (next_floor - buffer) if next_floor is not None else None
    candidates = [magi_before, magi_after, next_floor or 0.0, 1.0]
    scale_max = max(candidates) * 1.12
    pad_l, pad_r = 24, 24
    track_w = max(1, width - pad_l - pad_r)
    track_y = 74
    track_h = 24

    def _x(val: float) -> float:
        return pad_l + (max(0.0, min(val, scale_max)) / scale_max) * track_w

    crossed = next_floor is not None and (
        magi_after >= next_floor if next_is_top_tier else magi_after > next_floor
    )
    after_color = _VERMILION if crossed else _GREEN
    legend = "green/vermilion"
    desc = f"MAGI before {_fmt_money(magi_before)}, after {_fmt_money(magi_after)}. "
    if next_floor is None:
        after_color = _MUTED
        legend = "gray"
        status = "Already in the top IRMAA tier"
        desc += status + "."
    else:
        status = "crossed" if crossed else "not crossed"
        desc += f"Projected cliff {_fmt_money(next_floor)} {status}. Buffer {_fmt_money(buffer)}."

    desc_id = "desc-" + sha256(desc.encode()).hexdigest()[:16]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(title)}" '
        f'aria-describedby="{desc_id}">',
        f"<title>{escape(title)}</title>",
        f'<desc id="{desc_id}">{escape(desc)}</desc>',
        f'<rect width="{width}" height="{height}" fill="{_BG}"/>',
        f'<text x="{pad_l}" y="26" font-family="{_FONT}" font-size="14" '
        f'font-weight="600" fill="{_INK}">{escape(title)}</text>',
        f'<rect x="{pad_l}" y="{track_y}" width="{track_w}" height="{track_h}" rx="4" fill="{_GRID}"/>',
    ]

    before_width = f"{_x(magi_before) - pad_l:.1f}"
    after_width = f"{_x(magi_after) - pad_l:.1f}"
    # Leave a strip of blue visible when both widths round to the same pixel.
    inset = 4 if before_width == after_width else 0
    before_bar = (
        f'<rect x="{pad_l}" y="{track_y}" width="{before_width}" '
        f'height="{track_h}" rx="4" fill="{_BLUE}"/>'
    )
    after_bar = (
        f'<rect x="{pad_l}" y="{track_y + inset}" width="{after_width}" '
        f'height="{track_h - 2 * inset}" rx="4" fill="{after_color}" opacity="0.88"/>'
    )
    if magi_after > magi_before and not inset:
        parts.extend((after_bar, before_bar))
    else:
        parts.extend((before_bar, after_bar))

    if safe_line is not None and safe_line > 0:
        sx = _x(safe_line)
        parts.append(
            f'<line x1="{sx:.1f}" y1="{track_y - 10}" x2="{sx:.1f}" y2="{track_y + track_h + 10}" '
            f'stroke="{_ORANGE}" stroke-width="2" stroke-dasharray="4 3"/>'
        )
    if next_floor is not None:
        fx = _x(next_floor)
        parts.append(
            f'<line x1="{fx:.1f}" y1="{track_y - 14}" x2="{fx:.1f}" y2="{track_y + track_h + 14}" '
            f'stroke="{_VERMILION}" stroke-width="2.5"/>'
        )
        parts.append(
            f'<text x="{fx:.1f}" y="{track_y - 18}" text-anchor="middle" '
            f'font-family="{_FONT}" font-size="10" fill="{_VERMILION}">'
            f"Cliff {escape(_fmt_money(next_floor))}</text>"
        )
    else:
        parts.append(
            f'<text x="{pad_l}" y="{track_y - 18}" font-family="{_FONT}" font-size="11" '
            f'fill="{_MUTED}">{status}</text>'
        )

    parts.append(
        f'<text x="{pad_l}" y="{track_y + track_h + 28}" font-family="{_FONT}" font-size="11" '
        f'fill="{_INK}">Before: {escape(_fmt_money(magi_before))} · After: {escape(_fmt_money(magi_after))}</text>'
    )
    parts.append(
        f'<text x="{pad_l}" y="{height - 10}" font-family="{_FONT}" font-size="10" '
        f'fill="{_MUTED}">Blue = MAGI before, {legend} = after. Educational illustration only.</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


__all__ = [
    "render_alm_shock_svg",
    "render_irmaa_ladder_svg",
    "render_ss_claiming_svg",
]
