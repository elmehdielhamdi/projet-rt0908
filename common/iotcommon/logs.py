"""Journalisation commune : une ligne par événement sur la sortie standard."""

from __future__ import annotations

import logging
import sys


def setup_logging(service: str) -> logging.Logger:
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format=f"%(asctime)s %(levelname)s [{service}] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )
    return logging.getLogger(service)
