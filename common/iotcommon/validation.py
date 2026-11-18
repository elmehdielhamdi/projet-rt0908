"""Validation d'une mesure avant stockage et affichage (contrat, section 2)."""

from __future__ import annotations

import math
from typing import Any

from .constants import RANGES


def _finite_number(raw: Any) -> float | None:
    """Renvoie `raw` en flottant s'il s'agit d'un nombre fini, sinon None.

    Sont refusés : les booléens (sous-type de `int` en Python), les chaînes,
    `NaN`, les infinis, et les entiers trop grands pour un flottant (un JSON
    peut contenir un entier de plusieurs centaines de chiffres).
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        number = float(raw)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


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
        number = _finite_number(raw)
        if number is None:
            # La valeur fautive est recopiée en texte, tronquée : elle peut être très longue.
            shown = None if raw is None else str(raw)[:40]
            invalid.append({"field": field, "value": shown, "min": low, "max": high})
        elif not (low <= number <= high):
            out_of_range.append({"field": field, "value": raw, "min": low, "max": high})
    if invalid:
        return False, "invalide", invalid + out_of_range
    if out_of_range:
        return False, "hors_plage", out_of_range
    return True, None, []
