from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/health")


@router.get("/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    code = request.app.state.database.readiness_code()
    if code is not None:
        return JSONResponse({"status": "unavailable", "code": code}, status_code=503)
    return JSONResponse({"status": "ok"})
