"""Validation d'une mesure avant stockage et affichage (contrat, section 2)."""

from __future__ import annotations

import math
from typing import Any

from .constants import RANGES


def validate_measure(values: dict[str, Any]) -> tuple[bool, str | None, list[dict[str, Any]]]:
    """Contrôle les quatre mesures d'un message.

    Renvoie `(valide, raison, détails)`. Si une seule valeur manque, n'est pas
    numérique ou sort de sa plage, le message entier est à rejeter :
    `raison` vaut alors `invalide` ou `hors_plage`, et `détails` liste chaque
    champ fautif.
    """
    invalid: list[dict[str, Any]] = []
    out_of_range: list[dict[str, Any]] = []
    for field, (low, high) in RANGES.items():
        raw = values.get(field)
        # bool est un sous-type de int en Python : on le refuse explicitement.
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            invalid.append({"field": field, "value": None if raw is None else str(raw), "min": low, "max": high})
        elif not (low <= raw <= high):
            out_of_range.append({"field": field, "value": raw, "min": low, "max": high})
    if invalid:
        return False, "invalide", invalid + out_of_range
    if out_of_range:
        return False, "hors_plage", out_of_range
    return True, None, []
