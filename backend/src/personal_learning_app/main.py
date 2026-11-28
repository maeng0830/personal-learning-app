import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from personal_learning_app.api.health import router as health_router
from personal_learning_app.db import Database
from personal_learning_app.logging import configure_logging
from personal_learning_app.settings import BACKEND_DIR, Settings, load_settings

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, frontend_dist: Path | None = None) -> FastAPI:
    if os.geteuid() == 0:
        raise RuntimeError("Run the application as a non-root user")
    settings = settings if settings is not None else load_settings()
    frontend_dist = frontend_dist or BACKEND_DIR.parent / "frontend" / "dist"
    if not (frontend_dist / "index.html").is_file():
        raise RuntimeError("Frontend build is missing")
    if not os.access(settings.knowledge_export_dir, os.R_OK | os.X_OK):
        raise RuntimeError("Export directory is not readable")
    configure_logging()
    database = Database(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            database.engine.dispose()

    development = settings.app_env == "development"
    app = FastAPI(
        lifespan=lifespan,
        docs_url="/docs" if development else None,
        redoc_url="/redoc" if development else None,
        openapi_url="/openapi.json" if development else None,
    )
    app.state.database = database
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"], www_redirect=False
    )

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        request_id = uuid4().hex
        started = perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            if request.url.path.startswith(("/api/", "/health/")):
                response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            logger.info(
                "request_completed",
                extra={
                    "request_id": request_id,
                    "path": request.url.path,
                    "status_code": status,
                    "duration_ms": round((perf_counter() - started) * 1000, 2),
                },
            )

    app.include_router(health_router)
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(frontend_dist / "index.html", headers={"Cache-Control": "no-store"})

    return app
