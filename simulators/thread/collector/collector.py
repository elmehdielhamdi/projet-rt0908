"""Collecteur Thread : lit les nœuds en CoAP sur IPv6 et publie sur MQTT.

Le collecteur tourne dans le conteneur de la passerelle (lancé et surveillé
par `gateway.py`, sous un utilisateur non privilégié distinct) : il voit
l'interface `wpan0` créée par ot-daemon et la route vers le préfixe maillage
local. Une lecture est donc un vrai `GET`
CoAP (aiocoap, UDP/IPv6, port 5683) envoyé à l'adresse stable (ML-EID) du
nœud, qui traverse la pile OpenThread de la passerelle puis la radio simulée.

- toutes les 5 s : lecture de chaque nœud présent (1 s après un échec), publication sur
  `thread/{nom}/mesure` ; liste des nœuds sur `thread/reseau/noeuds` (retenu) ;
- sur `thread/{nom}/get` : lecture immédiate confirmable, puis mesure avec
  `query_token`, ou `thread/{nom}/erreur` en cas d'échec.

Les adresses des nœuds viennent de l'annuaire que chaque nœud tient à jour
dans le volume partagé (lecture seule ici).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

import aiocoap
from iotcommon import mqtt
from iotcommon.constants import (
    MQTT_QOS,
    PERIODS_S,
    QUERY_TIMEOUTS_S,
    THREAD_COAP_RESOURCE,
    TOPIC_THREAD_NODES,
)
from iotcommon.logs import setup_logging

from logic import (
    THREAD_NODES,
    SeenMeasures,
    build_error,
    build_measure,
    nodes_list,
    parse_get,
    parse_payload,
    read_directory,
    topic_error,
    topic_measure,
)

USER = "thread-collector"
POLL_PERIOD_S = PERIODS_S["thread"]  # 5 s
# Délai d'une lecture périodique : un terminal endormi répond après son
# prochain réveil (3 s au plus), un nœud éveillé en quelques millisecondes.
POLL_TIMEOUT_S = 6.0
# Délai d'une interrogation : l'API l'expire après 10 s, on répond avant
# (attente d'une lecture périodique en cours comprise).
QUERY_BUDGET_S = QUERY_TIMEOUTS_S["thread"] - 2.0
DIRECTORY = Path(os.environ.get("THREAD_DIRECTORY", "/var/lib/tp-thread/nodes"))
# Après un échec (passerelle qui vient de redémarrer, nœud qui se rattache),
# on réessaie au bout d'1 s plutôt que d'attendre la période suivante : les
# nœuds retrouvent ainsi une mesure bien avant le seuil « perdu » (15 s).
RETRY_AFTER_FAILURE_S = 1.0
HEALTH_FILE = Path(os.environ.get("THREAD_COLLECTOR_HEALTH", "/tmp/tp-collector-health.json"))

log = setup_logging(USER)
# Les messages internes d'aiocoap (retransmissions, accusés en double d'un
# terminal endormi) sont normaux ici : on ne garde que ses avertissements.
logging.getLogger("coap").setLevel(logging.WARNING)


class CoapFailure(Exception):
    """Réponse CoAP reçue mais inutilisable (code d'erreur, charge malformée)."""


def describe(exc: BaseException) -> str:
    """Raison d'un échec, en français, pour les journaux et `thread/{nom}/erreur`."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, aiocoap.error.RequestTimedOut)):
        return "délai dépassé"
    if isinstance(exc, aiocoap.error.NetworkError):
        return f"erreur réseau ({exc})"
    if isinstance(exc, CoapFailure):
        return str(exc)
    return f"{type(exc).__name__} : {exc}"


class Collector:
    def __init__(self, context: aiocoap.Context, client):
        self.context = context
        self.client = client
        self.entries: dict[str, dict] = {}  # dernière fiche connue de chaque nœud
        self.locks = {name: asyncio.Lock() for name in THREAD_NODES}  # une lecture à la fois par nœud
        self.seen = {name: SeenMeasures() for name in THREAD_NODES}
        self.reachable: dict[str, bool | None] = {name: None for name in THREAD_NODES}
        self.nodes_payload: str | None = None
        self.tasks: set[asyncio.Task] = set()
        self.next_poll: dict[str, float] = {name: 0.0 for name in THREAD_NODES}
        self.last_read_at: float | None = None  # dernière lecture CoAP réussie (horloge murale)

    # ------------------------------------------------------------ MQTT

    def publish(self, topic: str, message, retain: bool = False) -> None:
        payload = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
        self.client.publish(topic, payload, qos=MQTT_QOS, retain=retain)

    def publish_nodes(self) -> None:
        """Publie la liste retenue des nœuds (aussi appelé à chaque reconnexion)."""
        if self.nodes_payload is not None:
            self.publish(TOPIC_THREAD_NODES, self.nodes_payload, retain=True)

    def refresh_directory(self) -> list[str]:
        """Relit l'annuaire ; republie la liste des nœuds si elle a changé."""
        entries = read_directory(DIRECTORY)
        self.entries.update(entries)
        present = nodes_list(entries)
        payload = json.dumps(present, ensure_ascii=False)
        if payload != self.nodes_payload:
            summary = ", ".join(f"{n['name']}={n['role']}" for n in present) or "aucun"
            log.info("nœuds Thread présents : %s", summary)
            self.nodes_payload = payload
            self.publish_nodes()
        return [n["name"] for n in present]

    # ------------------------------------------------------------ CoAP

    async def coap_get(self, entry: dict, timeout: float) -> tuple[dict, float]:
        """GET confirmable sur coap://[ML-EID]/sensor ; renvoie (valeurs, RTT en ms)."""
        uri = f"coap://[{entry['mleid']}]/{THREAD_COAP_RESOURCE}"
        # transport_tuning=Reliable : message confirmable (CON), retransmis
        # selon le RFC 7252 tant que l'accusé de réception n'est pas arrivé.
        message = aiocoap.Message(code=aiocoap.GET, uri=uri, transport_tuning=aiocoap.Reliable)
        request = self.context.request(message)
        start = time.monotonic()
        try:
            response = await asyncio.wait_for(request.response, timeout)
        finally:
            if not request.response.done():
                request.response.cancel()  # arrête les retransmissions
        rtt_ms = (time.monotonic() - start) * 1000
        if not response.code.is_successful():
            raise CoapFailure(f"réponse CoAP {response.code}")
        try:
            return parse_payload(response.payload), rtt_ms
        except ValueError as exc:
            raise CoapFailure(f"charge CoAP invalide ({exc})") from exc

    def mark(self, name: str, ok: bool, reason: str = "") -> None:
        """Journalise seulement les changements de joignabilité d'un nœud."""
        if ok:
            self.last_read_at = time.time()
        if self.reachable[name] != ok:
            if ok:
                log.info("%s joignable en CoAP (%s)", name, self.entries[name]["mleid"])
            else:
                log.warning("%s : pas de réponse CoAP (%s)", name, reason)
        self.reachable[name] = ok

    def publish_measure(self, name: str, values: dict, rtt_ms: float, token: int | None) -> None:
        self.seen[name].add(values)
        self.publish(topic_measure(name), build_measure(self.entries[name], values, rtt_ms, token))

    # ------------------------------------------------------------ lectures

    async def poll(self, name: str) -> None:
        """Lecture périodique d'un nœud."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with self.locks[name]:
            try:
                values, rtt_ms = await self.coap_get(self.entries[name], POLL_TIMEOUT_S)
            except Exception as exc:  # nœud injoignable : nouvel essai dans 1 s
                self.mark(name, False, describe(exc))
                self.next_poll[name] = loop.time() + RETRY_AFTER_FAILURE_S
                return
        self.next_poll[name] = started + POLL_PERIOD_S
        self.mark(name, True)
        if values in self.seen[name]:
            return  # déjà publiée (par une interrogation)
        self.publish_measure(name, values, rtt_ms, None)
        log.debug("%s : mesure n=%s lue en %.0f ms", name, values["n"], rtt_ms)

    async def query(self, name: str, token: int) -> None:
        """Interrogation demandée par l'API : GET confirmable immédiat."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + QUERY_BUDGET_S
        entry = self.entries.get(name) or read_directory(DIRECTORY).get(name)
        if not entry or not entry.get("mleid"):
            self.fail(name, token, "adresse du nœud inconnue (jamais vu sur le réseau)")
            return
        self.entries[name] = entry
        log.info("%s : interrogation %d, GET CoAP vers %s", name, token, entry["mleid"])
        lock = self.locks[name]
        try:
            # Une lecture périodique peut être en cours : on attend sa fin.
            await asyncio.wait_for(lock.acquire(), deadline - loop.time())
        except asyncio.TimeoutError:
            self.fail(name, token, "délai dépassé")
            return
        try:
            while True:
                values, rtt_ms = await self.coap_get(entry, max(deadline - loop.time(), 0.1))
                if values not in self.seen[name]:
                    break
                # Cas rare : même mesure qu'une lecture déjà publiée ; le nœud en
                # prépare une nouvelle après chaque lecture, on relit.
                await asyncio.sleep(0.3)
        except Exception as exc:
            self.mark(name, False, describe(exc))
            self.fail(name, token, describe(exc))
            return
        finally:
            lock.release()
        self.mark(name, True)
        self.publish_measure(name, values, rtt_ms, token)
        log.info("%s : interrogation %d réussie en %.1f s (RTT CoAP %.0f ms, n=%s)",
                 name, token, loop.time() - started, rtt_ms, values["n"])

    def fail(self, name: str, token: int, error: str) -> None:
        log.warning("%s : interrogation %d en échec : %s", name, token, error)
        self.publish(topic_error(name), build_error(name, token, error))

    def on_get(self, topic: str, payload: bytes) -> None:
        """Demande reçue sur `thread/{nom}/get` (appelée dans la boucle asyncio)."""
        try:
            name, token = parse_get(topic, payload)
        except ValueError as exc:
            log.warning("demande ignorée sur %s : %s", topic, exc)
            return
        if name not in THREAD_NODES:
            log.warning("demande ignorée : %s n'est pas un nœud Thread", name)
            return
        self.spawn(self.query(name, token))

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    # ------------------------------------------------------------ boucle

    def write_health(self) -> None:
        """État lu par le contrôle de santé du conteneur (`simctl health`)."""
        health = {
            "updated_at": time.time(),
            "mqtt_connected": self.client.is_connected(),
            "last_read_at": self.last_read_at,
        }
        tmp = HEALTH_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(health))
        os.replace(tmp, HEALTH_FILE)

    async def run(self, stop: asyncio.Event) -> int:
        """Boucle principale, cadencée à la seconde : chaque nœud présent est
        lu quand son heure est venue (5 s après la lecture précédente réussie,
        1 s après un échec), au plus une lecture à la fois par nœud."""
        loop = asyncio.get_running_loop()
        last_directory = 0.0
        present: list[str] = []
        while not stop.is_set():
            now = loop.time()
            if now - last_directory >= 1.0:
                present = self.refresh_directory()
                last_directory = now
            for name in present:
                if now >= self.next_poll[name] and not self.locks[name].locked():
                    self.spawn(self.poll(name))
            self.write_health()
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
        return 0


