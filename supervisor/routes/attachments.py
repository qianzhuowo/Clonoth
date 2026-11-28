"""/v1/attachments/*、/v1/sessions/{id}/file：附件上传与工作区文件下载。"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from ..state import SupervisorState
from ._deps import get_state

router = APIRouter()


@router.post("/v1/attachments/upload")
async def upload_attachment(
    file: UploadFile = File(...),
    conversation_key: str = Query("default"),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Upload a file attachment. Returns path relative to workspace root."""
    safe_key = conversation_key.replace(":", "_").replace("/", "_").replace("..", "_")
    att_dir = st.workspace_root / "data" / "attachments" / safe_key
    att_dir.mkdir(parents=True, exist_ok=True)

    ext = Path(file.filename or "file").suffix or ""
    unique_name = f"{int(time.time())}_{os.urandom(6).hex()}{ext}"
    save_path = att_dir / unique_name

    content = await file.read()
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File too large (max 50MB)")
    save_path.write_bytes(content)

    rel_path = save_path.relative_to(st.workspace_root).as_posix()
    mime_type = file.content_type or "application/octet-stream"
    return {
        "path": rel_path,
        "name": file.filename or unique_name,
        "size": len(content),
        "mime_type": mime_type,
        "type": "image" if mime_type.startswith("image/") else "file",
    }


@router.get("/v1/sessions/{session_id}/file")
async def session_file(
    session_id: str,
    path: str = Query(..., description="File path (workspace-relative or absolute)"),
    st: SupervisorState = Depends(get_state),
) -> FileResponse:
    """Serve a file scoped to a session's workspace.

    Security model:
      1. Admin token required (same as other session endpoints).
      2. The file must be inside the session's workspace directory,
         OR inside workspace_root/data/ (attachments, artifacts, temp).
      3. Paths outside both scopes are rejected with 403.

    This is the single file-serving endpoint for the web frontend and
    future IDE plugins. Files are resolved relative to the session's
    workspace; absolute paths are also accepted but still checked.
    """
    raw_path = str(path or "").replace("\\", "/").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="empty path")

    # ── Resolve session workspace ──
    ws_root = st.workspace_root.resolve()
    session_workspace: Path | None = None
    ws_info = st.get_session_workspace(session_id.strip())
    if ws_info and ws_info.get("path"):
        session_workspace = Path(ws_info["path"]).resolve()

    # ── Resolve file path ──
    resolve_base = session_workspace or ws_root
    if raw_path.startswith("/"):
        target = Path(raw_path).resolve()
    else:
        target = (resolve_base / raw_path).resolve()
    if not target.is_file():
        raise HTTPException(status_code=404, detail="file not found")

    # ── Access check: session workspace ──
    if session_workspace:
        try:
            target.relative_to(session_workspace)
            return FileResponse(str(target))
        except ValueError:
            pass

    # ── Access check: data/ safe directories (always allowed) ──
    _data_dir = (ws_root / "data").resolve()
    try:
        target.relative_to(_data_dir)
        return FileResponse(str(target))
    except ValueError:
        pass

    raise HTTPException(status_code=403, detail="file outside session workspace")


# Legacy redirect: old /v1/attachments/file → new session endpoint
@router.get("/v1/attachments/file")
async def attachment_file_legacy(
    path: str = Query(...),
    session_id: str = Query(""),
) -> FileResponse:
    """Legacy endpoint — redirects to /v1/sessions/{session_id}/file."""
    sid = session_id.strip() or "_default"
    return await session_file(sid, path=path)
