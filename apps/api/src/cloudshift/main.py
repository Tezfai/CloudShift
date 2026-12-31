"""HTTP entry point for the CloudShift API."""

from typing import Literal

import httpx2
from fastapi import FastAPI, HTTPException, Response, status
from pydantic import BaseModel

from cloudshift.config import Settings
from cloudshift.database import check_postgres
from cloudshift.inventory_store import inventory_router
from cloudshift.opencost import CostSnapshot, IncompleteAllocation, snapshot
from cloudshift.planning_api import planning_router
from cloudshift.services import QueryError


class Liveness(BaseModel):
    status: Literal["alive"] = "alive"


class Readiness(BaseModel):
    status: Literal["ready", "not_ready"]
    database: Literal["ok", "unconfigured", "unavailable"]


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings if settings is not None else Settings()
    app = FastAPI(title="CloudShift", description="AI FinOps Change Planner")
    app.include_router(inventory_router(config))
    app.include_router(planning_router(config))

    @app.get("/health/live", tags=["Health"])
    async def live() -> Liveness:
        """Check the API process independently of external dependencies."""
        return Liveness()

    @app.get(
        "/health/ready",
        tags=["Health"],
        responses={503: {"model": Readiness, "description": "PostgreSQL is not ready"}},
    )
    def ready(response: Response) -> Readiness:
        """Verify an authenticated query before accepting database-backed traffic."""
        response.headers["Cache-Control"] = "no-store"
        url = config.database_url
        if url is not None and check_postgres(url):
            return Readiness(status="ready", database="ok")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return Readiness(
            status="not_ready",
            database="unconfigured" if url is None else "unavailable",
        )

    @app.get(
        "/v1/costs/invoice",
        tags=["Cost"],
        responses={503: {"description": "Cost data unavailable or incomplete"}},
    )
    def invoice_cost(response: Response) -> CostSnapshot:
        """Reconcile the last two complete minutes of local CPU and RAM allocation in USD."""
        headers = {"Cache-Control": "no-store"}
        response.headers.update(headers)
        if config.opencost_url is None or config.prometheus_url is None:
            raise HTTPException(503, "Cost services are unconfigured", headers=headers)
        try:
            with (
                httpx2.Client(
                    base_url=str(config.opencost_url), timeout=10.0, trust_env=False
                ) as opencost,
                httpx2.Client(
                    base_url=str(config.prometheus_url), timeout=6.0, trust_env=False
                ) as prometheus,
            ):
                return snapshot(opencost, prometheus)
        except IncompleteAllocation as exc:
            raise HTTPException(503, exc.issue.value, headers=headers) from None
        except QueryError:
            raise HTTPException(503, "Cost services unavailable", headers=headers) from None

    return app
