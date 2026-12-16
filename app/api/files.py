from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from app.api.deps import handle_value_error
from app.config import Settings, get_app_settings
from app.db import get_conn, row_to_dict
from app.errors import FileTooLargeError, NotFoundError
from app.llm.messages import format_location
from app.models import FileRecord
from app.services.files import FileService

router = APIRouter()

_UPLOAD_CHUNK_BYTES = 1024 * 1024


async def _read_capped(upload: UploadFile, limit_bytes: int) -> bytes:
    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > limit_bytes:
        raise FileTooLargeError(
            f"File {upload.filename or '(unnamed)'!r} exceeds the "
            f"{limit_bytes // (1024 * 1024)} MB per-file limit."
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit_bytes:
            raise FileTooLargeError(
                f"File {upload.filename or '(unnamed)'!r} exceeds the "
                f"{limit_bytes // (1024 * 1024)} MB per-file limit."
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/api/files", response_model=list[FileRecord])
async def upload_files(
    files: list[UploadFile] = File(...),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> list[FileRecord]:
    service = FileService(conn, settings)
    limit_bytes = settings.max_upload_mb * 1024 * 1024
    results: list[FileRecord] = []
    for upload in files:
        content = await _read_capped(upload, limit_bytes)
        try:
            results.append(
                service.save_upload(
                    filename=upload.filename or "",
                    content=content,
                    content_type=upload.content_type or "",
                )
            )
        except ValueError as exc:
            raise handle_value_error(exc)
    return results


@router.get("/api/files", response_model=list[FileRecord])
async def list_files(
    subject: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> list[FileRecord]:
    return FileService(conn, settings).list(subject=subject)


@router.get("/api/files/{file_id}", response_model=FileRecord)
async def get_file(
    file_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> FileRecord:
    return FileService(conn, settings).get(file_id)


@router.get("/api/files/{file_id}/content")
async def get_file_content(
    file_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    return FileService(conn, settings).get_content(file_id)


@router.get("/api/files/{file_id}/download")
async def download_file(
    file_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
):
    from urllib.parse import quote

    blob, mime, name = FileService(conn, settings).download(file_id)
    safe = "".join(c if c.isalnum() or c in " ._-" else "_" for c in name) or "file"
    disposition = f"inline; filename=\"file\"; filename*=UTF-8''{quote(safe)}"
    return FileResponse(
        str(blob),
        media_type=mime,
        headers={
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
        },
    )


# PERF-05a: list mode used to return the ENTIRE document on every request —
# payload grew linearly with file size. Now keyset-paginated on chunk_index
# (stable, integer, unique per file): ``before_chunk=<index>`` fetches the
# page ending just below that cursor; omit it for the document's final
# (tail) page. Responses are bounded by ``limit`` (default 50, ceiling 200);
# out-of-range values are rejected at validation, never silently clamped.
# The response keeps the old ``excerpts`` item shape and adds ``total`` /
# ``has_more`` so clients can render progress without fetching anything.
EXCERPTS_DEFAULT_PAGE = 50
EXCERPTS_MAX_PAGE = 200


@router.get("/api/files/{file_id}/excerpts")
async def get_excerpts(
    file_id: str,
    chunk: str | None = None,
    before_chunk: int | None = Query(None, ge=0),
    limit: int | None = Query(None, ge=1, le=EXCERPTS_MAX_PAGE),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    if chunk is None:
        # no chunk id given: paged listing of the file's chunks
        file_row = conn.execute(
            "SELECT id FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        if file_row is None:
            raise NotFoundError("file", file_id)
        page_size = EXCERPTS_DEFAULT_PAGE if limit is None else int(limit)
        total = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM chunks WHERE file_id = ?", (file_id,)
            ).fetchone()["n"]
        )
        # Keyset scan: chunks strictly below the cursor walked downward, then
        # flipped so the response page still reads oldest -> newest.
        rows = conn.execute(
            """
            SELECT c.*, f.display_name AS file_name
            FROM chunks c JOIN files f ON f.id = c.file_id
            WHERE c.file_id = ? AND (? IS NULL OR c.chunk_index < ?)
            ORDER BY c.chunk_index DESC
            LIMIT ?
            """,
            (file_id, before_chunk, before_chunk, page_size),
        ).fetchall()
        page = list(reversed([dict(row) for row in rows]))
        remaining = (
            total
            if before_chunk is None
            else int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM chunks "
                    "WHERE file_id = ? AND chunk_index < ?",
                    (file_id, before_chunk),
                ).fetchone()["n"]
            )
        )
        has_more = remaining > len(page)
        return {
            "file_id": file_id,
            "excerpts": [
                {
                    "chunk_id": item["id"],
                    "chunk_index": item["chunk_index"],
                    "location": format_location(item),
                    "text": item["text"],
                }
                for item in page
            ],
            "total": total,
            "limit": page_size,
            "next_before": page[0]["chunk_index"] if has_more and page else None,
            "has_more": has_more,
        }
    row = conn.execute(
        """
        SELECT c.*, f.display_name AS file_name
        FROM chunks c JOIN files f ON f.id = c.file_id
        WHERE c.id = ? AND c.file_id = ?
        """,
        (chunk or "", file_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("chunk", chunk or "(none)")
    chunk_row = dict(row)

    neighbors = conn.execute(
        """
        SELECT c.id, c.text, c.chunk_index FROM chunks c
        WHERE c.file_id = ? AND c.chunk_index IN (?, ?)
        ORDER BY c.chunk_index
        """,
        (file_id, chunk_row["chunk_index"] - 1, chunk_row["chunk_index"] + 1),
    ).fetchall()
    context_around = {"before": None, "after": None}
    for neighbor in neighbors:
        if neighbor["chunk_index"] < chunk_row["chunk_index"]:
            context_around["before"] = neighbor["text"]
        else:
            context_around["after"] = neighbor["text"]

    return {
        "chunk_id": chunk_row["id"],
        "file_name": chunk_row["file_name"],
        "location": format_location(chunk_row),
        "text": chunk_row["text"],
        "context_around": context_around,
    }


@router.delete("/api/files/{file_id}", status_code=204)
async def delete_file(
    file_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    FileService(conn, settings).delete(file_id)
    return JSONResponse(status_code=204, content=None)


@router.post("/api/files/{file_id}/retry", response_model=FileRecord)
async def retry_file(
    file_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> FileRecord:
    return FileService(conn, settings).retry(file_id)
