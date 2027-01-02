"""Optional FastAPI entrypoint sharing the exact same FamilyTreeService & contract.

Run with:
    uvicorn backend.fastapi_app:app --reload --host 127.0.0.1 --port 8001
"""

from __future__ import annotations

import logging
import os
import tempfile
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
from fastapi import Body, FastAPI, File, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .db import CURRENT_SCHEMA_VERSION
from .media import CONTENT_TYPES, PILLOW_AVAILABLE, snapshot_media_file
from .models import BackendError, PackageError, ValidationError, format_error_payload
from .service import FamilyTreeService
from .version import API_CONTRACT_VERSION, BACKEND_VERSION

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("FTREE_DATA_DIR", "./data/workspace"))
service = FamilyTreeService(DATA_DIR)

app = FastAPI(
    title="Családfa Backend API",
    version=BACKEND_VERSION,
    description="Hordozható SQLite + .ftree családfa adatkezelő API",
)


@app.exception_handler(BackendError)
async def backend_error_handler(request: Request, exc: BackendError) -> JSONResponse:
    logger.warning("API error on %s %s [%s]: %s", request.method, request.url.path, exc.code, exc.message)
    return JSONResponse(status_code=exc.status_code, content=exc.to_dict())


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    logger.warning("Request validation error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=422,
        content=format_error_payload(
            "validation_error",
            "A kérés adatai hiányosak vagy érvénytelen formátumúak.",
        ),
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    logger.warning("HTTP %s on %s %s", exc.status_code, request.method, request.url.path)
    if exc.status_code == 404:
        return JSONResponse(
            status_code=404,
            content=format_error_payload("not_found", "A kért végpont vagy fájl nem található."),
        )
    return JSONResponse(
        status_code=exc.status_code,
        content=format_error_payload("http_error", "A kérés feldolgozása sikertelen."),
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, _exc: Exception) -> JSONResponse:
    logger.exception("Unhandled FastAPI exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content=format_error_payload(
            "internal_error",
            "Váratlan belső szerverhiba történt.",
            "Próbáld meg újra egy pillanat múlva.",
        ),
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "engine": "fastapi-sqlite",
        "version": BACKEND_VERSION,
        "backend_version": BACKEND_VERSION,
        "pillow_available": PILLOW_AVAILABLE,
    }


@app.get("/api/version")
def version() -> dict[str, Any]:
    return {
        "backend_version": BACKEND_VERSION,
        "engine": "fastapi-sqlite",
        "schema_version": CURRENT_SCHEMA_VERSION,
        "api_contract_version": API_CONTRACT_VERSION,
    }


@app.get("/api/tree")
def get_tree(search: str = Query(default="")) -> dict[str, Any]:
    return service.get_tree_snapshot(search=search)


def _require_local_b2_origin(request: Request) -> None:
    origin_header = request.headers.get("origin")
    if not origin_header and request.headers.get("sec-fetch-site") == "same-origin":
        return
    origin = urlsplit(origin_header or "")
    if (
        origin.scheme not in ("http", "https")
        or origin.hostname not in ("127.0.0.1", "localhost", "::1")
    ):
        raise ValidationError(
            "A B2-műveletet csak a helyi alkalmazásból lehet elindítani.",
            code="B2_INVALID_ORIGIN",
        )


@app.get("/api/storage/b2")
def get_b2_settings(request: Request) -> dict[str, Any]:
    _require_local_b2_origin(request)
    return service.get_b2_settings()


@app.get("/api/storage/b2/backups")
def list_b2_backups(request: Request) -> dict[str, Any]:
    _require_local_b2_origin(request)
    return {"backups": service.list_b2_backups()}


