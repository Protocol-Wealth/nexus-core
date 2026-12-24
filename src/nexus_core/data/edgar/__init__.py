# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""SEC EDGAR Integration.

Wraps edgartools for filings; ``fundamentals`` reads SEC companyfacts over
plain HTTPS.

Third-party libraries:
    - edgartools (MIT) — https://github.com/dgunning/edgartools

The ``edgar`` extra also installs arelle-release, sec-parser and
sec-edgar-downloader; no module here imports them.

Install with: ``pip install pw-nexus-core[edgar]``
"""

from __future__ import annotations

try:
    from .edgartools_wrapper import (
        Filing,
        FilingItem,
        configure_identity,
        get_filings,
        get_latest_filing,
    )

    __all__ = [
        "Filing",
        "FilingItem",
        "configure_identity",
        "get_filings",
        "get_latest_filing",
    ]
except ImportError:  # pragma: no cover
    __all__ = []
