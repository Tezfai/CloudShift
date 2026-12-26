"""HTTP entry point for the CloudShift API."""

from typing import Literal

from fastapi import FastAPI, Response, status
from pydantic import BaseModel

from cloudshift.config import Settings
from cloudshift.database import check_postgres


class Liveness(BaseModel):
    status: Literal["alive"] = "alive"


class Readiness(BaseModel):
    status: Literal["ready", "not_ready"]
    database: Literal["ok", "unconfigured", "unavailable"]


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings if settings is not None else Settings()
    app = FastAPI(title="CloudShift", description="AI FinOps Change Planner")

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

    return app
