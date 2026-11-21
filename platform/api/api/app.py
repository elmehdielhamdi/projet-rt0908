"""Application FastAPI : routes `/api/...` et tableau de bord, sans authentification (réseau local du TP)."""

from __future__ import annotations

import mimetypes
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Path as PathParam, Query as QueryParam, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from iotcommon.constants import MEASURE_FIELDS

from .nodes import NODE_PATTERN, clean_link, default_record, merge_rows, node_view, record_from_row, state_summary
from .queries import Query, iso_utc
from .service import Platform, UnknownNode, utcnow
from .store import DbUnavailable

STATIC_DIR = Path("/app/static")

# Modules ES : le navigateur exige text/javascript, et l'image slim n'a pas de table des types.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")

NodeName = Annotated[str, PathParam(pattern=NODE_PATTERN, description="Nom court du nœud, par exemple lora-01")]


def create_app(platform: Platform | None = None, static_dir: Path = STATIC_DIR) -> FastAPI:
    platform = platform or Platform()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await platform.start()
        try:
            yield
        finally:
            await platform.stop()

    # Pas de /docs ni /redoc : ces pages chargent leurs scripts depuis un CDN.
    app = FastAPI(
        title="Plateforme IoT multi-réseaux",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.platform = platform

    @app.exception_handler(DbUnavailable)
    async def db_unavailable(_request: Request, exc: DbUnavailable) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "5"})

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        """Service vivant. `mqtt` et `db` donnent le dernier état connu des connexions."""
        return {"status": "ok", "mqtt": platform.mqtt_connected, "db": platform.db.available}

    @app.get("/api/nodes")
    async def list_nodes() -> list[dict[str, Any]]:
        now = utcnow()
        return [node_view(rec, now) for rec in merge_rows(await platform.db.nodes())]

    @app.get("/api/nodes/{node}")
    async def get_node(node: NodeName) -> dict[str, Any]:
        record = await _node_record(platform, node)
        return node_view(record, utcnow())

    @app.get("/api/nodes/{node}/history")
    async def node_history(
        node: NodeName,
        minutes: Annotated[int, QueryParam(ge=1, le=1440)] = 60,
        limit: Annotated[int, QueryParam(ge=1, le=1000)] = 500,
    ) -> list[dict[str, Any]]:
        await _node_record(platform, node)  # 404 si inconnu
        rows = await platform.db.history(node, minutes, limit)
        return [
            {"received_at": iso_utc(r["received_at"]), **{f: r[f] for f in MEASURE_FIELDS}, "link": clean_link(r["link"])}
            for r in rows
        ]

    @app.post("/api/nodes/{node}/query", status_code=202)
    async def query_node(node: NodeName) -> JSONResponse:
        try:
            query, created = await platform.request_query(node)
        except UnknownNode:
            raise HTTPException(404, f"Nœud inconnu : {node}") from None
        return JSONResponse(query, status_code=202 if created else 200)

    @app.get("/api/queries")
    async def list_queries(limit: Annotated[int, QueryParam(ge=1, le=500)] = 50) -> list[dict[str, Any]]:
        rows = await platform.db.queries(limit)
        result = []
        for row in rows:
            # La version en mémoire est plus fraîche si l'écriture en base est en cours.
            fresh = platform.memory_query(str(row["id"]))
            result.append((fresh or Query.from_row(row)).to_dict())
        return result

    @app.get("/api/queries/{query_id}")
    async def get_query(query_id: uuid.UUID) -> dict[str, Any]:
        fresh = platform.memory_query(str(query_id))
        if fresh is not None:
            return fresh.to_dict()
        row = await platform.db.query(str(query_id))
        if row is None:
            raise HTTPException(404, "Demande introuvable")
        return Query.from_row(row).to_dict()

    @app.get("/api/counters")
    async def counters() -> dict[str, Any]:
        stored = await platform.db.counters()
        now = utcnow()
        views = [node_view(rec, now) for rec in merge_rows(await platform.db.nodes())]
        names = ("received", "accepted", "rejected", "deduplicated", "replays")
        updated_at = (platform.counters or {}).get("updated_at")
        return {**{n: stored.get(n, 0) for n in names}, "updated_at": updated_at, "nodes": state_summary(views)}

    @app.get("/api/rejects")
    async def rejects(limit: Annotated[int, QueryParam(ge=1, le=500)] = 50) -> list[dict[str, Any]]:
        rows = await platform.db.rejects(limit)
        return [
            {
                "id": r["id"],
                "node": r["node"],
                "network": r["network"],
                "received_at": iso_utc(r["received_at"]),
                "reason": r["reason"],
                "details": r["details"] if isinstance(r["details"], list) else [],
            }
            for r in rows
        ]

    app.mount("/", StaticFiles(directory=static_dir, html=True), name="tableau-de-bord")

    return app


async def _node_record(platform: Platform, node: str):
    """Fiche d'un nœud (base, sinon liste des nœuds) ; 404 s'il est inconnu des deux."""
    row = await platform.db.node(node)
    if row is not None:
        return record_from_row(row)
    record = default_record(node)
    if record is None:
        raise HTTPException(404, f"Nœud inconnu : {node}")
    return record
