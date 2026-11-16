"""Cœur du service d'ingestion : file de messages et fil de traitement unique.

Les rappels du client MQTT (paho) s'exécutent dans le fil réseau de paho. Ils
se contentent de déposer chaque message dans une file. Un seul fil de
traitement vide cette file : il est le seul à posséder la connexion à la base,
ce qui évite tout partage de connexion entre fils.

Garanties en cas de panne :

- **Accusé de réception manuel** : le PUBACK n'est envoyé au broker qu'une fois
  la transaction validée en base. Si le service s'arrête avant, le broker
  (session persistante) renvoie le message à la reconnexion.
- **Base indisponible** : le fil de traitement garde le message en main et
  réessaie sans fin (délai croissant plafonné à 30 s). Rien n'est perdu ni
  écrit à moitié, grâce à la transaction unique de `store.py`.
- **Broker indisponible** : paho se reconnecte seul ; les publications QoS 1
  faites pendant la coupure sont gardées par paho et envoyées à la reconnexion.
  Les messages reçus sur une connexion précédente et pas encore traités sont
  laissés de côté : le broker les renverra (on ne peut plus les acquitter).
"""

from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar

import paho.mqtt.client as paho
import psycopg

from iotcommon import db
from iotcommon.constants import MQTT_QOS, TOPIC_COUNTERS, TOPIC_REJECTS, topic_measure

from .adapters import ZIGBEE, Directory, Ignored, Measure, Reject, iso_utc, normalize
from .healthcheck import HEALTH_FILE
from .store import read_counters, store_directory, store_measure, store_reject

log = logging.getLogger("ingest")

T = TypeVar("T")

HEARTBEAT_S = 5.0  # période du contrôle de la base et du fichier de santé
COUNTERS_MIN_INTERVAL_S = 1.0  # au plus une publication des compteurs par seconde
DB_RETRY_MAX_S = 30.0


class Stopping(Exception):
    """L'arrêt a été demandé pendant une attente : le message en cours n'est pas acquitté."""


@dataclass(frozen=True)
class Incoming:
    """Message reçu du broker, en attente de traitement."""

    topic: str
    payload: bytes
    mid: int
    qos: int
    generation: int  # numéro de la connexion MQTT qui l'a reçu
    received_at: datetime


