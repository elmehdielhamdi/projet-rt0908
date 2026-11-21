"""Lecture des secrets générés par `secrets-init`."""

from __future__ import annotations

from pathlib import Path

SECRETS_DIR = Path("/run/tp-secrets")


def read_secret(relative_path: str) -> str:
    """Contenu d'un secret ; en cas d'erreur, seul le chemin apparaît, jamais le secret."""
    path = SECRETS_DIR / relative_path
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"secret illisible : {path}") from exc
