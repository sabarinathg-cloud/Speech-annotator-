import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as DatabasePoolTimeout

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.routers import auth, exports, health, hiring, jobs, media, metrics, organizations, pii_labels, security, tasks, uploads, users
from app.services.errors import ServiceError
from app.services.pii_detection_service import start_pii_model_preload
from app.services.metrics_cache import MetricsSnapshotCache

settings = get_settings()
configure_logging()


@asynccontextmanager
async def lifespan(application: FastAPI):
    # Waiting here must be asynchronous: blocking sync dependency workers on
    # pool checkout can prevent requests holding connections from finishing.
    application.state.database_request_slots = asyncio.Semaphore(
        min(32, settings.database_pool_size + settings.database_max_overflow)
    )
    application.state.metrics_request_slots = asyncio.Semaphore(2)
    application.state.metrics_cache = MetricsSnapshotCache(settings.metrics_snapshot_ttl_seconds)
    if settings.pii_model_preload_enabled:
        start_pii_model_preload()
    yield


async def admit_database_request(request: Request):
    path = request.url.path
    if not path.startswith(settings.api_v1_prefix + "/") or path.startswith(settings.api_v1_prefix + "/media/"):
        yield
        return
    slots = request.app.state.database_request_slots
    metrics_paths = {"/metrics/admin", "/metrics/admin/delivery"}
    metrics_slots = (
        request.app.state.metrics_request_slots
        if path.removeprefix(settings.api_v1_prefix) in metrics_paths else None
    )
    metrics_acquired = False
    database_acquired = False
    try:
        try:
            # Heavy reports cannot occupy every worker/connection needed for saves.
            if metrics_slots is not None:
                await asyncio.wait_for(metrics_slots.acquire(), timeout=settings.database_pool_timeout)
                metrics_acquired = True
            await asyncio.wait_for(slots.acquire(), timeout=settings.database_pool_timeout)
            database_acquired = True
        except TimeoutError:
            raise HTTPException(
                status_code=503, detail="The server is busy. Please retry shortly.", headers={"Retry-After": "1"}
            ) from None
        yield
    finally:
        if database_acquired:
            slots.release()
        if metrics_acquired:
            metrics_slots.release()



app = FastAPI(
    title=settings.app_name, debug=settings.debug, lifespan=lifespan,
    dependencies=[Depends(admit_database_request)],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(ServiceError)
async def service_error_handler(_: Request, exc: ServiceError):
    body: dict = {"detail": exc.message}
    body.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=body)


@app.exception_handler(DatabasePoolTimeout)
async def database_busy_handler(_: Request, exc: DatabasePoolTimeout):
    return JSONResponse(
        status_code=503,
        content={"detail": "The database is busy. Please retry shortly."},
        headers={"Retry-After": "1"},
    )


app.include_router(health.router)
app.include_router(auth.router, prefix=settings.api_v1_prefix)
app.include_router(uploads.router, prefix=settings.api_v1_prefix)
app.include_router(tasks.router, prefix=settings.api_v1_prefix)
app.include_router(exports.router, prefix=settings.api_v1_prefix)
app.include_router(jobs.router, prefix=settings.api_v1_prefix)
app.include_router(media.router, prefix=settings.api_v1_prefix)
app.include_router(users.router, prefix=settings.api_v1_prefix)
app.include_router(organizations.router, prefix=settings.api_v1_prefix)
app.include_router(pii_labels.router, prefix=settings.api_v1_prefix)
app.include_router(metrics.router, prefix=settings.api_v1_prefix)
app.include_router(security.router, prefix=settings.api_v1_prefix)
app.include_router(hiring.router, prefix=settings.api_v1_prefix)
