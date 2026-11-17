"""Accès à la base `platform` (contrat, section 8) : l'API lit tout et n'écrit que `queries`.

Une seule connexion asynchrone (psycopg 3), protégée par un verrou : les
requêtes de l'API sont courtes et peu nombreuses, une file d'attente suffit.

Base indisponible : toute requête lève `DbUnavailable`, que les routes
traduisent en réponse 503. La reconnexion est tentée au plus tôt après un
délai aléatoire croissant (1 s, 2 s, 4 s… plafonné à 5 s) : pendant ce délai,
les requêtes échouent tout de suite au lieu d'attendre chacune le délai de
connexion. Tables absentes (l'ingestion ne les a pas encore créées) : même
traitement, avec un message explicite.

Toutes les requêtes SQL sont paramétrées (`%s`) : aucune valeur reçue n'est
recopiée dans le texte SQL.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import psycopg
from psycopg.rows import dict_row

from iotcommon.db import conninfo

from .queries import ACTIVE_STATES, Query

log = logging.getLogger("api")

CONNECT_TIMEOUT_S = 3
STATEMENT_TIMEOUT_MS = 5000
RETRY_MAX_S = 5.0


class DbUnavailable(Exception):
    """Base injoignable ou pas encore prête. Le message est destiné à l'utilisateur."""


MSG_DOWN = "Base de données indisponible, nouvel essai automatique dans quelques secondes"
MSG_NO_TABLES = "Base de données pas encore initialisée par l'ingestion, nouvel essai automatique"


