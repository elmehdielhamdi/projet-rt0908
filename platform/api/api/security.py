"""Contrôles d'en-têtes contre le « rebinding » DNS et les requêtes forgées depuis un autre site.

Module pur (fonctions sur des chaînes), appliqué par un intercepteur dans `app.py`.

- **En-tête `Host`** : seuls les noms attendus sont acceptés (par défaut
  `localhost`, `127.0.0.1`, `[::1]` et `api`, le nom du service Docker, avec
  n'importe quel port). Une page malveillante qui ferait pointer son propre
  nom de domaine vers 127.0.0.1 (rebinding DNS) enverrait son nom dans `Host` :
  elle est refusée (400). Liste remplaçable par `TP_API_ALLOWED_HOSTS`
  (noms séparés par des virgules ; `*` désactive le contrôle).
- **Requêtes qui modifient l'état** (`POST`…) : refusées (403) si le
  navigateur indique qu'elles viennent d'un autre site (`Sec-Fetch-Site:
  cross-site`) ou si l'en-tête `Origin` est présent et ne désigne pas l'hôte
  de la requête. Sans ces en-têtes (curl, script, contrôle de santé), la
  requête passe : seuls les navigateurs les envoient, et ce sont eux qu'un
  site tiers pourrait détourner.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlsplit

DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]", "api")
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DEFAULT_PORTS = {"http": "80", "https": "443"}


def allowed_hosts_from_env() -> tuple[str, ...]:
    raw = os.environ.get("TP_API_ALLOWED_HOSTS", "")
    hosts = tuple(h.strip().lower() for h in raw.split(",") if h.strip())
    return hosts or DEFAULT_ALLOWED_HOSTS


def split_host(value: str) -> tuple[str, str] | None:
    """`nom[:port]` ou `[ipv6][:port]` -> (nom, port), ou None si mal formé."""
    value = value.strip().lower()
    if not value:
        return None
    if value.startswith("["):  # adresse IPv6 entre crochets
        end = value.find("]")
        if end < 0:
            return None
        host, rest = value[: end + 1], value[end + 1 :]
        if not rest:
            return host, ""
        if rest.startswith(":") and rest[1:].isdigit():
            return host, rest[1:]
        return None
    host, sep, port = value.partition(":")
    if not host or (sep and not port.isdigit()):
        return None
    return host, port


def host_allowed(host_header: str | None, allowed: tuple[str, ...]) -> bool:
    """L'en-tête `Host` désigne-t-il un nom autorisé (port quelconque) ?"""
    if "*" in allowed:
        return True
    parsed = split_host(host_header or "")
    return parsed is not None and parsed[0] in allowed


def same_origin(origin: str, host_header: str | None, scheme: str) -> bool:
    """L'en-tête `Origin` désigne-t-il le même site que la requête (schéma, hôte, port) ?"""
    try:
        parts = urlsplit(origin.strip().lower())
    except ValueError:
        return False
    if parts.scheme != scheme or not parts.netloc:
        return False  # « null » (fichier local, iframe isolée) ou autre schéma
    origin_host = split_host(parts.netloc)
    request_host = split_host(host_header or "")
    if origin_host is None or request_host is None:
        return False
    default = DEFAULT_PORTS.get(scheme, "")
    return (origin_host[0], origin_host[1] or default) == (request_host[0], request_host[1] or default)


def cross_site_refusal(method: str, headers: Mapping[str, str], scheme: str) -> str | None:
    """Raison du refus d'une requête modifiante venue d'un autre site, ou None si elle est acceptée."""
    if method.upper() not in UNSAFE_METHODS:
        return None
    if headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        return "Requête refusée : elle provient d'un autre site (Sec-Fetch-Site: cross-site)"
    origin = headers.get("origin")
    if origin is not None and not same_origin(origin, headers.get("host"), scheme):
        return "Requête refusée : son origine ne correspond pas à l'adresse de l'API"
    return None
