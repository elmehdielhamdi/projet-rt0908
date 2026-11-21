"""Connexion à la base PostgreSQL de la plateforme (option `iotcommon[db]`)."""

from __future__ import annotations

import logging
import random
import time
from importlib import resources

import psycopg

from .secrets import read_secret

log = logging.getLogger("db")


def conninfo() -> str:
    """Chaîne de connexion ; le mot de passe vient du volume de secrets."""
    password = read_secret("postgres/platform")
    return f"host=postgres port=5432 dbname=platform user=platform password={password} connect_timeout=5"


def connect(**kwargs) -> psycopg.Connection:
    """Se connecte à la base, en réessayant sans fin tant qu'elle est injoignable."""
    delay = 1.0
    while True:
        try:
            conn = psycopg.connect(conninfo(), **kwargs)
            log.info("connecté à la base de données")
            return conn
        except psycopg.OperationalError as exc:
            log.warning("base de données injoignable (%s), nouvel essai dans %.0f s", type(exc).__name__, delay)
            time.sleep(delay + random.uniform(0, 1))
            delay = min(delay * 2, 30.0)


def apply_schema(conn: psycopg.Connection) -> None:
    """Crée les tables manquantes ; sans effet si elles existent déjà."""
    sql = resources.files("iotcommon").joinpath("schema.sql").read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()
    log.info("schéma de la base appliqué")
