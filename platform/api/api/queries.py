"""Machine à états des interrogations (module pur) : envoyee -> en_attente -> reussie ou expiree."""

from __future__ import annotations

import base64
import random
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from iotcommon.constants import (
    LORAWAN_CMD_READ_NOW,
    LORAWAN_FPORT_QUERY_DOWN,
    QUERY_TIMEOUTS_S,
)

SENT, WAITING, SUCCEEDED, EXPIRED = "envoyee", "en_attente", "reussie", "expiree"
ACTIVE_STATES = (SENT, WAITING)

# Zigbee : la lecture est republiée toutes les 5 s tant que la demande attend.
ZIGBEE_RETRY_S = 5.0
ZIGBEE_GET_PAYLOAD = {"temperature": "", "humidity": "", "pressure": "", "battery": ""}

# Identifiants recopiés dans un topic : aucun « / », « + » ni « # » possible.
APP_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
DEV_EUI_RE = re.compile(r"[0-9a-f]{16}")

# Textes du champ `detail`, affichés tels quels par le tableau de bord.
DETAIL_SENT = "Commande en cours de publication"
DETAIL_WAITING = {
    "lorawan": "En file dans ChirpStack, partira après le prochain message montant du nœud (classe A)",
    "zigbee": "Lecture des attributs demandée au coordinateur Zigbee, réponse attendue",
    "thread": "Requête GET CoAP demandée au collecteur Thread, réponse attendue",
}
DETAIL_TXACK = "Message descendant émis par une passerelle après le dernier message montant, réponse du nœud attendue"
DETAIL_NO_LORAWAN_IDS = (
    "Nœud jamais vu : identifiants LoRaWAN (application, DevEUI) inconnus, "
    "commande impossible à envoyer ; la demande expirera au bout du délai"
)
DETAIL_UNKNOWN_NETWORK = "Réseau sans commande d'interrogation connue ; la demande expirera au bout du délai"
DETAIL_BROKER_DOWN = " (broker injoignable : commande gardée par le client MQTT jusqu'à la reconnexion)"
DETAIL_RESUMED = "Suivi repris après un redémarrage de l'API, réponse attendue"


def detail_success(duration_ms: int) -> str:
    """« Réponse en 0,4 s » : virgule décimale à la française."""
    return f"Réponse en {duration_ms / 1000:.1f} s".replace(".", ",")


def detail_expired(timeout_s: int) -> str:
    return f"Aucune réponse avant le délai de {timeout_s} s"


def detail_zigbee_asleep(attempt: int) -> str:
    return f"Nœud endormi, nouvelle tentative (lecture n° {attempt} échouée)"


