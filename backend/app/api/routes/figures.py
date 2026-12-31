from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.core.config import settings

router = APIRouter(prefix="/figures", tags=["figures"])

_FIGURES_ROOT = settings.data_dir.parent / "figures"


@router.get("/{project_id}/{figure_path:path}")
async def serve_figure(project_id: str, figure_path: str):
    """Serve an extracted figure PNG from local disk."""
    file_path = _FIGURES_ROOT / project_id / figure_path
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Figure not found")
    return FileResponse(str(file_path), media_type="image/png")
