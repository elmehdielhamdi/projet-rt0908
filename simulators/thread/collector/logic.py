"""Logique du collecteur Thread sans entrée-sortie : annuaire, charge CoAP, messages MQTT."""

from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path

from iotcommon.constants import NODES

THREAD_NODES = tuple(sorted(name for name, (network, _role) in NODES.items() if network == "thread"))
ROLES = ("leader", "router", "child", "sleepy_child")
PAYLOAD_KEYS = ("t", "h", "p", "b", "n", "e")

# Fiche non mise à jour depuis 15 s (3 périodes) : nœud arrêté ou détaché.
STALE_AFTER_S = 15.0


def topic_measure(name: str) -> str:
    return f"thread/{name}/mesure"


def read_directory(directory: Path) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    for name in THREAD_NODES:
        try:
            entry = json.loads((directory / f"{name}.json").read_text())
        except (OSError, ValueError):
            continue
        if entry.get("name") == name:
            entries[name] = entry
    return entries


def is_fresh(entry: dict, now: float | None = None) -> bool:
    """Fiche récente, nœud rattaché et ML-EID connu."""
    now = time.time() if now is None else now
    return (
        now - float(entry.get("updated_at", 0)) <= STALE_AFTER_S
        and entry.get("role") in ROLES
        and bool(entry.get("mleid"))
    )


def parse_payload(payload: bytes) -> dict:
    """Décode /sensor (ValueError si malformée) ; les plages sont contrôlées par l'ingestion."""
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("la charge n'est pas un objet JSON")
    missing = [k for k in PAYLOAD_KEYS if k not in data]
    if missing:
        raise ValueError(f"champs manquants : {', '.join(missing)}")
    return {k: data[k] for k in PAYLOAD_KEYS}


def build_measure(entry: dict, values: dict, rtt_ms: float, query_token: int | None) -> dict:
    return {
        "name": entry["name"],
        "mleid": entry["mleid"],
        "role": entry.get("role"),
        **values,
        "rtt_ms": int(round(rtt_ms)),
        "query_token": query_token,
    }


def parse_get(topic: str, payload: bytes) -> tuple[str, int]:
    """Demande `thread/{nom}/get` avec `{"query_token": N}` → (nom, jeton), ou ValueError."""
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "thread" or parts[2] != "get":
        raise ValueError(f"topic inattendu : {topic}")
    data = json.loads(payload.decode("utf-8"))
    token = data.get("query_token") if isinstance(data, dict) else None
    if isinstance(token, bool) or not isinstance(token, int) or not 1 <= token <= 65535:
        raise ValueError(f"jeton invalide : {token!r}")
    return parts[1], token


class SeenMeasures:
    """Derniers couples (e, n) publiés : l'ingestion écarterait un doublon."""

    def __init__(self, size: int = 64):
        self._seen: deque[tuple[str, int]] = deque(maxlen=size)

    def __contains__(self, values: dict) -> bool:
        return (values["e"], values["n"]) in self._seen

    def add(self, values: dict) -> None:
        self._seen.append((values["e"], values["n"]))
