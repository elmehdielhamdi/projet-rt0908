"""Application FastAPI : routes de la section 7 du contrat et fichiers du tableau de bord.

Les routes `/api/...` sont déclarées avant les fichiers statiques et ont donc
priorité. Erreurs : toujours un objet JSON `{"detail": "<message en français>"}`
(404 inconnu, 422 paramètre invalide, 503 base indisponible).

Aucune authentification des utilisateurs : limite assumée du TP (réseau local
de démonstration), notée dans NOTES.md.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import time
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query as QueryParam, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from iotcommon.constants import MEASURE_FIELDS

from .events import Subscriber
from .nodes import NODE_PATTERN, clean_link, default_record, merge_rows, node_view, record_from_row, state_summary
from .queries import Query, iso_utc
from .security import allowed_hosts_from_env, cross_site_refusal, host_allowed
from .service import Platform, UnknownNode, utcnow
from .store import DbUnavailable

log = logging.getLogger("api")

STATIC_DIR = Path(os.environ.get("TP_API_STATIC_DIR", "/app/static"))

# Le tableau de bord utilise des modules ES : le navigateur exige le type
# text/javascript (contrat, section 7). On ne dépend pas de la table des types
# du système (absente de l'image python:3.12-slim).
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")

# En-têtes prudents. La politique de contenu n'autorise que les ressources du
# site lui-même ('self') : rien depuis Internet, aucun script intégré à la page
# (le tableau de bord n'en utilise pas ; sa page déclare aussi sa propre politique).
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

NOT_INSTALLED_PAGE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><title>Plateforme IoT</title></head>
<body><h1>Plateforme IoT</h1>
<p>L'interface du tableau de bord n'est pas encore installée. L'API répond sur <a href="/api/nodes">/api/nodes</a>.</p>
</body></html>"""

KEEPALIVE_S = 15.0
PING = ServerSentEvent(comment="ping")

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

    # Pas de page de documentation interactive (/docs, /redoc) : elle chargerait
    # ses scripts depuis un CDN. La description OpenAPI reste sur /api/openapi.json.
    app = FastAPI(
        title="Plateforme IoT multi-réseaux",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.platform = platform

    # ------------------------------------------------------------ erreurs

    @app.exception_handler(DbUnavailable)
    async def db_unavailable(_request: Request, exc: DbUnavailable) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "5"})

    @app.exception_handler(RequestValidationError)
    async def invalid_parameters(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"param": str(err.get("loc", ["?"])[-1]), "message": _french_error(err)}
            for err in exc.errors()
        ]
        names = ", ".join(e["param"] for e in errors)
        return JSONResponse({"detail": f"Paramètre invalide : {names}", "errors": errors}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if exc.status_code != 404 or exc.detail != "Not Found" else "Ressource introuvable"
        if exc.status_code == 405:
            detail = "Méthode non autorisée"
        return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    allowed_hosts = allowed_hosts_from_env()

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # Contrôles d'en-têtes avant toute route (voir api/security.py).
        if not host_allowed(request.headers.get("host"), allowed_hosts):
            response = JSONResponse(
                {"detail": "Hôte non autorisé (en-tête Host) ; ajoutez-le à TP_API_ALLOWED_HOSTS si besoin"},
                status_code=400,
            )
        elif (refusal := cross_site_refusal(request.method, request.headers, request.url.scheme)) is not None:
            response = JSONResponse({"detail": refusal}, status_code=403)
        else:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if not request.url.path.startswith("/api/"):
            response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    # ------------------------------------------------------------ santé

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        """Service vivant. `mqtt` et `db` donnent le dernier état connu des connexions."""
        return {"status": "ok", "mqtt": platform.mqtt_connected, "db": platform.db.available}

    # ------------------------------------------------------------ nœuds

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

    # ------------------------------------------------------------ demandes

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

    # ------------------------------------------------------------ compteurs et rejets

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

    # ------------------------------------------------------------ flux SSE

    async def sse_subscription() -> Subscriber:
        """Dépendance : admet le client avant le début du flux (sinon 503).

        Le désabonnement est fait par le générateur du flux. Si le client part
        avant même le début du flux, sa file finit pleine et il est retiré
        automatiquement (voir events.py).
        """
        sub = platform.subscribe()
        if sub is None:
            raise HTTPException(503, "Flux indisponible (trop de clients ou arrêt en cours), réessayez plus tard")
        return sub

    @app.get("/api/stream", response_class=EventSourceResponse)
    async def stream(sub: Subscriber = Depends(sse_subscription)) -> AsyncIterable[ServerSentEvent]:  # noqa: B008
        """Événements `measure`, `node`, `query`, `counters`, `reject`.

        Un commentaire de maintien (« : ping ») part toutes les 15 s (contrat,
        section 7), que des événements aient circulé ou non. (La dépendance
        est passée en valeur par défaut : `sse_subscription` est une fonction
        locale, qu'une annotation différée ne saurait pas retrouver.)
        """
        yield ServerSentEvent(comment="flux de la plateforme IoT", retry=3000)
        next_ping = time.monotonic() + KEEPALIVE_S
        try:
            while True:
                try:
                    item = await asyncio.wait_for(sub.queue.get(), timeout=max(0.0, next_ping - time.monotonic()))
                except TimeoutError:
                    item = PING
                if item is None or sub.closed:
                    return  # arrêt du service ou client trop lent
                if time.monotonic() >= next_ping:
                    # Maintien toutes les 15 s, même quand les événements se suivent
                    # (FastAPI n'en envoie qu'après 15 s de silence).
                    next_ping = time.monotonic() + KEEPALIVE_S
                    yield PING
                if item is not PING:
                    yield item
        finally:
            platform.events.unsubscribe(sub)

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
    async def api_not_found(path: str) -> JSONResponse:
        return JSONResponse({"detail": "Ressource introuvable"}, status_code=404)

    # ------------------------------------------------------------ tableau de bord

    if (static_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="tableau-de-bord")
    else:
        log.warning("tableau de bord absent (%s/index.html) : page d'attente servie sur /", static_dir)

        @app.get("/", response_class=HTMLResponse, include_in_schema=False)
        async def not_installed() -> str:
            return NOT_INSTALLED_PAGE

    return app


async def _node_record(platform: Platform, node: str):
    """Fiche d'un nœud (base, sinon contrat) ; 404 s'il est inconnu des deux."""
    row = await platform.db.node(node)
    if row is not None:
        return record_from_row(row)
    record = default_record(node)
    if record is None:
        raise HTTPException(404, f"Nœud inconnu : {node}")
    return record


def _french_error(err: dict[str, Any]) -> str:
    """Message d'erreur de validation en français, d'après le type d'erreur de pydantic."""
    kind, ctx = err.get("type", ""), err.get("ctx") or {}
    if kind == "string_pattern_mismatch":
        return "format invalide (lettres, chiffres, « - » ou « _ », 32 caractères au plus)"
    if kind == "greater_than_equal":
        return f"doit être supérieur ou égal à {ctx.get('ge')}"
    if kind == "less_than_equal":
        return f"doit être inférieur ou égal à {ctx.get('le')}"
    if kind in ("int_parsing", "int_from_float"):
        return "entier attendu"
    if kind.startswith("uuid"):
        return "identifiant UUID attendu"
    if kind == "missing":
        return "paramètre obligatoire"
    return "valeur refusée"