def watch_stdin(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Arrêt demandé par le superviseur (gateway.py) : il ferme notre entrée
    standard. Cela marche aussi si le superviseur disparaît brutalement."""
    if sys.stdin is None or sys.stdin.isatty():
        return
    fd = sys.stdin.fileno()

    def on_readable() -> None:
        if not os.read(fd, 1024):  # fin de fichier : tube fermé
            loop.remove_reader(fd)
            log.info("arrêt demandé par la passerelle")
            stop.set()

    loop.add_reader(fd, on_readable)


async def main() -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    watch_stdin(loop, stop)

    context = await aiocoap.Context.create_client_context()
    collector: Collector | None = None
    HEALTH_FILE.unlink(missing_ok=True)  # pas d'état d'une exécution précédente

    def on_message(topic: str, payload: bytes) -> None:  # fil de paho → boucle asyncio
        loop.call_soon_threadsafe(collector.on_get, topic, payload)

    def on_ready(_client) -> None:
        loop.call_soon_threadsafe(collector.publish_nodes)

    client = mqtt.make_client(USER, subscriptions=["thread/+/get"], on_message=on_message, on_ready=on_ready)
    collector = Collector(context, client)
    mqtt.start(client)
    log.info("collecteur démarré : lecture CoAP de %s toutes les %d s", ", ".join(THREAD_NODES), POLL_PERIOD_S)

    code = await collector.run(stop)

    log.info("arrêt du collecteur")
    for task in list(collector.tasks):
        task.cancel()
    await asyncio.gather(*collector.tasks, return_exceptions=True)
    await context.shutdown()
    mqtt.stop(client, USER)
    log.info("arrêt propre")
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
