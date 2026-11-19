"""Cœur du service : relie le broker MQTT, la base, les interrogations et le flux SSE.

Tout le travail se fait dans la boucle asyncio d'uvicorn (un seul fil), ce qui
évite les verrous : le fil réseau de paho ne fait que remettre chaque message
à la boucle (`loop.call_soon_threadsafe`).

Tâches de fond :

- `_clock` (chaque seconde, sans toucher à la base) : expirations et nouvelles
  tentatives des interrogations, changements d'état des nœuds (`en_retard`,
  `perdu` faute de message) ;
- `_db_loop` (toutes les 2 s) : reprise des demandes actives au démarrage,
  rafraîchissement de la fiche des nœuds depuis la base, écriture des
  demandes modifiées qui n'ont pas encore pu être enregistrées.

Base indisponible : les demandes continuent d'évoluer en mémoire ; leurs
changements restent dans `self.dirty` et sont écrits dès le retour de la base.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import paho.mqtt.client as paho

from iotcommon import mqtt
from iotcommon.constants import MQTT_QOS, NODES, TOPIC_COUNTERS, TOPIC_REJECTS, TOPIC_Z2M_BRIDGE_LOGGING

from . import messages
from .events import Broadcaster, Subscriber
from .nodes import NodeRecord, apply_measure, default_record, node_view, record_from_row
from .queries import SENT, Effects, Publish, Query, QueryBook
from .store import Database, DbUnavailable

log = logging.getLogger("api")

MQTT_USER = "api"
SUBSCRIPTIONS = (
    "iot/#",  # mesures normalisées, rejets, compteurs
    "application/+/device/+/event/txack",  # LoRaWAN : message descendant émis
    TOPIC_Z2M_BRIDGE_LOGGING,  # Zigbee : échecs de lecture
    "zigbee2mqtt/+/availability",  # Zigbee : nœud en ligne ou arrêté (retenu)
    "thread/+/erreur",  # Thread : échec d'une lecture demandée
)
CLOCK_PERIOD_S = 1.0
DB_LOOP_PERIOD_S = 2.0
NODES_REFRESH_S = 10.0


class UnknownNode(Exception):
    """Nœud absent du contrat et de la base."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Platform:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or Database()
        self.book = QueryBook()
        self.events = Broadcaster()
        self.client: paho.Client | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        # Fiches des nœuds (base + mesures reçues), pour le flux SSE.
        self.nodes: dict[str, NodeRecord] = {name: default_record(name) for name in NODES}  # type: ignore[misc]
        self.node_states: dict[str, tuple[str, str]] = {}  # nœud -> (état, rôle) déjà diffusés
        self.zigbee_online: dict[str, bool] = {}  # disponibilité annoncée par le coordinateur
        self.counters: dict[str, Any] | None = None  # derniers compteurs reçus sur iot/compteurs
        self.dirty: dict[str, Query] = {}  # demandes modifiées pas encore écrites en base
        self.recent: dict[str, Query] = {}  # demandes modifiées récemment (lecture la plus fraîche)
        self.resumed = False
        self._resume_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()
        self._last_nodes_refresh = 0.0

    # =============================================================== cycle de vie

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.client = mqtt.make_client(MQTT_USER, subscriptions=SUBSCRIPTIONS, on_message=self._from_paho)
        mqtt.start(self.client)
        self.node_states = {name: _state_role(node_view(rec, utcnow())) for name, rec in self.nodes.items()}
        self._tasks = [asyncio.create_task(self._clock()), asyncio.create_task(self._db_loop())]
        log.info("API démarrée, abonnements : %s", ", ".join(SUBSCRIPTIONS))

    def begin_shutdown(self) -> None:
        """Premier temps de l'arrêt (dès SIGTERM) : ferme les flux SSE pour ne pas retarder uvicorn."""
        self.events.close_all()

    async def stop(self) -> None:
        self.events.close_all()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.flush()  # dernière chance d'écrire les demandes modifiées
        if self.client is not None:
            await asyncio.to_thread(mqtt.stop, self.client, MQTT_USER)
        await self.db.close()
        log.info("API arrêtée")

    @property
    def mqtt_connected(self) -> bool:
        return self.client is not None and self.client.is_connected()

    # =============================================================== MQTT

    def _from_paho(self, topic: str, payload: bytes) -> None:
        """Fil réseau de paho : remet le message à la boucle asyncio, rien d'autre."""
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.handle_message, topic, bytes(payload))

    def handle_message(self, topic: str, payload: bytes) -> None:
        """Aiguillage d'un message reçu (dans la boucle asyncio)."""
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
                self.events.publish("counters", counters)
        elif topic == TOPIC_REJECTS:
            reject = messages.reject_from_message(payload)
            if reject is not None:
                self.events.publish("reject", reject)
        elif topic.startswith("iot/") and topic.endswith("/mesure"):
            measure = messages.measure_from_message(topic, payload)
            if measure is None:
                log.warning("mesure normalisée non conforme ignorée sur %s", topic)
                return
            self.nodes[measure.node] = apply_measure(self.nodes.get(measure.node), measure.data, measure.received_at)
            self.events.publish("measure", measure.data)
            self.apply(self.book.on_measure(measure.node, measure.network, measure.received_at, measure.query_token, now))
            self.check_node_states(now)
        elif topic.endswith("/event/txack"):
            queue_item_id = messages.txack_queue_item(topic, payload)
            if queue_item_id is not None:
                self.apply(self.book.on_txack(queue_item_id, now))
        elif topic.startswith("zigbee2mqtt/") and topic.endswith("/availability"):
            availability = messages.zigbee_availability(topic, payload)
            if availability is not None:
                self.zigbee_online[availability[0]] = availability[1]
        elif topic == TOPIC_Z2M_BRIDGE_LOGGING:
            node = messages.zigbee_failed_node(payload)
            if node is not None:
                offline = self.zigbee_online.get(node) is False
                self.apply(self.book.on_zigbee_failure(node, now, offline=offline))
        elif topic.startswith("thread/") and topic.endswith("/erreur"):
            error = messages.thread_error(topic, payload)
            if error is not None:
                self.apply(self.book.on_thread_error(error[0], error[1], error[2], now))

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

    # =============================================================== interrogations

    def apply(self, effects: Effects) -> None:
        """Applique les effets de la machine à états : publications, enregistrement, diffusion."""
        for command in effects.publishes:
            self.publish(command)
        for query in effects.changed:
            log.info("interrogation %s de %s (%s) : %s, %s", query.id, query.node, query.network, query.state, query.detail)
            self.dirty[query.id] = query
            self.recent[query.id] = query
            self.events.publish("query", query.to_dict())
        if effects.changed:
            self._trim_recent()
            # Écriture en tâche de fond ; on garde une référence à la tâche (sinon
            # elle pourrait être détruite avant la fin, voir la doc d'asyncio).
            task = asyncio.get_running_loop().create_task(self.flush())
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def request_query(self, node: str) -> tuple[dict[str, Any], bool]:
        """`POST /api/nodes/{node}/query` : renvoie (demande, créée ?).

        Lève `UnknownNode` (404) ou `DbUnavailable` (503).
        """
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
            await self.db.save_query(query)  # état « envoyee »
        except DbUnavailable:
            # Demande abandonnée (503) : elle ne doit réapparaître nulle part,
            # même si une mesure l'a fait évoluer pendant l'attente.
            self.book.discard(query)
            self.dirty.pop(query.id, None)
            self.recent.pop(query.id, None)
            raise
        log.info("interrogation %s de %s (%s) créée, jeton %d", query.id, node, network, query.token)
        if query.state == SENT:
            self.events.publish("query", query.to_dict())
        # Sans effet si la demande a déjà réussi ou expiré pendant l'enregistrement.
        self.apply(self.book.start(query, meta, utcnow(), broker_connected=self.mqtt_connected))
        await self.flush()  # « en_attente » écrit tout de suite si la base répond
        return query.to_dict(), True

    def memory_query(self, query_id: str) -> Query | None:
        """Version en mémoire d'une demande active ou modifiée récemment (plus fraîche que la base)."""
        for query in self.book.active.values():
            if query.id == query_id:
                return query
        return self.recent.get(query_id)

    async def ensure_resumed(self) -> None:
        """Reprend une fois, au démarrage, les demandes restées actives en base.

        Lève `DbUnavailable` tant que la base n'est pas joignable.
        """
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
        """Écrit en base les demandes modifiées. Base absente : elles attendent le prochain essai."""
        async with self._flush_lock:
            while self.dirty:
                query_id, query = next(iter(self.dirty.items()))
                written = (query.state, query.detail, query.updated_at)  # valeurs envoyées à la base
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

    # =============================================================== nœuds

    def node_views(self, now: datetime) -> list[dict[str, Any]]:
        return [node_view(rec, now) for rec in self.nodes.values()]

    def check_node_states(self, now: datetime) -> None:
        """Diffuse un événement `node` pour chaque nœud dont l'état (ou le rôle Thread) a changé."""
        for name, record in self.nodes.items():
            view = node_view(record, now)
            current = _state_role(view)
            previous = self.node_states.get(name)
            if previous != current:
                if previous is not None:
                    log.info("nœud %s : %s (%s) -> %s (%s)", name, previous[0], previous[1], current[0], current[1])
                self.node_states[name] = current
                self.events.publish("node", view)

    async def refresh_nodes(self) -> None:
        """Recharge les fiches depuis la base (identifiants natifs, méta, nœuds inconnus du contrat)."""
        rows = await self.db.nodes()
        for row in rows:
            fresh = record_from_row(row)
            current = self.nodes.get(fresh.node)
            if current is None or current.last_seen is None or (
                fresh.last_seen is not None and fresh.last_seen >= current.last_seen
            ):
                self.nodes[fresh.node] = fresh
            else:  # la mesure reçue par MQTT est plus récente : on ne garde de la base que l'identité
                current.native_id = fresh.native_id or current.native_id
                current.meta = fresh.meta
        self._last_nodes_refresh = time.monotonic()

    def subscribe(self) -> Subscriber | None:
        """Nouvel abonné SSE ; il reçoit d'abord l'état courant des nœuds et les compteurs."""
        sub = self.events.subscribe()
        if sub is None:
            return None
        now = utcnow()
        for view in self.node_views(now):
            self.events.send_to(sub, "node", view)
        if self.counters is not None:
            # Compteurs de la section 5 seulement (sans `nodes`, contrat section 7).
            self.events.send_to(sub, "counters", self.counters)
        return sub

    # =============================================================== tâches de fond

    async def _clock(self) -> None:
        while True:
            try:
                now = utcnow()
                self.apply(self.book.tick(now))
                self.check_node_states(now)
            except Exception:
                log.exception("erreur dans la boucle d'horloge")
            await asyncio.sleep(CLOCK_PERIOD_S)

    async def _db_loop(self) -> None:
        while True:
            try:
                await self.ensure_resumed()
                if time.monotonic() - self._last_nodes_refresh >= NODES_REFRESH_S:
                    await self.refresh_nodes()
                    self.check_node_states(utcnow())
                await self.flush()
            except DbUnavailable:
                pass  # déjà journalisé par store.py ; nouvel essai au prochain tour
            except Exception:
                log.exception("erreur dans la boucle de la base")
            await asyncio.sleep(DB_LOOP_PERIOD_S)


def _state_role(view: dict[str, Any]) -> tuple[str, str]:
    return view["state"], view["role"]
