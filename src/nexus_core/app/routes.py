# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Liveness and regime REST endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response

from .. import __version__
from ..data import db
from ..data.regime_history import read_regime_history
from ..disclaimers import with_disclaimer
from ..engine.regime import RegimeEngine

_REGIME_TTL = 900


def build_router(*, engine: RegimeEngine) -> APIRouter:
    """Build the liveness and regime router."""
    router = APIRouter()

    @router.get("/health", tags=["meta"], summary="Liveness probe")
    def health(response: Response) -> dict[str, Any]:
        """Return a static liveness payload."""
        response.headers["Cache-Control"] = "no-store"
        return {"status": "ok", "service": "nexus-core", "version": __version__}

    @router.get("/api/regime", tags=["regime"], summary="Current macro regime classification")
    def get_regime(response: Response) -> dict[str, Any]:
        """Classify the current macro regime.

        Returns the regime code, confidence score, per-signal breakdown, and a
        natural-language rationale. Signals are cached for 15 minutes.
        """
        response.headers["Cache-Control"] = f"public, max-age={_REGIME_TTL}"
        return with_disclaimer(engine.classify().to_dict())

    @router.get("/api/regime/signals", tags=["regime"], summary="Raw regime signal readings")
    def get_signals(response: Response) -> dict[str, Any]:
        """Return the raw signal readings feeding regime classification."""
        response.headers["Cache-Control"] = f"public, max-age={_REGIME_TTL}"
        return with_disclaimer(engine.fetch_signals().to_dict())

    @router.get(
        "/api/regime/history",
        tags=["regime"],
        summary="Persisted daily regime classifications",
    )
    async def get_regime_history(
        response: Response,
        days: Annotated[int, Query(ge=1, le=3650, description="Max stored days")] = 365,
    ) -> dict[str, Any]:
        """Stored daily regime calls, oldest first.

        The classification is otherwise computed and discarded, so this history
        is what makes the framework measurable at all: regime-conditional
        realized returns, transition hit-rate, and calibration of the agreement
        score are all derived from these rows. Written once a day by the
        ``nexus-core snapshot`` Cloud Run Job — there is no public write path.
        """
        if not db.is_configured():
            raise HTTPException(
                status_code=503, detail="History unavailable: DATABASE_URL not configured"
            )
        try:
            rows = await read_regime_history(limit=days)
        except db.DatabaseUnavailableError as exc:
            raise HTTPException(
                status_code=503, detail="History temporarily unavailable: database unreachable"
            ) from exc
        response.headers["Cache-Control"] = f"public, max-age={_REGIME_TTL}"
        return with_disclaimer({"days": len(rows), "history": rows})

    return router


__all__ = ["build_router"]
