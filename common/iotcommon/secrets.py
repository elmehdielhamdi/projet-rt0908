"""Lecture des secrets générés par `secrets-init` (contrat, section 10)."""

from __future__ import annotations

import os
from pathlib import Path

SECRETS_DIR = Path(os.environ.get("TP_SECRETS_DIR", "/run/tp-secrets"))


def read_secret(relative_path: str) -> str:
    """Renvoie le contenu d'un fichier de secret, sans le retour à la ligne final.

    Le secret n'est jamais journalisé : en cas d'erreur, seul le chemin apparaît.
    """
    path = SECRETS_DIR / relative_path
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"secret illisible : {path}") from exc
