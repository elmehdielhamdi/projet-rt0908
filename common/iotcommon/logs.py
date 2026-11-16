"""Journalisation commune : une ligne par événement sur la sortie standard."""

from __future__ import annotations

import logging
import os
import sys


def setup_logging(service: str) -> logging.Logger:
    """Configure la journalisation du service et renvoie son journal."""
    level = os.environ.get("TP_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        stream=sys.stdout,
        level=level,
        format=f"%(asctime)s %(levelname)s [{service}] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )
    return logging.getLogger(service)
