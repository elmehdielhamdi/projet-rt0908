"""Lecture prudente des messages MQTT reçus par l'API : on revalide même les mesures de l'ingestion."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from iotcommon.constants import NETWORKS
from iotcommon.validation import validate_measure

from .nodes import is_node_name
from .queries import iso_utc

MAX_PAYLOAD = 64 * 1024
COUNTER_NAMES = ("received", "accepted", "rejected", "deduplicated", "replays")

# Zigbee2MQTT : « Publish 'get' 'temperature' to 'zb-02' failed: ... »
ZIGBEE_FAILED_RE = re.compile(r"to '([A-Za-z0-9][A-Za-z0-9_-]{0,31})' failed")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True)
class MeasureMessage:
    """Mesure contrôlée : nœud, réseau et jeton dans `data`, plus sa date de réception."""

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
        "query_token": query_token(data.get("query_token")),
    }
    return MeasureMessage(clean, received_at)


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


def txack_queue_item(topic: str, payload: bytes) -> str | None:
    """Txack ChirpStack -> `queueItemId`, qui est l'`id` de la commande publiée, ou None."""
    parts = topic.split("/")
    if len(parts) != 6 or parts[0] != "application" or parts[2] != "device" or parts[5] != "txack":
        return None
    data = parse_json(payload)
    item = data.get("queueItemId") if isinstance(data, dict) else None
    if isinstance(item, str) and UUID_RE.fullmatch(item.lower()):
        return item.lower()
    return None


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
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        return None
    return value