class IngestService:
    def __init__(self) -> None:
        self.queue: queue.Queue[Incoming] = queue.Queue()
        self.stopping = threading.Event()
        self.client: paho.Client | None = None
        self.generation = 0  # incrémenté à chaque connexion au broker
        self.conn: psycopg.Connection | None = None  # utilisée seulement par le fil de traitement
        self.zigbee_devices: dict[str, tuple[str | None, dict[str, Any]]] = {}
        self.counters_dirty = True  # vrai au démarrage : publication initiale des compteurs
        self.last_counters_publish = 0.0
        self.last_heartbeat = 0.0

    # ------------------------------------------------ fil réseau de paho

    def on_connected(self, _client: paho.Client) -> None:
        """Appelé après chaque connexion réussie (abonnements déjà refaits par iotcommon)."""
        self.generation += 1
        self.counters_dirty = True  # republie les compteurs retenus

    def on_mqtt_message(self, _client: paho.Client, _userdata: Any, message: paho.MQTTMessage) -> None:
        """Dépose le message dans la file, sans aucun traitement ici."""
        now = datetime.now(timezone.utc)
        received_at = now.replace(microsecond=now.microsecond // 1000 * 1000)  # milliseconde, comme le message publié
        self.queue.put(Incoming(message.topic, bytes(message.payload), message.mid, message.qos, self.generation, received_at))

    # ------------------------------------------------ fil de traitement

    def run(self) -> None:
        """Boucle du fil de traitement, jusqu'à la demande d'arrêt."""
        log.info("fil de traitement démarré")
        while not self.stopping.is_set():
            try:
                item = self.queue.get(timeout=0.5)
            except queue.Empty:
                item = None
            try:
                if item is not None:
                    self.process(item)
                self.publish_counters_if_due()
                self.heartbeat_if_due()
            except Stopping:
                break
        self._close_db()
        log.info("fil de traitement arrêté")

    def process(self, item: Incoming) -> None:
        """Traite un message puis l'acquitte. Ne lève jamais d'erreur, sauf `Stopping`."""
        if item.qos > 0 and item.generation != self.generation:
            log.info("message de %s reçu avant une reconnexion : laissé au broker, qui le renverra", item.topic)
            return
        try:
            outcome = normalize(item.topic, item.payload, item.received_at, self.zigbee_devices)
            self.apply(outcome)
        except Stopping:
            raise  # pas d'accusé : le broker renverra le message
        except Exception:
            # Message qui provoque une erreur imprévue : on le journalise et on l'écarte
            # (acquitté) pour ne pas le recevoir en boucle.
            log.exception("erreur imprévue sur un message de %s, message écarté", item.topic)
        self.ack(item)

    def apply(self, outcome: Measure | Reject | Directory | Ignored) -> None:
        """Applique la décision de `normalize()` : base, puis publication, puis journal."""
        if isinstance(outcome, Ignored):
            log.debug("message ignoré : %s", outcome.reason)

        elif isinstance(outcome, Measure):
            is_new = self.with_db(lambda conn: store_measure(conn, outcome))
            self.counters_dirty = True
            if is_new:
                self.publish(topic_measure(outcome.network, outcome.node), outcome.to_message())
                v = outcome.values
                log.info(
                    "mesure acceptée : %s (%s) msg_id=%r T=%.2f H=%.1f P=%.1f B=%.0f%s",
                    outcome.node, outcome.network, outcome.msg_id,
                    v["temperature"], v["humidity"], v["pressure"], v["battery"],
                    f" {outcome.summary}" if outcome.summary else "",
                )
            else:
                log.info("doublon écarté : %s msg_id=%r déjà stocké", outcome.node, outcome.msg_id)

        elif isinstance(outcome, Reject):
            self.with_db(lambda conn: store_reject(conn, outcome))
            self.counters_dirty = True
            self.publish(TOPIC_REJECTS, outcome.to_message())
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

    def ack(self, item: Incoming) -> None:
        """Envoie l'accusé de réception au broker (QoS 1), si la connexion est la même."""
        if item.qos > 0 and item.generation == self.generation and self.client is not None:
            self.client.ack(item.mid, item.qos)

    # ------------------------------------------------ base de données

    def with_db(self, action: Callable[[psycopg.Connection], T]) -> T:
        """Exécute `action(conn)` ; si la base est injoignable, réessaie sans fin.

        Lève `Stopping` si l'arrêt est demandé pendant l'attente.
        """
        delay = 1.0
        while True:
            if self.stopping.is_set():
                raise Stopping
            try:
                if self.conn is None or self.conn.closed:
                    self.conn = db.connect(autocommit=True)  # réessaie seul tant que la base est absente
                    db.apply_schema(self.conn)  # idempotent ; recrée les tables si la base a été vidée
                return action(self.conn)
            except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                log.warning("base de données indisponible (%s), nouvel essai dans %.0f s", type(exc).__name__, delay)
                self._close_db()
                if self.stopping.wait(delay + random.uniform(0, 1)):
                    raise Stopping from None
                delay = min(delay * 2, DB_RETRY_MAX_S)

    def _close_db(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    # ------------------------------------------------ publications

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

    # ------------------------------------------------ santé

    def heartbeat_if_due(self) -> None:
        """Toutes les 5 s : vérifie la base (et s'y reconnecte) puis écrit le fichier de santé."""
        if time.monotonic() - self.last_heartbeat < HEARTBEAT_S:
            return
        self.with_db(lambda conn: conn.execute("SELECT 1"))
        state = {"time": time.time(), "db": True, "mqtt": bool(self.client and self.client.is_connected())}
        try:
            HEALTH_FILE.write_text(json.dumps(state), encoding="utf-8")
        except OSError:
            log.warning("impossible d'écrire le fichier de santé %s", HEALTH_FILE)
        self.last_heartbeat = time.monotonic()