@app.patch("/api/storage/b2")
def save_b2_settings(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_local_b2_origin(request)
    return service.save_b2_settings(payload)


@app.post("/api/storage/b2/test")
def test_b2_connection(request: Request) -> dict[str, Any]:
    _require_local_b2_origin(request)
    return service.test_b2_connection()


@app.post("/api/storage/b2/backups", status_code=201)
def create_b2_backup(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_local_b2_origin(request)
    return {"backup": service.create_b2_backup(payload)}


@app.post("/api/storage/b2/restore")
def restore_b2_backup(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_local_b2_origin(request)
    return service.restore_b2_backup(
        str(payload.get("file_name") or ""),
        str(payload.get("file_id") or ""),
        str(payload.get("bucket_id") or ""),
    )


@app.delete("/api/storage/b2")
def disconnect_b2(request: Request) -> dict[str, bool]:
    _require_local_b2_origin(request)
    service.disconnect_b2()
    return {"disconnected": True}


@app.patch("/api/tree/meta")
def rename_tree(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"meta": service.rename_tree(str(payload.get("tree_name") or ""))}


@app.get("/api/persons")
def list_persons(search: str = Query(default="")) -> dict[str, Any]:
    return {"persons": service.list_persons(search=search)}


@app.post("/api/persons", status_code=201)
def create_person(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"person": service.create_person(payload)}


@app.get("/api/persons/{person_id}")
def get_person(person_id: str) -> dict[str, Any]:
    return service.get_person_bundle(person_id)


@app.patch("/api/persons/{person_id}")
def update_person(person_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"person": service.update_person(person_id, payload)}


@app.delete("/api/persons/{person_id}")
def delete_person(person_id: str) -> dict[str, Any]:
    return service.delete_person(person_id)


@app.get("/api/trash")
def list_trash() -> dict[str, Any]:
    return service.get_trash_snapshot()


@app.post("/api/trash/{trash_item_id}/purge")
def permanently_delete_trash_item(trash_item_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.permanently_delete_trash_item(trash_item_id, payload.get("expected_revision"))


@app.post("/api/trash/purge")
def permanently_delete_all_trash(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.permanently_delete_all_trash(payload.get("expected_revision"))


@app.get("/api/trash/quarantine")
def list_quarantined_trash() -> dict[str, Any]:
    return {"items": service.list_quarantined_trash()}


@app.post("/api/trash/{trash_item_id}/restore")
def restore_person_from_trash(trash_item_id: str) -> dict[str, Any]:
    return service.restore_person_from_trash(trash_item_id)


@app.post("/api/persons/{person_id}/quick-parent", status_code=201)
def quick_parent(person_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.quick_add_parent(person_id, payload)


@app.post("/api/persons/{person_id}/quick-child", status_code=201)
def quick_child(person_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.quick_add_child(person_id, payload)


@app.post("/api/persons/{person_id}/quick-partner", status_code=201)
def quick_partner(person_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.quick_add_partner(person_id, payload)


@app.post("/api/persons/{person_id}/avatar")
async def upload_avatar(person_id: str, file: UploadFile = File(...)) -> dict[str, Any]:
    raw_bytes = await file.read()
    return service.upload_person_avatar(person_id, raw_bytes)


@app.delete("/api/persons/{person_id}/avatar")
def delete_avatar(person_id: str) -> dict[str, Any]:
    return {"person": service.remove_person_avatar(person_id)}


@app.post("/api/persons/{person_id}/sources", status_code=201)
def add_person_source(person_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.add_source_to_person(person_id, payload)


@app.delete("/api/persons/{person_id}/sources/{source_id}")
def delete_person_source(person_id: str, source_id: str) -> dict[str, Any]:
    return service.remove_source_from_person(person_id, source_id)


@app.get("/api/sources")
def list_sources(search: str = Query(default="")) -> dict[str, Any]:
    return {"sources": service.list_sources(search=search)}


@app.post("/api/sources", status_code=201)
def create_source(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"source": service.create_source(payload)}


@app.patch("/api/sources/{source_id}")
def update_source(source_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"source": service.update_source(source_id, payload)}


@app.delete("/api/sources/{source_id}")
def delete_source(source_id: str) -> dict[str, Any]:
    return service.delete_source(source_id)


@app.post("/api/unions", status_code=201)
def create_union(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"union": service.create_union(payload)}


@app.patch("/api/unions/{union_id}")
def update_union(union_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"union": service.update_union(union_id, payload)}


@app.delete("/api/unions/{union_id}")
def delete_union(union_id: str) -> dict[str, Any]:
    return service.delete_union(union_id)


@app.post("/api/relations", status_code=201)
def create_relation(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"relation": service.add_parent_child(payload)}


@app.post("/api/unknown-parent-slots", status_code=201)
def create_unknown_parent_slot(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return {"unknown_parent_slot": service.add_unknown_parent_slot(payload)}


@app.delete("/api/unknown-parent-slots/{slot_id}")
def delete_unknown_parent_slot(slot_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.delete_unknown_parent_slot(slot_id, str(payload.get("expected_workspace_revision") or ""))


@app.post("/api/unknown-parent-slots/{slot_id}/resolve")
def resolve_unknown_parent_slot(slot_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return service.resolve_unknown_parent_slot(slot_id, payload)


@app.delete("/api/relations/{child_id}/{parent_id}")
def delete_relation(child_id: str, parent_id: str) -> dict[str, Any]:
    return service.delete_parent_child(child_id, parent_id)


@app.get("/api/package/export")
def export_package() -> Response:
    with tempfile.TemporaryDirectory(prefix="ftree_dl_") as tmp_dir:
        out_file = Path(tmp_dir) / "csaladfa.ftree"
        service.export_package(out_file)
        data = out_file.read_bytes()
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="csaladfa.ftree"'},
    )


@app.post("/api/package/import")
async def import_package(file: UploadFile = File(...)) -> dict[str, Any]:
    raw_bytes = await file.read()
    if not raw_bytes:
        raise PackageError(
            "A kiválasztott .ftree csomagfájl üres.",
            code="EMPTY_ARCHIVE",
            hint="Válassz ki egy érvényes, nem üres .ftree fájlt.",
        )
    with tempfile.TemporaryDirectory(prefix="ftree_up_") as tmp_dir:
        tmp_file = Path(tmp_dir) / "upload.ftree"
        tmp_file.write_bytes(raw_bytes)
        return service.import_package(tmp_file)


@app.get("/api/gedcom/export")
def export_gedcom() -> Response:
    ged_bytes = service.export_gedcom().encode("utf-8")
    return Response(
        content=ged_bytes,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="csaladfa.ged"'},
    )


@app.post("/api/gedcom/import")
async def import_gedcom(file: UploadFile = File(...)) -> dict[str, Any]:
    raw_bytes = await file.read()
    if not raw_bytes:
        raise PackageError(
            "A kiválasztott GEDCOM (.ged) fájl üres.",
            code="EMPTY_GEDCOM",
            hint="Válassz ki egy érvényes, adatokat tartalmazó .ged fájlt.",
        )
    return service.import_gedcom(raw_bytes)


@app.post("/api/package/new")
def new_tree(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    return service.create_new_tree(tree_name=str(payload.get("tree_name") or "Új családfa"))


@app.post("/api/package/seed-sample")
def seed_sample() -> dict[str, Any]:
    return service.seed_sample_family()


@app.post("/api/undo")
def undo_action() -> dict[str, Any]:
    return service.undo_last_action()


@app.get("/media/{rel_path:path}")
async def serve_media(rel_path: str, request: Request) -> Response:
    snapshot = await run_in_threadpool(
        snapshot_media_file,
        service.workspace_dir,
        f"media/{rel_path}",
    )
    if snapshot is None:
        raise StarletteHTTPException(status_code=404)

    async def close_snapshot() -> None:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(snapshot.close)

    try:
        etag = f'W/"{snapshot.mtime_ns:x}-{snapshot.size:x}"'
        last_modified = formatdate(snapshot.mtime, usegmt=True)
        headers = {"ETag": etag, "Last-Modified": last_modified}

        if_none_match = request.headers.get("if-none-match")
        not_modified = False
        if if_none_match is not None:
            expected = etag.removeprefix("W/")
            not_modified = any(
                candidate.strip() == "*"
                or candidate.strip().removeprefix("W/") == expected
                for candidate in if_none_match.split(",")
            )
        else:
            if_modified_since = request.headers.get("if-modified-since")
            if if_modified_since:
                try:
                    modified_since = parsedate_to_datetime(if_modified_since).timestamp()
                except (TypeError, ValueError, OverflowError):
                    pass
                else:
                    not_modified = int(snapshot.mtime) <= int(modified_since)

        if not_modified:
            await close_snapshot()
            return Response(status_code=304, headers=headers)

        ctype = CONTENT_TYPES.get(snapshot.suffix, "application/octet-stream")
        headers["Content-Length"] = str(snapshot.size)

        async def chunks():
            try:
                while True:
                    chunk = await run_in_threadpool(snapshot.stream.read, 64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                await close_snapshot()

        class MediaSnapshotStreamingResponse(StreamingResponse):
            async def __call__(self, scope, receive, send) -> None:
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    try:
                        close_iterator = getattr(self.body_iterator, "aclose", None)
                        if close_iterator is not None:
                            await close_iterator()
                    finally:
                        await close_snapshot()

        return MediaSnapshotStreamingResponse(chunks(), media_type=ctype, headers=headers)
    except BaseException as exc:
        try:
            await close_snapshot()
        except BaseException as cleanup_error:
            exc.add_note(f"Media snapshot cleanup also failed: {cleanup_error!r}")
        raise