@dataclass
class Query:
    """Demande d'interrogation ; les champs après `duration_ms` restent en mémoire."""

    id: str
    node: str
    network: str
    token: int
    state: str
    detail: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    duration_ms: int | None = None
    last_command_at: datetime | None = None  # Zigbee : dernière publication de la lecture
    attempts: int = 0
    failed_attempt: int = 0  # Zigbee : numéro de la dernière lecture signalée en échec

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "node": self.node,
            "network": self.network,
            "state": self.state,
            "detail": self.detail,
            "created_at": iso_utc(self.created_at),
            "updated_at": iso_utc(self.updated_at),
            "expires_at": iso_utc(self.expires_at),
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Query":
        return cls(
            id=str(row["id"]),
            node=row["node"],
            network=row["network"],
            token=int(row["token"]),
            state=row["state"],
            detail=row["detail"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            expires_at=row["expires_at"],
            duration_ms=row["duration_ms"],
        )


@dataclass(frozen=True)
class Publish:
    """Message MQTT à publier (QoS 1), encodé en JSON."""

    topic: str
    payload: dict[str, Any]


@dataclass
class Effects:
    """Conséquences d'un événement : demandes modifiées et messages à publier."""

    changed: list[Query] = field(default_factory=list)
    publishes: list[Publish] = field(default_factory=list)

    def add(self, query: Query) -> None:
        if all(q is not query for q in self.changed):
            self.changed.append(query)


def lorawan_payload(token: int) -> str:
    """Message descendant d'interrogation : 0x01 puis le jeton uint16 gros-boutiste, en base64."""
    raw = bytes([LORAWAN_CMD_READ_NOW]) + token.to_bytes(2, "big")
    return base64.b64encode(raw).decode("ascii")


def build_command(query: Query, meta: dict[str, Any]) -> Publish | None:
    """Commande du réseau du nœud, ou None. LoRaWAN : identifiants pris dans `nodes.meta`."""
    if query.network == "lorawan":
        app_id, dev_eui = meta.get("application_id"), meta.get("dev_eui")
        if not (isinstance(app_id, str) and APP_ID_RE.fullmatch(app_id)):
            return None
        if not (isinstance(dev_eui, str) and DEV_EUI_RE.fullmatch(dev_eui)):
            return None
        # `id` revient dans `queueItemId` du txack : il relie l'émission à cette demande.
        return Publish(
            f"application/{app_id}/device/{dev_eui}/command/down",
            {
                "id": query.id,
                "devEui": dev_eui,
                "confirmed": False,
                "fPort": LORAWAN_FPORT_QUERY_DOWN,
                "data": lorawan_payload(query.token),
            },
        )
    if query.network == "zigbee":
        return Publish(f"zigbee2mqtt/{query.node}/get", dict(ZIGBEE_GET_PAYLOAD))
    if query.network == "thread":
        return Publish(f"thread/{query.node}/get", {"query_token": query.token})
    return None


class QueryBook:
    """Demandes actives, au plus une par nœud, avec leurs jetons."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self.active: dict[str, Query] = {}  # nœud -> demande active
        self.rng = rng or random.Random()

    def active_for(self, node: str) -> Query | None:
        return self.active.get(node)

    def new_token(self) -> int:
        """Jeton de 1 à 65535, unique parmi les demandes en cours."""
        used = {q.token for q in self.active.values()}
        if len(used) >= 65535:
            raise RuntimeError("plus aucun jeton libre")
        while True:
            token = self.rng.randint(1, 65535)
            if token not in used:
                return token

    def create(self, node: str, network: str, now: datetime) -> Query:
        """Crée la demande `envoyee` ; l'appelant l'enregistre en base puis appelle `start()`."""
        if node in self.active:
            raise ValueError(f"une demande est déjà active pour {node}")
        timeout = QUERY_TIMEOUTS_S.get(network, max(QUERY_TIMEOUTS_S.values()))
        query = Query(
            id=str(uuid.UUID(int=self.rng.getrandbits(128), version=4)),
            node=node,
            network=network,
            token=self.new_token(),
            state=SENT,
            detail=DETAIL_SENT,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(seconds=timeout),
        )
        self.active[node] = query
        return query

    def discard(self, query: Query) -> None:
        """Abandonne une demande qui n'a pas pu être enregistrée (base indisponible)."""
        if self.active.get(query.node) is query:
            del self.active[query.node]

    def start(self, query: Query, meta: dict[str, Any], now: datetime, broker_connected: bool = True) -> Effects:
        """Publie la commande (-> `en_attente`), sauf si la demande a fini pendant l'écriture en base."""
        effects = Effects()
        if query.state != SENT or self.active.get(query.node) is not query:
            return effects
        command = build_command(query, meta)
        if command is None:
            missing_ids = query.network == "lorawan"
            self._set(query, now, detail=DETAIL_NO_LORAWAN_IDS if missing_ids else DETAIL_UNKNOWN_NETWORK)
            effects.add(query)
            return effects
        effects.publishes.append(command)
        query.attempts = 1
        query.last_command_at = now
        detail = DETAIL_WAITING[query.network] + ("" if broker_connected else DETAIL_BROKER_DOWN)
        self._set(query, now, state=WAITING, detail=detail)
        effects.add(query)
        return effects

    def on_measure(
        self, node: str, network: str, received_at: datetime, query_token: int | None, now: datetime
    ) -> Effects:
        """Réussite si même jeton ; Zigbee n'a pas de jeton : première mesure après la demande."""
        effects = Effects()
        query = self.active.get(node)
        if query is None or query.network != network:
            return effects
        if network == "zigbee":
            answers = received_at > query.created_at
        else:
            answers = query_token is not None and query_token == query.token
        if answers:
            self._succeed(query, received_at, now)
            effects.add(query)
        return effects

    def on_txack(self, queue_item_id: str | None, now: datetime) -> Effects:
        """LoRaWAN : seul le txack de notre commande compte, pas un descendant MAC du même nœud."""
        effects = Effects()
        query = next((q for q in self.active.values() if queue_item_id and q.id == queue_item_id), None)
        if query is not None and query.network == "lorawan" and query.state == WAITING and query.detail != DETAIL_TXACK:
            self._set(query, now, detail=DETAIL_TXACK)
            effects.add(query)
        return effects

    def on_zigbee_failure(self, node: str, now: datetime) -> Effects:
        """Zigbee : une erreur arrive par attribut, donc `detail` change une fois par lecture."""
        effects = Effects()
        query = self.active.get(node)
        if query is None or query.network != "zigbee" or query.state != WAITING:
            return effects
        if query.failed_attempt != query.attempts:
            query.failed_attempt = query.attempts
            self._set(query, now, detail=detail_zigbee_asleep(query.attempts))
            effects.add(query)
        return effects

    def tick(self, now: datetime) -> Effects:
        """Appelé chaque seconde : expirations et nouvelles tentatives Zigbee."""
        effects = Effects()
        for query in list(self.active.values()):
            if now >= query.expires_at:
                self._expire(query, now)
                effects.add(query)
            elif (
                query.network == "zigbee"
                and query.state == WAITING
                and query.last_command_at is not None
                and (now - query.last_command_at).total_seconds() >= ZIGBEE_RETRY_S
            ):
                # Nouvelle lecture : ne modifie pas l'objet demande (rien à enregistrer).
                query.attempts += 1
                query.last_command_at = now
                command = build_command(query, {})
                if command is not None:
                    effects.publishes.append(command)
        return effects

    def resume(self, query: Query, now: datetime, answered_at: datetime | None = None) -> Effects:
        """Au démarrage, reprend une demande active en base (`answered_at` : réponse déjà stockée)."""
        effects = Effects()
        if not query.active:
            return effects
        if query.node in self.active or any(q.token == query.token for q in self.active.values()):
            # Doublon (impossible avec une seule instance) : on le clôt.
            self._expire(query, now)
            effects.add(query)
            return effects
        if answered_at is not None:
            self._succeed(query, answered_at, now)
            effects.add(query)
        elif now >= query.expires_at:
            self._expire(query, now)
            effects.add(query)
        else:
            self.active[query.node] = query
            if query.state == WAITING:
                self._set(query, now, detail=DETAIL_RESUMED)
                effects.add(query)
                if query.network == "zigbee":
                    # Date fictive de dernière lecture : le prochain tick la republie.
                    query.attempts = max(query.attempts, 1)
                    query.last_command_at = now - timedelta(seconds=ZIGBEE_RETRY_S)
        return effects

    def _set(self, query: Query, now: datetime, *, state: str | None = None, detail: str | None = None) -> None:
        if state is not None:
            query.state = state
        if detail is not None:
            query.detail = detail
        query.updated_at = now

    def _succeed(self, query: Query, received_at: datetime, now: datetime) -> None:
        # Durée mesurée jusqu'à la réception de la réponse par l'ingestion.
        duration_ms = max(0, round((received_at - query.created_at).total_seconds() * 1000))
        query.duration_ms = duration_ms
        self._set(query, now, state=SUCCEEDED, detail=detail_success(duration_ms))
        self._release(query)

    def _expire(self, query: Query, now: datetime) -> None:
        timeout = round((query.expires_at - query.created_at).total_seconds())
        self._set(query, now, state=EXPIRED, detail=detail_expired(timeout))
        self._release(query)

    def _release(self, query: Query) -> None:
        if self.active.get(query.node) is query:
            del self.active[query.node]


def iso_utc(moment: datetime) -> str:
    """Date UTC au format ISO 8601 à la milliseconde : 2026-11-16T14:02:11.123Z."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
