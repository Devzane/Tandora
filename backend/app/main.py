"""FastAPI application initialization, lifecycle management, and core endpoints."""

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.database import SessionLocal, get_db
from app.api.v1 import api_v1_router
from app.services.draft_service import recover_stale_generation_requests_if_ready
from app.ui import ui_router
from app.middleware.security import LocalSecurityMiddleware

# Configure local logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("tandora")


def run_startup_stale_generation_recovery() -> int:
    """Recover expired 'in_progress' draft generation requests during startup without leaking DB sessions."""
    override = app.dependency_overrides.get(get_db)
    if override is not None:
        resource = override()
        if hasattr(resource, "__next__"):
            db = next(resource)
            exc_thrown = False
            try:
                return recover_stale_generation_requests_if_ready(db)
            except BaseException as exc:
                exc_thrown = True
                try:
                    resource.throw(exc)
                except StopIteration:
                    return 0
                raise
            finally:
                if not exc_thrown:
                    try:
                        next(resource)
                    except StopIteration:
                        pass
                if hasattr(resource, "close"):
                    resource.close()
        if hasattr(resource, "__enter__") and hasattr(resource, "__exit__"):
            with resource as db:
                return recover_stale_generation_requests_if_ready(db)
        try:
            return recover_stale_generation_requests_if_ready(resource)
        finally:
            if hasattr(resource, "close"):
                resource.close()

    db = SessionLocal()
    try:
        return recover_stale_generation_requests_if_ready(db)
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan context manager."""
    settings = get_settings()
    logger.info(
        "Starting Tandora Local Hub on http://%s:%d (Dry Run: %s)",
        settings.fastapi_host,
        settings.fastapi_port,
        settings.dry_run
    )
    try:
        recovered_count = run_startup_stale_generation_recovery()
        if recovered_count > 0:
            logger.warning(
                "Recovered %d stale in-progress draft generation request(s) during startup.",
                recovered_count,
            )
    except Exception as exc:
        logger.warning(
            "Startup stale generation recovery skipped due to database error (%s).",
            type(exc).__name__,
        )
    yield
    logger.info("Tandora Local Hub shutting down.")


app = FastAPI(
    title="Tandora Local Hub",
    description="Local-first AI-powered lead management and personalized outreach application.",
    version="1.0.0",
    lifespan=lifespan
)

# Local origin, CSRF, and secure headers middleware
app.add_middleware(LocalSecurityMiddleware)

# Mount static assets
static_path = Path(__file__).resolve().parent / "static"
if static_path.exists():
    app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

# Mount API Routers
app.include_router(api_v1_router)

# Mount Local Web UI Routers
app.include_router(ui_router)


@app.get("/health", tags=["System"])
def health_check():
    """Health check endpoint returning system status and current timestamp."""
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service": "tandora",
        "version": "1.0.0"
    }
