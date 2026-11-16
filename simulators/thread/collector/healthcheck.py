"""Contrôle de santé du collecteur : boucle active et interface wpan0 visible."""

import sys
import time
from pathlib import Path

try:
    age = time.time() - float(Path("/tmp/tp-collector-health").read_text())
except (OSError, ValueError):
    sys.exit(1)
sys.exit(0 if age < 20 and Path("/sys/class/net/wpan0").exists() else 1)
