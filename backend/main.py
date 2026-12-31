from __future__ import annotations
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Make core importable
sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api.routes.knowledge import router as knowledge_router
from app.api.routes.feedback import router as feedback_router
from app.api.routes.sessions import router as sessions_router
from app.api.routes.structure_registry import router as structure_registry_router
from app.api.routes.figures import router as figures_router
from app.api.routes.spreadsheet import router as spreadsheet_router
from app.api.routes.harness import router as harness_router
from app.core.central_db import run_migrations
from app.core.config import settings
from app.core.services import get_knowledge_service
from core.ai_core.memory.learning_db import init_db as init_learning_db
from core.ai_core.memory.figure_store import init_figures_table
from structure_registry.registry import init_registry


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Central schema first (3.1) — deliberately NOT wrapped in try/except:
    # a backend that cannot migrate its store must refuse to boot.
    run_migrations(
        settings.central_db_path,
        app_build=settings.app_build,
        legacy_engine_db=settings.data_dir / "spreadsheet" / "schema_store.db",
    )
    try:
        init_learning_db()
    except Exception:
        pass
    try:
        init_registry()
    except Exception:
        pass
    try:
        init_figures_table()
    except Exception:
        pass
    yield
    # Shutdown: stop folder watcher cleanly
    try:
        get_knowledge_service().stop_folder_watch()
    except Exception:
        pass


app = FastAPI(title=settings.app_name, lifespan=lifespan)
# Loopback-only UI origins (Vite dev server); backend itself binds 127.0.0.1.
# Revisit for packaged Electron (file:// origin) — docs/PROJECT.md §6.6.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(knowledge_router, prefix="/api")
app.include_router(feedback_router, prefix="/api")
app.include_router(sessions_router, prefix="/api")
app.include_router(structure_registry_router, prefix="/api")
app.include_router(figures_router, prefix="/api")
app.include_router(spreadsheet_router, prefix="/api")
app.include_router(harness_router, prefix="/api")


@app.get("/")
def root():
    return {"app": settings.app_name, "status": "running"}
