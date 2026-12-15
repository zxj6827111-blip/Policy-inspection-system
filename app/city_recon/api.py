from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.auth.dependencies import require_capability, require_login, require_write
from . import service
from .export import excel
from .model import Batch, Hash, Input, Project, Text, inventory


class Sign(Input):
    digest: Hash
    decision: Literal["accept", "reject"]
    note: Text


class Annotation(Input):
    key: Hash
    kind: Literal["报送凭证", "异议", "复验线索"]
    note: Text


def gate(response: Response):
    if not service.enabled():
        raise HTTPException(404, "市库对账未启用")
    response.headers["Cache-Control"] = "private, no-store"


def connection(request: Request):
    with request.app.state.db.connect() as conn:
        try:
            yield conn
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:500]) from exc


router = APIRouter(prefix="/api/city-recon", dependencies=[Depends(gate), Depends(require_login)])
db = Depends(connection)


@router.get("")
def home(conn=db):
    conn.execute("BEGIN")
    return {**service.index(conn), "registry": inventory()}


@router.post("/projects")
def freeze(project: Project, user=Depends(require_write("users:admin")), conn=db):
    return service.freeze(conn, project, user)


@router.get("/projects/{project_id}")
def project_details(project_id: int, conn=db):
    stored, config = service._frozen(conn, "city_projects", project_id)
    return dict(project=config, digest=stored["digest"])


@router.post("/batches")
def create(batch: Batch, user=Depends(require_write("jobs:write")), conn=db):
    return service.build(conn, batch, user)


@router.get("/batches/{num}")
def details(num: int, conn=db):
    conn.execute("BEGIN")
    return service.load(conn, num)


@router.get("/batches/{num}/receipts")
def receipts(num: int, conn=db):
    conn.execute("BEGIN")
    report = service.load(conn, num, raw=True)
    return dict(id=num, digest=report["digest"], capture=report["capture"])


@router.post("/batches/{num}/sign")
def review(num: int, payload: Sign, user=Depends(require_write("review:write")), conn=db):
    return service.sign(conn, num, payload, user)


@router.post("/batches/{num}/events")
def event(num: int, payload: Annotation, user=Depends(require_write("review:write")), conn=db):
    return service.annotate(conn, num, payload, user)


@router.get("/cases/{key}")
def history(key: str, conn=db):
    return [dict(r) for r in conn.execute("SELECT * FROM city_events WHERE duty=? ORDER BY id", (key,))]


@router.get("/batches/{num}/export")
def export(num: int, scope: Literal["formal", "all"], request: Request,
           user=Depends(require_capability("export:read"))):
    with request.app.state.db.connect() as conn:
        conn.execute("BEGIN")
        report = service.load(conn, num)
    if not report["decision"] or report["decision"]["decision"] != "accept":
        raise HTTPException(409, "该批证据未经独立签收，不可下载")
    output = excel(report, scope == "formal")
    name = f'{report["project"]["city"]}市库对账-{report["project"]["purpose"]}-{num}-{scope}.xlsx'
    with request.app.state.db.connect() as conn:
        service.audit(conn, user, "export", num, scope=scope, digest=report["digest"])
    return Response(output, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
                             "Cache-Control": "private, no-store"})
