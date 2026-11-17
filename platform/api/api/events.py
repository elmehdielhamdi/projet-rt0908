"""Diffusion des événements aux clients du flux SSE (`/api/stream`).

Chaque client abonné possède sa propre file bornée. Diffuser un événement ne
fait que le déposer dans chaque file, sans jamais attendre : un client lent
ne peut donc pas bloquer les autres. Si la file d'un client est pleine (il ne
lit plus assez vite, ou il est parti sans que la connexion soit encore
fermée), il est désabonné et son flux se termine ; le navigateur
(`EventSource`) se reconnecte de lui-même et recharge l'état par l'API. La
mémoire utilisée est ainsi bornée : au plus `MAX_SUBSCRIBERS` × `QUEUE_SIZE`
événements en attente.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi.sse import ServerSentEvent

log = logging.getLogger("api")

MAX_SUBSCRIBERS = 100
QUEUE_SIZE = 256


def encode(data: Any) -> str:
    """JSON compact sur une seule ligne (les retours à la ligne des textes sont échappés)."""
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Subscriber:
    """Un client du flux : une file bornée d'événements déjà encodés."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[ServerSentEvent | None] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.closed = False

    def offer(self, event: ServerSentEvent) -> bool:
        """Dépose un événement sans attendre ; False si la file est pleine."""
        try:
            self.queue.put_nowait(event)
            return True
        except asyncio.QueueFull:
            return False

    def close(self) -> None:
        """Termine le flux : le générateur s'arrête au prochain élément lu."""
        self.closed = True
        try:
            self.queue.put_nowait(None)  # réveille le générateur s'il attend
        except asyncio.QueueFull:
            pass  # la file contient des éléments : le générateur verra `closed`


class Broadcaster:
    """Ensemble des abonnés au flux SSE. Utilisé uniquement depuis la boucle asyncio."""

    def __init__(self) -> None:
        self.subscribers: set[Subscriber] = set()
        self.shutting_down = False

    def subscribe(self) -> Subscriber | None:
        """Nouvel abonné, ou None si l'arrêt est en cours ou s'il y a trop d'abonnés."""
        if self.shutting_down or len(self.subscribers) >= MAX_SUBSCRIBERS:
            return None
        sub = Subscriber()
        self.subscribers.add(sub)
        log.info("flux SSE : client connecté (%d en tout)", len(self.subscribers))
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        if sub in self.subscribers:
            self.subscribers.discard(sub)
            log.info("flux SSE : client parti (%d restants)", len(self.subscribers))
        sub.closed = True

    @staticmethod
    def make_event(event: str, data: Any) -> ServerSentEvent:
        """Événement SSE dont la donnée est encodée une seule fois, en JSON."""
        return ServerSentEvent(event=event, raw_data=encode(data))

    def send_to(self, sub: Subscriber, event: str, data: Any) -> None:
        """Envoie un événement à un seul abonné (état initial à la connexion)."""
        if not sub.offer(self.make_event(event, data)):
            self._drop(sub)

    def publish(self, event: str, data: Any) -> None:
        """Diffuse un événement à tous les abonnés, sans jamais attendre."""
        if not self.subscribers:
            return
        sse = self.make_event(event, data)
        for sub in list(self.subscribers):
            if not sub.offer(sse):
                self._drop(sub)

    def close_all(self) -> None:
        """Arrêt du service : refuse les nouveaux clients et termine tous les flux."""
        self.shutting_down = True
        for sub in list(self.subscribers):
            sub.close()
        self.subscribers.clear()

    def _drop(self, sub: Subscriber) -> None:
        log.warning("flux SSE : client trop lent (file de %d événements pleine), déconnecté", QUEUE_SIZE)
        self.subscribers.discard(sub)
        sub.close()
