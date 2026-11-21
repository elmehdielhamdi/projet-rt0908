"""Cœur de l'ingestion : paho remplit une file, un seul fil la vide et lui seul touche à la base."""

from __future__ import annotations

import json
import logging
import queue
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar

import paho.mqtt.client as paho
import psycopg

from iotcommon import db
from iotcommon.constants import MQTT_QOS, TOPIC_COUNTERS, topic_measure

from .adapters import ZIGBEE, Directory, Ignored, Measure, Reject, iso_utc, normalize
from .healthcheck import HEALTH_FILE
from .store import read_counters, store_directory, store_measure, store_reject

log = logging.getLogger("ingest")

T = TypeVar("T")

HEARTBEAT_S = 5.0  # période du contrôle de la base et du fichier de santé
COUNTERS_MIN_INTERVAL_S = 1.0  # au plus une publication des compteurs par seconde
DB_RETRY_MAX_S = 30.0


@dataclass(frozen=True)
class Incoming:
    topic: str
    payload: bytes
    received_at: datetime


class IngestService:
    def __init__(self) -> None:
        self.queue: queue.Queue[Incoming] = queue.Queue()
        self.client: paho.Client | None = None
        self.conn: psycopg.Connection | None = None  # utilisée seulement par le fil de traitement
        self.zigbee_devices: dict[str, tuple[str | None, dict[str, Any]]] = {}
        self.counters_dirty = True  # vrai au démarrage : publication initiale des compteurs
        self.last_counters_publish = 0.0
        self.last_heartbeat = 0.0

    def on_connected(self, _client: paho.Client) -> None:
        self.counters_dirty = True  # republie les compteurs retenus

    def on_mqtt_message(self, topic: str, payload: bytes) -> None:
        """Fil de paho : dépose seulement le message dans la file."""
        now = datetime.now(timezone.utc)
        received_at = now.replace(microsecond=now.microsecond // 1000 * 1000)  # milliseconde, comme le message publié
        self.queue.put(Incoming(topic, bytes(payload), received_at))

    def run(self) -> None:
        log.info("fil de traitement démarré")
        while True:
            try:
                item = self.queue.get(timeout=0.5)
            except queue.Empty:
                item = None
            if item is not None:
                self.process(item)
            self.publish_counters_if_due()
            self.heartbeat_if_due()

    def process(self, item: Incoming) -> None:
        """Traite un message ; ne lève jamais d'erreur."""
        try:
            outcome = normalize(item.topic, item.payload, item.received_at, self.zigbee_devices)
            self.apply(outcome)
        except Exception:
            log.exception("erreur imprévue sur un message de %s, message écarté", item.topic)

    def apply(self, outcome: Measure | Reject | Directory | Ignored) -> None:
        """Applique la décision de `normalize()` : base, publication, journal."""
        if isinstance(outcome, Ignored):
            log.debug("message ignoré : %s", outcome.reason)

        elif isinstance(outcome, Measure):
            is_new = self.with_db(lambda conn: store_measure(conn, outcome))
            self.counters_dirty = True
            if is_new:
                self.publish(topic_measure(outcome.network, outcome.node), outcome.to_message())
                v = outcome.values
                log.info(
                    "mesure acceptée : %s (%s) msg_id=%r T=%.2f H=%.1f P=%.1f B=%.0f",
                    outcome.node, outcome.network, outcome.msg_id,
                    v["temperature"], v["humidity"], v["pressure"], v["battery"],
                )
            else:
                log.info("doublon écarté : %s msg_id=%r déjà stocké", outcome.node, outcome.msg_id)

        elif isinstance(outcome, Reject):
            self.with_db(lambda conn: store_reject(conn, outcome))
            self.counters_dirty = True
            log.warning(
                "message rejeté (%s) : nœud %s, réseau %s, détails %s",
                outcome.reason, outcome.node or "inconnu", outcome.network,
                json.dumps(outcome.details, ensure_ascii=False),
            )

        elif isinstance(outcome, Directory):
            if outcome.network == ZIGBEE:
                self.zigbee_devices = dict(outcome.entries)
            updated = self.with_db(lambda conn: store_directory(conn, outcome))
            log.info(
                "identifiants natifs %s reçus : %d nœuds annoncés, %d déjà en base mis à jour",
                outcome.network, len(outcome.entries), updated,
            )

    def with_db(self, action: Callable[[psycopg.Connection], T]) -> T:
        """Exécute `action(conn)` ; si la base est injoignable, réessaie sans fin."""
        delay = 1.0
        while True:
            try:
                if self.conn is None or self.conn.closed:
                    self.conn = db.connect(autocommit=True)  # réessaie seul tant que la base est absente
                    db.apply_schema(self.conn)  # idempotent ; recrée les tables si la base a été vidée
                return action(self.conn)
            except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                log.warning("base de données indisponible (%s), nouvel essai dans %.0f s", type(exc).__name__, delay)
                self._close_db()
                time.sleep(delay + random.uniform(0, 1))
                delay = min(delay * 2, DB_RETRY_MAX_S)

    def _close_db(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def publish(self, topic: str, message: dict[str, Any], retain: bool = False) -> None:
        """Publie en QoS 1. Broker absent : paho garde le message et l'envoie à la reconnexion."""
        assert self.client is not None
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        info = self.client.publish(topic, payload, qos=MQTT_QOS, retain=retain)
        if info.rc not in (paho.MQTT_ERR_SUCCESS, paho.MQTT_ERR_NO_CONN):
            log.warning("publication sur %s refusée par le client MQTT (code %s)", topic, info.rc)

    def publish_counters_if_due(self) -> None:
        """Publie les compteurs (retenus) s'ils ont changé, au plus une fois par seconde."""
        if not self.counters_dirty or time.monotonic() - self.last_counters_publish < COUNTERS_MIN_INTERVAL_S:
            return
        self.counters_dirty = False
        counters = self.with_db(read_counters)
        self.publish(TOPIC_COUNTERS, {**counters, "updated_at": iso_utc(datetime.now(timezone.utc))}, retain=True)
        self.last_counters_publish = time.monotonic()

    def heartbeat_if_due(self) -> None:
        """Vérifie la base (et s'y reconnecte) puis écrit le fichier de santé."""
        if time.monotonic() - self.last_heartbeat < HEARTBEAT_S:
            return
        self.with_db(lambda conn: conn.execute("SELECT 1"))
        state = {"time": time.time(), "db": True, "mqtt": bool(self.client and self.client.is_connected())}
        try:
            HEALTH_FILE.write_text(json.dumps(state), encoding="utf-8")
        except OSError:
            log.warning("impossible d'écrire le fichier de santé %s", HEALTH_FILE)
        self.last_heartbeat = time.monotonic()
