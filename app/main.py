from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends
from fastapi import FastAPI
from fastapi import Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from app.analysis.router import router as analysis_router
from app.config import Settings, load_settings
from app.db import (
    create_decision_connection_pool,
    create_generation_coordinator_connection,
    create_postgres_connection,
)
from app.decision.router import (
    ad_experiment_router,
    promotion_run_router,
    router as decision_router,
)
from app.dependencies import require_internal_key
from app.generation.router import router as generation_router
from app.generation.coordinator import GenerationCoordinator
from app.generation.worker import GenerationJobProcessor
from app.internal.router import router as internal_batch_router
from app.logging import configure_logging, request_logging_middleware
from app.promotion_offers.router import router as promotion_offer_router
from app.uplift.router import router as uplift_router


MANUAL_NEXT_LOOP_ENABLED_ENVS = frozenset({"dev", "local"})


def create_app(*, settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        resolved_settings = _get_or_load_settings(app)
        configure_logging(resolved_settings)
        coordinator: GenerationCoordinator | None = None
        if resolved_settings.env != "test":
            coordinator = GenerationCoordinator(
                settings=resolved_settings,
                connection_factory=create_generation_coordinator_connection,
                processor_factory=lambda: GenerationJobProcessor(
                    settings=resolved_settings,
                    connection_factory=create_postgres_connection,
                ),
            )
            app.state.generation_coordinator = coordinator
            coordinator.start()
        # Tests replace the per-request connection factory, which a pool would bypass.
        decision_pool = None
        if (
            resolved_settings.env != "test"
            and resolved_settings.decision_postgres_pool_size > 0
        ):
            decision_pool = create_decision_connection_pool(resolved_settings)
            # Does not wait for PostgreSQL: the service still starts when the
            # database is briefly unreachable, and the pool retries in the
            # background.
            decision_pool.open()
            app.state.decision_postgres_pool = decision_pool
        try:
            yield
        finally:
            if coordinator is not None:
                coordinator.shutdown()
            app.state.generation_coordinator = None
            if decision_pool is not None:
                app.state.decision_postgres_pool = None
                decision_pool.close()

    app = FastAPI(
        title="Loop-Ad Decision API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.manual_next_loop_enabled = _manual_next_loop_enabled(settings)
    app.state.generation_coordinator = None
    app.state.decision_postgres_pool = None
    if settings is not None:
        configure_logging(settings)

    app.middleware("http")(request_logging_middleware)

    @app.exception_handler(PoolTimeout)
    async def connection_pool_exhausted(_request: Request, _exc: PoolTimeout) -> JSONResponse:
        # Every pooled connection stayed busy for the whole wait. The request
        # did no work, so it is safe to send again.
        return JSONResponse(
            status_code=503,
            content={"detail": "database connections are busy; retry shortly"},
            headers={"Retry-After": "1"},
        )

    # async on purpose: a plain function would queue for a worker thread, and
    # the load balancer's health check must not wait behind slow requests.
    @app.get("/health", tags=["system"])
    async def health() -> dict[str, str]:
        resolved_settings = _get_or_load_settings(app)
        return {
            "status": "ok",
            "service": resolved_settings.service_id,
            "env": resolved_settings.env,
        }

    @app.get(
        "/internal/health",
        tags=["internal"],
        dependencies=[Depends(require_internal_key)],
    )
    def internal_health() -> dict[str, str]:
        resolved_settings = _get_or_load_settings(app)
        return {
            "status": "ok",
            "service": resolved_settings.service_id,
        }

    app.include_router(analysis_router)
    app.include_router(generation_router)
    app.include_router(decision_router)
    app.include_router(promotion_run_router)
    app.include_router(ad_experiment_router)
    app.include_router(internal_batch_router)
    app.include_router(uplift_router)
    app.include_router(promotion_offer_router)
    return app


def _get_or_load_settings(app: Any) -> Settings:
    settings = app.state.settings
    if settings is None:
        settings = load_settings()
        app.state.settings = settings
        app.state.manual_next_loop_enabled = _manual_next_loop_enabled(settings)
    return settings


def _manual_next_loop_enabled(settings: Settings | None) -> bool:
    return settings is not None and settings.env in MANUAL_NEXT_LOOP_ENABLED_ENVS


app = create_app() 
