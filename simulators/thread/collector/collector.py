"""Collecteur Thread : lit les nœuds en CoAP sur IPv6 (via wpan0 de la passerelle) et publie sur MQTT."""

from __future__ import annotations

import asyncio
import json
import logging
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
)
from iotcommon.logs import setup_logging

from logic import (
    THREAD_NODES,
    SeenMeasures,
    build_measure,
    is_fresh,
    parse_get,
    parse_payload,
    read_directory,
    topic_measure,
)

USER = "thread-collector"
POLL_PERIOD_S = PERIODS_S["thread"]  # 5 s
# Un terminal endormi ne répond qu'à son prochain réveil (3 s au plus).
POLL_TIMEOUT_S = 6.0
# L'API abandonne une interrogation au bout de 10 s : on répond avant.
QUERY_BUDGET_S = QUERY_TIMEOUTS_S["thread"] - 2.0
DIRECTORY = Path("/var/lib/tp-thread/nodes")

log = setup_logging(USER)
# Retransmissions et accusés en double sont normaux avec un terminal endormi.
logging.getLogger("coap").setLevel(logging.WARNING)


class CoapFailure(Exception):
    """Réponse CoAP reçue mais inutilisable."""


def describe(exc: BaseException) -> str:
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
        self.entries: dict[str, dict] = {}
        self.locks = {name: asyncio.Lock() for name in THREAD_NODES}  # une lecture à la fois par nœud
        self.seen = {name: SeenMeasures() for name in THREAD_NODES}
        self.tasks: set[asyncio.Task] = set()
        self.next_poll: dict[str, float] = {name: 0.0 for name in THREAD_NODES}

    def publish(self, topic: str, message: dict) -> None:
        self.client.publish(topic, json.dumps(message, ensure_ascii=False), qos=MQTT_QOS)

    def refresh_directory(self) -> list[str]:
        """Relit l'annuaire ; renvoie les nœuds présents (fiche récente)."""
        entries = read_directory(DIRECTORY)
        self.entries.update(entries)
        return [name for name, e in sorted(entries.items()) if is_fresh(e)]

    async def coap_get(self, entry: dict, timeout: float) -> tuple[dict, float]:
        """GET confirmable sur coap://[ML-EID]/sensor ; renvoie (valeurs, RTT en ms)."""
        # ML-EID : adresse stable du nœud, contrairement au RLOC qui change avec son parent ou son rôle.
        uri = f"coap://[{entry['mleid']}]/{THREAD_COAP_RESOURCE}"
        # Reliable : message confirmable (CON), retransmis jusqu'à l'accusé de réception.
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

    def publish_measure(self, name: str, values: dict, rtt_ms: float, token: int | None) -> None:
        self.seen[name].add(values)
        self.publish(topic_measure(name), build_measure(self.entries[name], values, rtt_ms, token))

    async def poll(self, name: str) -> None:
        loop = asyncio.get_running_loop()
        self.next_poll[name] = loop.time() + POLL_PERIOD_S
        async with self.locks[name]:
            try:
                values, rtt_ms = await self.coap_get(self.entries[name], POLL_TIMEOUT_S)
            except Exception:  # nœud injoignable : nouvel essai à la période suivante
                return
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
                # Mesure déjà publiée : le nœud en prépare une nouvelle après chaque lecture, on relit.
                await asyncio.sleep(0.3)
        except Exception as exc:
            self.fail(name, token, describe(exc))
            return
        finally:
            lock.release()
        self.publish_measure(name, values, rtt_ms, token)
        log.info("%s : interrogation %d réussie en %.1f s (RTT CoAP %.0f ms, n=%s)",
                 name, token, loop.time() - started, rtt_ms, values["n"])

    def fail(self, name: str, token: int, error: str) -> None:
        log.warning("%s : interrogation %d en échec : %s", name, token, error)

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

    async def run(self, stop: asyncio.Event) -> int:
        """Boucle cadencée à la seconde : chaque nœud présent est lu toutes les 5 s."""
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
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
        return 0


async def main() -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    context = await aiocoap.Context.create_client_context()
    collector: Collector | None = None

    def on_message(topic: str, payload: bytes) -> None:  # fil de paho → boucle asyncio
        loop.call_soon_threadsafe(collector.on_get, topic, payload)

    client = mqtt.make_client(USER, subscriptions=["thread/+/get"], on_message=on_message)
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
