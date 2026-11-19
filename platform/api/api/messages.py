"""Lecture prudente des messages MQTT reçus par l'API (module pur).

Rien de ce qui arrive du broker n'est renvoyé tel quel au navigateur : chaque
message est décodé, contrôlé champ par champ, puis reconstruit avec les seuls
champs attendus (contrat, section 5). Le résultat sera ensuite encodé en JSON
pour le flux SSE. Un message non conforme est écarté (fonction -> None).

Même si l'ingestion a déjà validé les mesures, l'API ne lui fait pas
confiance aveuglément : n'importe quel client autorisé à écrire `iot/#`
pourrait publier, et le tableau de bord affiche ces valeurs.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from iotcommon.constants import MEASURE_FIELDS, NETWORKS
from iotcommon.validation import validate_measure

from .nodes import clean_link, is_node_name
from .queries import iso_utc

MAX_PAYLOAD = 64 * 1024
MAX_TEXT = 200
REJECT_REASONS = ("hors_plage", "invalide", "rejeu")
COUNTER_NAMES = ("received", "accepted", "rejected", "deduplicated", "replays")

# Zigbee2MQTT : « Publish 'get' 'temperature' to 'zb-02' failed: ... »
ZIGBEE_FAILED_RE = re.compile(r"to '([A-Za-z0-9][A-Za-z0-9_-]{0,31})' failed")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True)
class MeasureMessage:
    """Mesure normalisée contrôlée : `data` est l'objet à diffuser, `received_at` sa date."""

    data: dict[str, Any]
    received_at: datetime

    @property
    def node(self) -> str:
        return self.data["node"]

    @property
    def network(self) -> str:
        return self.data["network"]

    @property
    def query_token(self) -> int | None:
        return self.data["query_token"]


def parse_json(payload: bytes) -> Any:
    """JSON décodé, ou None s'il est illisible ou trop long."""
    if len(payload) > MAX_PAYLOAD:
        return None
    try:
        return json.loads(payload)
    except (ValueError, RecursionError):
        return None


def measure_from_message(topic: str, payload: bytes) -> MeasureMessage | None:
    """`iot/{network}/{node}/mesure` -> mesure contrôlée, ou None."""
    parts = topic.split("/")
    if len(parts) != 4 or parts[0] != "iot" or parts[3] != "mesure":
        return None
    data = parse_json(payload)
    if not isinstance(data, dict):
        return None
    node, network = data.get("node"), data.get("network")
    if node != parts[2] or network != parts[1] or not is_node_name(node) or network not in NETWORKS:
        return None
    ok, _reason, _details = validate_measure(data)
    if not ok:
        return None
    received_at = parse_time(data.get("received_at"))
    if received_at is None:
        return None
    clean = {
        "node": node,
        "network": network,
        "native_id": short_text(data.get("native_id"), 64),
        "msg_id": short_text(data.get("msg_id"), 128),
        "received_at": iso_utc(received_at),
        **{name: float(data[name]) for name in MEASURE_FIELDS},
        "link": clean_link(data.get("link")),
        "query_token": query_token(data.get("query_token")),
    }
    return MeasureMessage(clean, received_at)


def reject_from_message(payload: bytes) -> dict[str, Any] | None:
    """`iot/rejets` -> rejet contrôlé (contrat, section 5), ou None."""
    data = parse_json(payload)
    if not isinstance(data, dict) or data.get("reason") not in REJECT_REASONS:
        return None
    node, network = data.get("node"), data.get("network")
    received_at = parse_time(data.get("received_at"))
    details = data.get("details") if isinstance(data.get("details"), list) else []
    return {
        "node": node if is_node_name(node) else None,
        "network": network if network in NETWORKS else None,
        "received_at": iso_utc(received_at) if received_at else None,
        "reason": data["reason"],
        "details": [clean_detail(d) for d in details[:10] if isinstance(d, dict)],
    }


