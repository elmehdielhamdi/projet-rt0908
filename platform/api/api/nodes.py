"""Nœuds : liste complète, état calculé à la lecture, objet nœud du contrat (section 7).

Module pur. La liste réunit toujours les dix nœuds de `iotcommon.constants.NODES`
et les lignes de la table `nodes` (un nœud inconnu du contrat mais présent en
base apparaît aussi). Un nœud jamais vu n'a pas de valeur et vaut `perdu`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Iterable

from iotcommon.constants import MEASURE_FIELDS, NODE_STATES, NODES, PERIODS_S, node_state

from .queries import iso_utc

# Motif d'un nom de nœud, identique à celui de l'ingestion. Il sert dans les
# chemins de l'API et dans les topics : aucun « / », « + » ni « # ».
NODE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$"
NODE_RE = re.compile(NODE_PATTERN)

EMPTY_LINK = {"rssi": None, "snr": None, "lqi": None, "gateways": None}

# Rôle Thread réel (`nodes.meta.thread_role`, relevé par le collecteur) -> libellé
# affiché. Le rôle Thread est dynamique : si le Leader s'arrête, un routeur
# prend sa place ; le rôle du contrat n'est alors plus le bon.
THREAD_ROLE_LABELS = {
    "leader": "Leader",
    "router": "Routeur",
    "child": "Terminal",
    "sleepy_child": "Terminal endormi",
}


@dataclass
class NodeRecord:
    """Ce que l'API sait d'un nœud (ligne de `nodes`, complétée par les mesures reçues)."""

    node: str
    network: str
    role: str
    period_s: int
    native_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    last_seen: datetime | None = None
    values: dict[str, float | None] = field(default_factory=lambda: dict.fromkeys(MEASURE_FIELDS))
    link: dict[str, Any] = field(default_factory=lambda: dict(EMPTY_LINK))


def is_node_name(value: Any) -> bool:
    return isinstance(value, str) and NODE_RE.fullmatch(value) is not None


def default_record(node: str) -> NodeRecord | None:
    """Nœud du contrat jamais vu : réseau, rôle et période connus, aucune valeur."""
    known = NODES.get(node)
    if known is None:
        return None
    network, role = known
    return NodeRecord(node=node, network=network, role=role, period_s=PERIODS_S[network])


def record_from_row(row: dict[str, Any]) -> NodeRecord:
    """Ligne de la table `nodes` -> NodeRecord."""
    network = row["network"]
    known = NODES.get(row["node"])
    return NodeRecord(
        node=row["node"],
        network=network,
        role=row.get("role") or (known[1] if known else ""),
        period_s=int(row.get("period_s") or PERIODS_S.get(network, 30)),
        native_id=row.get("native_id"),
        meta=row.get("meta") if isinstance(row.get("meta"), dict) else {},
        last_seen=row.get("last_seen"),
        values={name: row.get(name) for name in MEASURE_FIELDS},
        link=clean_link(row.get("link")),
    )


def merge_rows(rows: Iterable[dict[str, Any]]) -> list[NodeRecord]:
    """Les dix nœuds du contrat (dans l'ordre du contrat), puis les autres nœuds de la base."""
    by_name = {row["node"]: record_from_row(row) for row in rows}
    records = [by_name.pop(name, None) or default_record(name) for name in NODES]
    records += [by_name[name] for name in sorted(by_name)]
    return [r for r in records if r is not None]


def apply_measure(record: NodeRecord | None, measure: dict[str, Any], received_at: datetime) -> NodeRecord:
    """Nouvelle mesure normalisée -> fiche du nœud mise à jour.

    Une mesure plus ancienne que la dernière connue (messages rejoués par le
    broker après une coupure, par exemple) ne remplace pas les valeurs.
    """
    node, network = measure["node"], measure["network"]
    if record is None:
        record = default_record(node) or NodeRecord(node=node, network=network, role="", period_s=PERIODS_S[network])
    if record.last_seen is not None and received_at < record.last_seen:
        return record
    return replace(
        record,
        native_id=measure.get("native_id") or record.native_id,
        last_seen=received_at,
        values={name: measure.get(name) for name in MEASURE_FIELDS},
        link=clean_link(measure.get("link")),
    )


def node_view(record: NodeRecord, now: datetime) -> dict[str, Any]:
    """Objet nœud du contrat. `state` et `age_s` sont calculés à cet instant."""
    age_s = None
    if record.last_seen is not None:
        age_s = round(max(0.0, (now - record.last_seen).total_seconds()), 1)
    return {
        "node": record.node,
        "network": record.network,
        "native_id": record.native_id,
        "role": display_role(record),
        "period_s": record.period_s,
        "state": node_state(age_s, record.period_s),
        "last_seen": iso_utc(record.last_seen) if record.last_seen is not None else None,
        "age_s": age_s,
        **{name: record.values.get(name) for name in MEASURE_FIELDS},
        "link": dict(record.link),
        "meta": dict(record.meta),
    }


def display_role(record: NodeRecord) -> str:
    """Rôle affiché : rôle Thread réel s'il est connu, sinon celui du contrat (ou de la base)."""
    if record.network == "thread":
        label = THREAD_ROLE_LABELS.get(record.meta.get("thread_role"))
        if label:
            return label
    return record.role


def state_summary(views: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Nombre de nœuds par état : {"total", "en_ligne", "en_retard", "perdu"}."""
    summary = {"total": 0, **dict.fromkeys(NODE_STATES, 0)}
    for view in views:
        summary["total"] += 1
        summary[view["state"]] += 1
    return summary


def clean_link(link: Any) -> dict[str, Any]:
    """Qualité de liaison : toujours les quatre clés, valeurs numériques ou null."""
    source = link if isinstance(link, dict) else {}
    return {key: _number_or_none(source.get(key)) for key in EMPTY_LINK}


def _number_or_none(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value
