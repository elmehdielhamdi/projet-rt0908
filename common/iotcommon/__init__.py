"""Bibliothèque partagée du TP IoT.

Elle traduit en code le contrat de `docs/contrats.md` : toute constante
ou règle commune à plusieurs services vit ici, pas dans les services.
"""

from .constants import (  # noqa: F401
    NETWORKS,
    NODES,
    PERIODS_S,
    QUERY_TIMEOUTS_S,
    RANGES,
    node_state,
)
from .secrets import read_secret  # noqa: F401
from .validation import validate_measure  # noqa: F401