def clean_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """Une entrée de `details` : champ, valeur, bornes ou message explicatif."""
    clean: dict[str, Any] = {"field": short_text(detail.get("field"), 40), "value": scalar(detail.get("value"))}
    for bound in ("min", "max"):
        if bound in detail:
            clean[bound] = scalar(detail[bound])
    if "message" in detail:
        clean["message"] = short_text(detail.get("message"), MAX_TEXT)
    return clean


def counters_from_message(payload: bytes) -> dict[str, Any] | None:
    """`iot/compteurs` -> compteurs contrôlés (entiers positifs), ou None."""
    data = parse_json(payload)
    if not isinstance(data, dict):
        return None
    counters: dict[str, Any] = {}
    for name in COUNTER_NAMES:
        value = data.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        counters[name] = value
    updated_at = parse_time(data.get("updated_at"))
    counters["updated_at"] = iso_utc(updated_at) if updated_at else None
    return counters


def zigbee_failed_node(payload: bytes) -> str | None:
    """`zigbee2mqtt/bridge/logging` : nom du nœud dont la lecture a échoué, ou None."""
    data = parse_json(payload)
    if not isinstance(data, dict) or not isinstance(data.get("message"), str):
        return None
    match = ZIGBEE_FAILED_RE.search(data["message"])
    return match.group(1) if match else None


def thread_error(topic: str, payload: bytes) -> tuple[str, int | None, str] | None:
    """`thread/{nom}/erreur` -> (nœud, jeton, texte de l'erreur), ou None."""
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "thread" or parts[2] != "erreur" or not is_node_name(parts[1]):
        return None
    data = parse_json(payload)
    if not isinstance(data, dict):
        return None
    error = short_text(data.get("error"), 100) or "erreur non précisée"
    return parts[1], query_token(data.get("query_token")), error


def txack_queue_item(topic: str, payload: bytes) -> str | None:
    """`application/{app}/device/{devEui}/event/txack` -> `queueItemId` (UUID), ou None.

    ChirpStack (TxAckEvent, integration.proto) y recopie l'identifiant de
    l'élément de file, c'est-à-dire le champ `id` de la commande publiée.
    """
    parts = topic.split("/")
    if len(parts) != 6 or parts[0] != "application" or parts[2] != "device" or parts[5] != "txack":
        return None
    data = parse_json(payload)
    item = data.get("queueItemId") if isinstance(data, dict) else None
    if isinstance(item, str) and UUID_RE.fullmatch(item.lower()):
        return item.lower()
    return None


def zigbee_availability(topic: str, payload: bytes) -> tuple[str, bool] | None:
    """`zigbee2mqtt/{nom}/availability` -> (nœud, en ligne ?), ou None.

    Contenu `{"state": "online"}` ou `{"state": "offline"}` (on accepte aussi
    l'ancien format de Zigbee2MQTT : le texte seul).
    """
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "zigbee2mqtt" or parts[2] != "availability" or not is_node_name(parts[1]):
        return None
    if parts[1] == "bridge":
        return None
    data = parse_json(payload)
    state = data.get("state") if isinstance(data, dict) else (data if isinstance(data, str) else payload.decode("ascii", "replace").strip())
    if state not in ("online", "offline"):
        return None
    return parts[1], state == "online"


# ------------------------------------------------------------------ outils


def parse_time(value: Any) -> datetime | None:
    """Date ISO 8601 (« Z » ou décalage) -> datetime UTC, ou None."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc)


def query_token(value: Any) -> int | None:
    """Jeton d'interrogation : entier de 1 à 65535, sinon None."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        return None
    return value


def short_text(value: Any, limit: int) -> str | None:
    """Texte imprimable tronqué, ou None (les caractères de contrôle sont retirés)."""
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return "".join(ch for ch in text if ch.isprintable())[:limit]


def scalar(value: Any) -> Any:
    """Nombre fini, booléen ou texte court ; tout le reste devient un texte court."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    return short_text(value, MAX_TEXT)

