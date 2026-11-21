"""Cœur de l'API : tout tourne dans la boucle asyncio, paho lui passe juste les messages."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import paho.mqtt.client as paho

from iotcommon import mqtt
from iotcommon.constants import MQTT_QOS, NODES, TOPIC_COUNTERS, TOPIC_Z2M_BRIDGE_LOGGING

from . import messages
from .queries import Effects, Publish, Query, QueryBook
from .store import Database, DbUnavailable

log = logging.getLogger("api")

MQTT_USER = "api"
SUBSCRIPTIONS = (
    "iot/#",  # mesures normalisées, compteurs
    "application/+/device/+/event/txack",  # LoRaWAN : message descendant émis
    TOPIC_Z2M_BRIDGE_LOGGING,  # Zigbee : échecs de lecture
)
CLOCK_PERIOD_S = 1.0
DB_LOOP_PERIOD_S = 2.0


class UnknownNode(Exception):
    """Nœud absent de la liste et de la base."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Platform:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or Database()
        self.book = QueryBook()
        self.client: paho.Client | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.counters: dict[str, Any] | None = None  # derniers compteurs reçus sur iot/compteurs
        self.dirty: dict[str, Query] = {}  # demandes modifiées pas encore écrites en base
        self.recent: dict[str, Query] = {}  # demandes modifiées récemment (lecture la plus fraîche)
        self.resumed = False
        self._resume_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.client = mqtt.make_client(MQTT_USER, subscriptions=SUBSCRIPTIONS, on_message=self._from_paho)
        mqtt.start(self.client)
        self._tasks = [asyncio.create_task(self._clock()), asyncio.create_task(self._db_loop())]
        log.info("API démarrée, abonnements : %s", ", ".join(SUBSCRIPTIONS))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.flush()
        if self.client is not None:
            await asyncio.to_thread(mqtt.stop, self.client, MQTT_USER)
        await self.db.close()
        log.info("API arrêtée")

    @property
    def mqtt_connected(self) -> bool:
        return self.client is not None and self.client.is_connected()

    def _from_paho(self, topic: str, payload: bytes) -> None:
        """Fil réseau de paho : remet le message à la boucle asyncio, rien d'autre."""
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.handle_message, topic, bytes(payload))

    def handle_message(self, topic: str, payload: bytes) -> None:
        try:
            self._dispatch(topic, payload)
        except Exception:  # un message fautif ne doit jamais arrêter le service
            log.exception("erreur pendant le traitement d'un message de %s", topic)

    def _dispatch(self, topic: str, payload: bytes) -> None:
        now = utcnow()
        if topic == TOPIC_COUNTERS:
            counters = messages.counters_from_message(payload)
            if counters is not None:
                self.counters = counters
        elif topic.startswith("iot/") and topic.endswith("/mesure"):
            measure = messages.measure_from_message(topic, payload)
            if measure is None:
                log.warning("mesure normalisée non conforme ignorée sur %s", topic)
                return
            self.apply(self.book.on_measure(measure.node, measure.network, measure.received_at, measure.query_token, now))
        elif topic.endswith("/event/txack"):
            queue_item_id = messages.txack_queue_item(topic, payload)
            if queue_item_id is not None:
                self.apply(self.book.on_txack(queue_item_id, now))
        elif topic == TOPIC_Z2M_BRIDGE_LOGGING:
            node = messages.zigbee_failed_node(payload)
            if node is not None:
                self.apply(self.book.on_zigbee_failure(node, now))

    def publish(self, command: Publish) -> None:
        """Publie une commande en QoS 1. Broker absent : paho la garde et l'envoie à la reconnexion."""
        if self.client is None:
            return
        info = self.client.publish(command.topic, json.dumps(command.payload, separators=(",", ":")), qos=MQTT_QOS)
        if info.rc == paho.MQTT_ERR_SUCCESS:
            log.info("commande publiée sur %s", command.topic)
        elif info.rc == paho.MQTT_ERR_NO_CONN:
            log.warning("broker injoignable : commande pour %s gardée jusqu'à la reconnexion", command.topic)
        else:
            log.warning("publication sur %s refusée par le client MQTT (code %s)", command.topic, info.rc)

    def apply(self, effects: Effects) -> None:
        for command in effects.publishes:
            self.publish(command)
        for query in effects.changed:
            log.info("interrogation %s de %s (%s) : %s, %s", query.id, query.node, query.network, query.state, query.detail)
            self.dirty[query.id] = query
            self.recent[query.id] = query
        if effects.changed:
            self._trim_recent()
            # On garde une référence à la tâche, sinon asyncio peut la détruire avant la fin.
            task = asyncio.get_running_loop().create_task(self.flush())
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def request_query(self, node: str) -> tuple[dict[str, Any], bool]:
        """Renvoie (demande, créée ?) ; lève `UnknownNode` (404) ou `DbUnavailable` (503)."""
        await self.ensure_resumed()
        existing = self.book.active_for(node)
        if existing is not None:
            return existing.to_dict(), False
        row = await self.db.node(node)
        known = NODES.get(node)
        if row is None and known is None:
            raise UnknownNode(node)
        network = row["network"] if row else known[0]  # type: ignore[index]
        meta = row["meta"] if row and isinstance(row.get("meta"), dict) else {}
        # Une autre requête a pu créer une demande pendant l'attente de la base.
        existing = self.book.active_for(node)
        if existing is not None:
            return existing.to_dict(), False

        query = self.book.create(node, network, utcnow())
        try:
            await self.db.save_query(query)
        except DbUnavailable:
            # Demande abandonnée (503) : elle ne doit réapparaître nulle part.
            self.book.discard(query)
            self.dirty.pop(query.id, None)
            self.recent.pop(query.id, None)
            raise
        log.info("interrogation %s de %s (%s) créée, jeton %d", query.id, node, network, query.token)
        # Sans effet si la demande a déjà réussi ou expiré pendant l'enregistrement.
        self.apply(self.book.start(query, meta, utcnow(), broker_connected=self.mqtt_connected))
        await self.flush()
        return query.to_dict(), True

    def memory_query(self, query_id: str) -> Query | None:
        """Demande active ou récente en mémoire, plus fraîche que la base."""
        for query in self.book.active.values():
            if query.id == query_id:
                return query
        return self.recent.get(query_id)

    async def ensure_resumed(self) -> None:
        """Reprend une seule fois les demandes restées actives en base (au démarrage)."""
        if self.resumed:
            return
        async with self._resume_lock:
            if self.resumed:
                return
            rows = await self.db.active_queries()
            now = utcnow()
            for row in rows:
                query = Query.from_row(row)
                answered_at = await self.db.find_response(query)
                log.info("reprise de l'interrogation %s de %s (%s)", query.id, query.node, query.state)
                self.apply(self.book.resume(query, now, answered_at))
            self.resumed = True
            if rows:
                log.info("%d interrogation(s) reprise(s) après redémarrage", len(rows))

    async def flush(self) -> None:
        """Écrit les demandes modifiées ; base absente : elles attendent le prochain essai."""
        async with self._flush_lock:
            while self.dirty:
                query_id, query = next(iter(self.dirty.items()))
                written = (query.state, query.detail, query.updated_at)
                try:
                    await self.db.save_query(query)
                except DbUnavailable:
                    return
                # Retirée seulement si elle n'a pas changé pendant l'écriture.
                if (query.state, query.detail, query.updated_at) == written:
                    self.dirty.pop(query_id, None)

    def _trim_recent(self, keep: int = 200) -> None:
        while len(self.recent) > keep:
            self.recent.pop(next(iter(self.recent)))

    async def _clock(self) -> None:
        while True:
            try:
                now = utcnow()
                self.apply(self.book.tick(now))
            except Exception:
                log.exception("erreur dans la boucle d'horloge")
            await asyncio.sleep(CLOCK_PERIOD_S)

    async def _db_loop(self) -> None:
        while True:
            try:
                await self.ensure_resumed()
                await self.flush()
            except DbUnavailable:
                pass  # déjà journalisé par store.py ; nouvel essai au prochain tour
            except Exception:
                log.exception("erreur dans la boucle de la base")
            await asyncio.sleep(DB_LOOP_PERIOD_S)