class Database:
    def __init__(self) -> None:
        self.conn: psycopg.AsyncConnection | None = None
        self.lock = asyncio.Lock()
        self.retry_at = 0.0  # instant (monotone) avant lequel on ne retente pas
        self.delay = 1.0
        self.available = False  # dernier état connu, pour /api/health et les journaux

    # ------------------------------------------------------------ connexion

    async def _connection(self) -> psycopg.AsyncConnection:
        if self.conn is not None and not self.conn.closed:
            return self.conn
        if time.monotonic() < self.retry_at:
            raise DbUnavailable(MSG_DOWN)
        try:
            # Les paramètres nommés complètent (et remplacent) ceux de conninfo().
            self.conn = await psycopg.AsyncConnection.connect(
                conninfo(),
                autocommit=True,
                row_factory=dict_row,
                connect_timeout=CONNECT_TIMEOUT_S,
                options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
                application_name="tp-api",
            )
        except psycopg.OperationalError as exc:
            self._failed(exc)
            raise DbUnavailable(MSG_DOWN) from None
        self.delay = 1.0
        if not self.available:
            log.info("connecté à la base de données")
        self.available = True
        return self.conn

    def _failed(self, exc: Exception) -> None:
        """Note l'échec et programme le prochain essai (délai croissant, aléatoire)."""
        if self.available or self.delay == 1.0:
            log.warning("base de données injoignable (%s), nouvel essai dans %.0f s au plus", type(exc).__name__, self.delay)
        self.available = False
        self.retry_at = time.monotonic() + self.delay * random.uniform(0.5, 1.0)
        self.delay = min(self.delay * 2, RETRY_MAX_S)

    async def close(self) -> None:
        if self.conn is not None:
            try:
                await self.conn.close()
            except Exception:
                pass
            self.conn = None

    async def _run(self, sql: str, params: tuple | dict | None = None, fetch: bool = True) -> list[dict[str, Any]]:
        """Exécute une requête ; traduit les pannes en `DbUnavailable`."""
        async with self.lock:
            # Deux essais : une connexion coupée (base redémarrée) n'est découverte
            # qu'à la requête suivante ; on se reconnecte alors une fois tout de suite.
            for attempt in (1, 2):
                conn = await self._connection()
                try:
                    cur = await conn.execute(sql, params)
                    return await cur.fetchall() if fetch else []
                except psycopg.errors.UndefinedTable:
                    raise DbUnavailable(MSG_NO_TABLES) from None
                except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                    await self.close()
                    if attempt == 2:
                        self._failed(exc)
                        raise DbUnavailable(MSG_DOWN) from None
                    log.warning("connexion à la base perdue (%s), reconnexion", type(exc).__name__)
            raise AssertionError("inaccessible")

    # ------------------------------------------------------------ lectures

    async def nodes(self) -> list[dict[str, Any]]:
        return await self._run(
            "SELECT node, network, native_id, role, period_s, meta, last_seen,"
            " temperature, humidity, pressure, battery, link FROM nodes ORDER BY node"
        )

    async def node(self, node: str) -> dict[str, Any] | None:
        rows = await self._run(
            "SELECT node, network, native_id, role, period_s, meta, last_seen,"
            " temperature, humidity, pressure, battery, link FROM nodes WHERE node = %s",
            (node,),
        )
        return rows[0] if rows else None

    async def history(self, node: str, minutes: int, limit: int) -> list[dict[str, Any]]:
        """Les `limit` mesures les plus récentes des `minutes` dernières minutes, de la plus ancienne à la plus récente."""
        return await self._run(
            "SELECT received_at, temperature, humidity, pressure, battery, link FROM ("
            "  SELECT received_at, temperature, humidity, pressure, battery, link FROM measurements"
            "  WHERE node = %s AND received_at >= now() - %s * interval '1 minute'"
            "  ORDER BY received_at DESC LIMIT %s"
            ") AS recent ORDER BY received_at ASC",
            (node, minutes, limit),
        )

    async def counters(self) -> dict[str, int]:
        rows = await self._run("SELECT name, value FROM counters")
        return {row["name"]: int(row["value"]) for row in rows}

    async def rejects(self, limit: int) -> list[dict[str, Any]]:
        return await self._run(
            "SELECT id, node, network, received_at, reason, details FROM rejects ORDER BY received_at DESC, id DESC LIMIT %s",
            (limit,),
        )

    async def queries(self, limit: int) -> list[dict[str, Any]]:
        return await self._run(
            "SELECT id, node, network, token, state, detail, created_at, updated_at, expires_at, duration_ms"
            " FROM queries ORDER BY created_at DESC LIMIT %s",
            (limit,),
        )

    async def query(self, query_id: str) -> dict[str, Any] | None:
        rows = await self._run(
            "SELECT id, node, network, token, state, detail, created_at, updated_at, expires_at, duration_ms"
            " FROM queries WHERE id = %s",
            (query_id,),
        )
        return rows[0] if rows else None

    async def active_queries(self) -> list[dict[str, Any]]:
        """Demandes encore actives en base (à reprendre au démarrage)."""
        return await self._run(
            "SELECT id, node, network, token, state, detail, created_at, updated_at, expires_at, duration_ms"
            " FROM queries WHERE state = ANY(%s) ORDER BY created_at",
            (list(ACTIVE_STATES),),
        )

    async def find_response(self, query: Query) -> Any:
        """Heure de réception d'une mesure stockée qui répond déjà à la demande, ou None.

        Sert à la reprise : la réponse a pu arriver pendant que l'API était arrêtée.
        Zigbee : première mesure du nœud reçue après la demande ; sinon même jeton.
        """
        if query.network == "zigbee":
            sql = (
                "SELECT received_at FROM measurements WHERE node = %s AND received_at > %s"
                " AND received_at <= %s ORDER BY received_at LIMIT 1"
            )
            params: tuple = (query.node, query.created_at, query.expires_at)
        else:
            sql = (
                "SELECT received_at FROM measurements WHERE node = %s AND query_token = %s"
                " AND received_at >= %s AND received_at <= %s ORDER BY received_at LIMIT 1"
            )
            params = (query.node, query.token, query.created_at, query.expires_at)
        rows = await self._run(sql, params)
        return rows[0]["received_at"] if rows else None

    # ------------------------------------------------------------ écriture

    async def save_query(self, query: Query) -> None:
        """Crée ou met à jour une demande (idempotent : on écrit l'état complet)."""
        await self._run(
            "INSERT INTO queries (id, node, network, token, state, detail, created_at, updated_at, expires_at, duration_ms)"
            " VALUES (%(id)s, %(node)s, %(network)s, %(token)s, %(state)s, %(detail)s,"
            "         %(created_at)s, %(updated_at)s, %(expires_at)s, %(duration_ms)s)"
            " ON CONFLICT (id) DO UPDATE SET state = EXCLUDED.state, detail = EXCLUDED.detail,"
            "   updated_at = EXCLUDED.updated_at, duration_ms = EXCLUDED.duration_ms",
            {
                "id": query.id,
                "node": query.node,
                "network": query.network,
                "token": query.token,
                "state": query.state,
                "detail": query.detail,
                "created_at": query.created_at,
                "updated_at": query.updated_at,
                "expires_at": query.expires_at,
                "duration_ms": query.duration_ms,
            },
            fetch=False,
        )
