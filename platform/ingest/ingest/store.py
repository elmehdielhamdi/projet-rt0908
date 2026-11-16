"""Écritures en base de l'ingestion (contrat, section 8).

Chaque fonction exécute ses requêtes dans **une seule transaction** : soit tout
est écrit (mesure, nœud, compteurs), soit rien. La connexion est ouverte en
mode `autocommit`, et `conn.transaction()` délimite explicitement la transaction.
"""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from iotcommon.constants import NODES, PERIODS_S

from .adapters import Directory, Measure, Reject

COUNTER_NAMES = ("received", "accepted", "rejected", "deduplicated", "replays")

INSERT_MEASURE = """
INSERT INTO measurements (node, msg_id, received_at, temperature, humidity, pressure, battery, link, query_token)
VALUES (%(node)s, %(msg_id)s, %(received_at)s, %(temperature)s, %(humidity)s, %(pressure)s, %(battery)s,
        %(link)s, %(query_token)s)
ON CONFLICT (node, msg_id) DO NOTHING
RETURNING id
"""

# Création du nœud au premier message, mise à jour ensuite. Un identifiant natif
# inconnu (NULL) n'efface pas celui déjà connu ; les méta sont fusionnées.
UPSERT_NODE = """
INSERT INTO nodes (node, network, native_id, role, period_s, meta, first_seen, last_seen,
                   temperature, humidity, pressure, battery, link)
VALUES (%(node)s, %(network)s, %(native_id)s, %(role)s, %(period_s)s, %(meta)s, %(received_at)s, %(received_at)s,
        %(temperature)s, %(humidity)s, %(pressure)s, %(battery)s, %(link)s)
ON CONFLICT (node) DO UPDATE SET
    native_id   = COALESCE(EXCLUDED.native_id, nodes.native_id),
    role        = EXCLUDED.role,
    period_s    = EXCLUDED.period_s,
    meta        = nodes.meta || EXCLUDED.meta,
    first_seen  = COALESCE(nodes.first_seen, EXCLUDED.first_seen),
    last_seen   = GREATEST(nodes.last_seen, EXCLUDED.last_seen),
    temperature = EXCLUDED.temperature,
    humidity    = EXCLUDED.humidity,
    pressure    = EXCLUDED.pressure,
    battery     = EXCLUDED.battery,
    link        = EXCLUDED.link
"""

INSERT_REJECT = """
INSERT INTO rejects (node, network, received_at, reason, details)
VALUES (%s, %s, %s, %s, %s)
"""

# Incrémente plusieurs compteurs d'un coup ; recrée la ligne si elle manquait.
BUMP_COUNTERS = """
INSERT INTO counters (name, value) SELECT unnest(%s::text[]), 1
ON CONFLICT (name) DO UPDATE SET value = counters.value + 1
"""

UPDATE_NATIVE_ID = """
UPDATE nodes SET native_id = COALESCE(%s, native_id), meta = meta || %s
WHERE node = %s AND network = %s
"""


def store_measure(conn: psycopg.Connection, measure: Measure) -> bool:
    """Stocke une mesure valide. Renvoie False si c'est un doublon (déjà stockée).

    Le dédoublonnage repose sur la contrainte d'unicité (node, msg_id) de la
    table `measurements` : `ON CONFLICT DO NOTHING` n'insère rien et `RETURNING`
    ne renvoie alors aucune ligne. C'est atomique, même si deux copies arrivent
    en même temps.
    """
    params = {
        "node": measure.node,
        "network": measure.network,
        "native_id": measure.native_id,
        "msg_id": measure.msg_id,
        "received_at": measure.received_at,
        "link": Jsonb(measure.link),
        "query_token": measure.query_token,
        "meta": Jsonb(measure.meta),
        "role": NODES.get(measure.node, (measure.network, ""))[1],
        "period_s": PERIODS_S[measure.network],
        **measure.values,
    }
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(INSERT_MEASURE, params)
        is_new = cur.fetchone() is not None
        if is_new:
            cur.execute(UPSERT_NODE, params)
            cur.execute(BUMP_COUNTERS, (["received", "accepted"],))
        else:
            cur.execute(BUMP_COUNTERS, (["received", "deduplicated"],))
    return is_new


def store_reject(conn: psycopg.Connection, reject: Reject) -> None:
    """Enregistre un rejet et met à jour les compteurs (un rejeu compte aussi dans `replays`)."""
    counters = ["received", "rejected"] + (["replays"] if reject.reason == "rejeu" else [])
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(INSERT_REJECT, (reject.node, reject.network, reject.received_at, reject.reason, Jsonb(reject.details)))
        cur.execute(BUMP_COUNTERS, (counters,))


def store_directory(conn: psycopg.Connection, directory: Directory) -> int:
    """Reporte les identifiants natifs annoncés sur les nœuds déjà connus. Renvoie le nombre de nœuds mis à jour."""
    updated = 0
    with conn.transaction(), conn.cursor() as cur:
        for node, (native_id, meta) in directory.entries.items():
            cur.execute(UPDATE_NATIVE_ID, (native_id, Jsonb(meta), node, directory.network))
            updated += cur.rowcount
    return updated


def read_counters(conn: psycopg.Connection) -> dict[str, int]:
    """Valeurs actuelles des cinq compteurs."""
    with conn.cursor() as cur:
        cur.execute("SELECT name, value FROM counters WHERE name = ANY(%s)", (list(COUNTER_NAMES),))
        found: dict[str, Any] = dict(cur.fetchall())
    return {name: int(found.get(name, 0)) for name in COUNTER_NAMES}
