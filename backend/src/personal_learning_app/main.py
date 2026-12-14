import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from personal_learning_app.api.auth import router as auth_router
from personal_learning_app.api.health import router as health_router
from personal_learning_app.api.knowledge import router as knowledge_router
from personal_learning_app.api.learning import router as learning_router
from personal_learning_app.api.llm import router as llm_router
from personal_learning_app.api.quiz import router as quiz_router
from personal_learning_app.api.review import router as review_router
from personal_learning_app.auth import AuthError
from personal_learning_app.db import Database
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.learning_llm import LearningLlmClient
from personal_learning_app.learning_worker import LearningWorker, complete_before_cancel
from personal_learning_app.logging import configure_logging
from personal_learning_app.quiz_generation_service import check_scripted_permission
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.settings import BACKEND_DIR, Settings, load_settings

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    frontend_dist: Path | None = None,
    *,
    learning_llm: LearningLlmClient | None = None,
    scripted_generation_allowed: bool = False,
    start_worker: bool = True,
) -> FastAPI:
    if os.geteuid() == 0:
        raise RuntimeError("Run the application as a non-root user")
    settings = settings if settings is not None else load_settings()
    if learning_llm is not None:
        if settings.app_env not in {"development", "test"}:
            raise RuntimeError("Learning LLM injection is restricted to development and test")
        if not isinstance(learning_llm, LearningLlmClient):
            raise TypeError("LearningLlmClient implementation required")
    if type(scripted_generation_allowed) is not bool or type(start_worker) is not bool:
        raise TypeError("Explicit boolean worker permissions required")
    if scripted_generation_allowed:
        check_scripted_permission(settings, learning_llm, scripted_generation_allowed)
    frontend_dist = frontend_dist or BACKEND_DIR.parent / "frontend" / "dist"
    if not (frontend_dist / "index.html").is_file():
        raise RuntimeError("Frontend build is missing")
    if not os.access(settings.knowledge_export_dir, os.R_OK | os.X_OK):
        raise RuntimeError("Export directory is not readable")
    configure_logging()
    database = Database(settings)
    worker = LearningWorker(
        database,
        settings,
        learning_llm=learning_llm,
        budget_allowed=scripted_generation_allowed,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop)) if start_worker else None
        try:
            yield
        finally:
            stop.set()
            try:
                if task is not None:
                    await complete_before_cancel(task)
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
    app.state.settings = settings
    app.state.learning_llm = learning_llm
    app.state.learning_worker = worker
    app.state.scripted_generation_allowed = scripted_generation_allowed

    @app.exception_handler(AuthError)
    def auth_error(request: Request, error: AuthError) -> JSONResponse:
        logger.info(
            "auth_request_rejected",
            extra={
                "request_id": getattr(request.state, "request_id", None),
                "error_code": error.code,
            },
        )
        headers = {"Cache-Control": "no-store"}
        if error.retry_after is not None:
            headers["Retry-After"] = str(error.retry_after)
        return JSONResponse(
            {"error": {"code": error.code, "message": error.message}},
            status_code=error.status,
            headers=headers,
        )

    @app.exception_handler(SQLAlchemyError)
    def database_error(request: Request, error: SQLAlchemyError) -> JSONResponse:
        logger.warning(
            "database_unavailable",
            exc_info=(type(error), error, error.__traceback__),
            extra={"request_id": getattr(request.state, "request_id", None)},
        )
        return JSONResponse(
            {"error": {"code": "DATABASE_UNAVAILABLE", "message": "잠시 후 다시 시도해 주세요."}},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(KnowledgeImportError)
    def knowledge_error(request: Request, error: KnowledgeImportError) -> JSONResponse:
        errors = {
            "INVALID_INPUT": (422, "입력 형식을 확인해 주세요."),
            "REVIEW_NOT_FOUND": (404, "검토 이슈 또는 요청을 찾지 못했습니다."),
            "REVIEW_CONFLICT": (409, "최신 검토 상태와 수정안을 확인해 주세요."),
            "REVIEW_SOURCE_CHANGED": (409, "최신 지식과 차단 이슈를 확인해 주세요."),
            "SCOPE_NOT_FOUND": (404, "등록된 범위를 찾지 못했습니다."),
            "CLAIM_NOT_FOUND": (404, "해당 Vault에서 Claim을 찾지 못했습니다."),
            "IMPORT_NOT_FOUND": (404, "반영 이력을 찾지 못했습니다."),
            "MANIFEST_NOT_FOUND": (404, "게시된 export를 찾지 못했습니다."),
            "CONFIGURATION_CONFLICT": (409, "등록 정보와 설정 버전을 확인해 주세요."),
            "SCOPE_DISABLED": (409, "비활성화된 범위입니다."),
            "IMPORT_IN_PROGRESS": (409, "같은 범위의 가져오기가 진행 중입니다."),
            "IMPORT_REPLACED": (409, "가져오기 점유가 만료되거나 교체됐습니다."),
            "MANIFEST_CONFLICT": (409, "같은 manifest ID에 다른 파일을 사용할 수 없습니다."),
            "REVISION_CONFLICT": (409, "이미 반영한 revision과 충돌합니다."),
            "STALE_REVISION": (409, "현재보다 오래된 revision입니다."),
            "SCOPE_OWNERSHIP_CONFLICT": (409, "다른 범위에서 소유한 지식입니다."),
            "VERIFICATION_CONFLICT": (409, "기존 검증 이력과 충돌합니다."),
            "INPUT_TOO_LARGE": (413, "요청이나 export가 너무 큽니다."),
            "EXPORT_INVALID": (422, "export 형식과 참조를 확인해 주세요."),
            "HASH_MISMATCH": (422, "export의 파일과 내용 hash를 확인해 주세요."),
            "UNSUPPORTED_SCHEMA": (422, "지원하지 않는 export 스키마입니다."),
            "IMPORT_UNAVAILABLE": (503, "지금은 지식을 가져오지 못했습니다."),
        }
        status, message = errors.get(error.code, (503, "잠시 후 다시 시도해 주세요."))
        code = error.code if error.code in errors else "IMPORT_UNAVAILABLE"
        logger.info(
            "knowledge_request_rejected",
            extra={"request_id": getattr(request.state, "request_id", None), "error_code": code},
        )
        return JSONResponse(
            {"error": {"code": code, "message": message}},
            status_code=status,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(QuizStorageError)
    def quiz_error(request: Request, error: QuizStorageError) -> JSONResponse:
        conflicts = {
            "NOT_CONFIGURED",
            "BUDGET_UNAVAILABLE",
            "COST_RECONCILIATION_REQUIRED",
            "NO_ELIGIBLE_UNITS",
            "RECOVERY_REQUIRED",
            "RECOVERY_APPROVAL_REQUIRED",
            "LEARNING_STATE_PENDING",
            "GENERATION_EXHAUSTED",
            "GENERATION_KNOWLEDGE_PENDING",
            "KNOWLEDGE_CHANGED",
            "DATE_CHANGED",
            "SESSION_CLOSED",
            "SELECTION_EXPIRED",
            "GENERATION_DEADLINE",
            "EXECUTION_REPLACED",
            "RESULT_NOT_AVAILABLE",
            "SUBMISSION_CONFLICT",
            "ALREADY_ANSWERED",
            "ITEM_INVALIDATED",
            "ITEM_KNOWLEDGE_PENDING",
        }
        if error.code in {"SESSION_NOT_FOUND", "ITEM_NOT_FOUND", "RESPONSE_NOT_FOUND"}:
            status, code = 404, error.code
        elif error.code in {"INVALID_ANSWER", "MCQ_REQUIRED", "SUBJECTIVE_REQUIRED"}:
            status, code = 422, "INVALID_ANSWER"
        elif error.code in conflicts:
            status, code = 409, error.code
        else:
            status, code = 503, "QUIZ_UNAVAILABLE"
        return JSONResponse(
            {"error": {"code": code, "message": "퀴즈 준비 상태를 확인해 주세요."}},
            status_code=status,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(Exception)
    def unexpected_error(request: Request, error: Exception) -> JSONResponse:
        logger.error(
            "request_failed",
            exc_info=(type(error), error, error.__traceback__),
            extra={"request_id": getattr(request.state, "request_id", None)},
        )
        return JSONResponse(
            {"error": {"code": "INTERNAL_ERROR", "message": "요청을 처리하지 못했습니다."}},
            status_code=500,
            headers={"Cache-Control": "no-store"},
        )

    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"], www_redirect=False
    )

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        request_id = uuid4().hex
        request.state.request_id = request_id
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
    app.include_router(auth_router)
    app.include_router(knowledge_router)
    app.include_router(review_router)
    app.include_router(learning_router)
    app.include_router(llm_router)
    app.include_router(quiz_router)
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    @app.get("/login", include_in_schema=False)
    @app.get("/help", include_in_schema=False)
    @app.get("/today", include_in_schema=False)
    @app.get("/history", include_in_schema=False)
    @app.get("/learning", include_in_schema=False)
    @app.get("/knowledge/sync", include_in_schema=False)
    @app.get("/knowledge/issues", include_in_schema=False)
    @app.get("/knowledge/issues/{issue_id:uuid}", include_in_schema=False)
    @app.get("/settings/usage", include_in_schema=False)
    @app.get("/settings/llm", include_in_schema=False)
    @app.get("/quiz/{session_id:uuid}", include_in_schema=False)
    @app.get("/quiz/{session_id:uuid}/result", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(frontend_dist / "index.html", headers={"Cache-Control": "no-store"})

    return app
