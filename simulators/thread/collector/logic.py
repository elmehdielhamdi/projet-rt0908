"""Logique du collecteur Thread sans entrée-sortie (testable seule).

- lecture de l'annuaire écrit par les nœuds dans le volume partagé ;
- liste des nœuds pour `thread/reseau/noeuds` ;
- décodage de la charge CoAP de /sensor ;
- construction des messages `thread/{nom}/mesure` et `thread/{nom}/erreur` ;
- analyse d'une demande `thread/{nom}/get`.
"""

from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path

from iotcommon.constants import NODES

# Les quatre nœuds Thread du contrat (th-01 … th-04).
THREAD_NODES = tuple(sorted(name for name, (network, _role) in NODES.items() if network == "thread"))
ROLES = ("leader", "router", "child", "sleepy_child")
PAYLOAD_KEYS = ("t", "h", "p", "b", "n", "e")

# Une fiche d'annuaire non mise à jour depuis 15 s (3 périodes) est périmée :
# le nœud est arrêté ou n'est plus rattaché.
STALE_AFTER_S = 15.0


def topic_measure(name: str) -> str:
    return f"thread/{name}/mesure"


def topic_error(name: str) -> str:
    return f"thread/{name}/erreur"


def read_directory(directory: Path) -> dict[str, dict]:
    """Fiches d'annuaire des nœuds th-0X présentes dans le volume partagé."""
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
    """Fiche récente et nœud rattaché, avec une adresse stable connue."""
    now = time.time() if now is None else now
    return (
        now - float(entry.get("updated_at", 0)) <= STALE_AFTER_S
        and entry.get("role") in ROLES
        and bool(entry.get("mleid"))
    )


def nodes_list(entries: dict[str, dict], now: float | None = None) -> list[dict]:
    """Contenu de `thread/reseau/noeuds` : nœuds actuellement présents."""
    return [
        {"name": name, "mleid": e["mleid"], "role": e["role"], "rloc16": e["rloc16"]}
        for name, e in sorted(entries.items())
        if is_fresh(e, now)
    ]


def parse_payload(payload: bytes) -> dict:
    """Décode la réponse de /sensor ; lève ValueError si elle est malformée.

    Les valeurs ne sont pas contrôlées ici : une mesure hors plage est
    transmise telle quelle, c'est l'ingestion qui la rejette (contrat, section 2).
    """
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("la charge n'est pas un objet JSON")
    missing = [k for k in PAYLOAD_KEYS if k not in data]
    if missing:
        raise ValueError(f"champs manquants : {', '.join(missing)}")
    return {k: data[k] for k in PAYLOAD_KEYS}


def build_measure(entry: dict, values: dict, rtt_ms: float, query_token: int | None) -> dict:
    """Message `thread/{nom}/mesure` (contrat, section 4.3)."""
    return {
        "name": entry["name"],
        "mleid": entry["mleid"],
        "role": entry.get("role"),
        "rloc16": entry.get("rloc16"),
        **values,
        "rtt_ms": int(round(rtt_ms)),
        "query_token": query_token,
    }


def build_error(name: str, query_token: int, error: str) -> dict:
    """Message `thread/{nom}/erreur` (contrat, section 4.3)."""
    return {"name": name, "query_token": query_token, "error": error}


def parse_get(topic: str, payload: bytes) -> tuple[str, int]:
    """Analyse une demande `thread/{nom}/get` : `{"query_token": 4711}`.

    Renvoie (nom, jeton) ; lève ValueError si la demande est invalide.
    """
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "thread" or parts[2] != "get":
        raise ValueError(f"topic inattendu : {topic}")
    data = json.loads(payload.decode("utf-8"))
    token = data.get("query_token") if isinstance(data, dict) else None
    if isinstance(token, bool) or not isinstance(token, int) or not 1 <= token <= 65535:
        raise ValueError(f"jeton invalide : {token!r}")
    return parts[1], token


class SeenMeasures:
    """Derniers couples (e, n) publiés pour un nœud.

    L'ingestion écarte une mesure dont (nœud, e-n) a déjà été vu : publier deux
    fois la même mesure ne sert à rien et, pour une interrogation, la réponse
    serait écartée comme doublon. On garde donc la trace des derniers couples.
    """

    def __init__(self, size: int = 64):
        self._seen: deque[tuple[str, int]] = deque(maxlen=size)

    def __contains__(self, values: dict) -> bool:
        return (values["e"], values["n"]) in self._seen

    def add(self, values: dict) -> None:
        self._seen.append((values["e"], values["n"]))
