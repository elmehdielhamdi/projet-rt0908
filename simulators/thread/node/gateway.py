"""Enveloppe de la passerelle Thread (nœud hôte).

La passerelle donne au collecteur un accès IPv6 direct au maillage Thread :

- `ot-daemon` est la pile OpenThread « posix » : elle tourne sur l'hôte (ici
  le conteneur) et crée l'interface réseau `wpan0` (périphérique tun) ;
- la radio est un coprocesseur radio simulé (`ot-rcp`, plate-forme
  simulation), lancé par ot-daemon et relié à lui par le protocole Spinel ;
  il émet sur la même radio simulée que les nœuds th-01 à th-04 ;
- une fois rattachée, la passerelle porte sur `wpan0` une adresse du préfixe
  maillage local, avec la route correspondante : le collecteur, qui partage
  l'espace réseau de ce conteneur, envoie ses requêtes CoAP directement aux
  ML-EID des nœuds, comme n'importe quelle application IPv6.

La passerelle est un FTD qui ne devient jamais routeur (`routereligible
disable`) : elle n'est qu'un terminal de plus, rattaché à th-01 ou th-02.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from iotcommon.logs import setup_logging

from otcli import OtCtl, OtError, OtTimeout
from thread_common import (
    STATUS_PERIOD_S,
    choose_radio_address,
    ensure_dataset,
    load_config,
    local_ipv4_addresses,
    read_status,
    reset_runtime_files,
    role_commands,
    write_status,
)

INTERFACE = "wpan0"
SOCKET = Path(f"/run/openthread-{INTERFACE}.sock")


def radio_url(radio_ip: str, node_id: int) -> str:
    """URL Spinel : ot-daemon lance lui-même `ot-rcp -L <ip> <id>` dans un pseudo-terminal."""
    args = "&".join(f"forkpty-arg={arg}" for arg in ("-L", radio_ip, str(node_id)))
    return f"spinel+hdlc+forkpty:///usr/local/bin/ot-rcp?{args}"


def main() -> int:
    cfg = load_config()
    log = setup_logging(cfg.name)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    reset_runtime_files()
    radio_ip = choose_radio_address(local_ipv4_addresses(), cfg.radio_subnet)
    # Données de la passerelle (réglages d'ot-daemon, mémoire du RCP) dans un
    # sous-dossier du volume, pour retrouver la même identité après redémarrage.
    data_dir = cfg.state_dir / "gateway"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Le système de fichiers du conteneur survit à un arrêt : on retire le
    # socket de contrôle laissé par une exécution précédente d'ot-daemon.
    for leftover in (SOCKET, SOCKET.with_suffix(".lock")):
        leftover.unlink(missing_ok=True)

    url = radio_url(radio_ip, cfg.node_id)
    log.info("démarrage d'ot-daemon (interface %s, radio simulée %d sur %s)", INTERFACE, cfg.node_id, radio_ip)
    daemon = subprocess.Popen(
        ["ot-daemon", "--data-path", str(data_dir), "-I", INTERFACE, url],
        cwd=str(data_dir),
        stdin=subprocess.DEVNULL,
    )

    try:
        # Attente du démon : son socket doit exister et répondre à ot-ctl.
        ot = OtCtl(INTERFACE)
        deadline = time.monotonic() + 20
        while True:
            if daemon.poll() is not None or time.monotonic() > deadline:
                log.error("ot-daemon n'a pas démarré (code %s) : tun ou NET_ADMIN manquant ?", daemon.poll())
                return 1
            if SOCKET.exists():
                try:
                    ot.command("state", timeout=2)
                    break
                except OtTimeout:
                    pass
            time.sleep(0.3)

        ensure_dataset(ot, cfg, forms_network=False, stop_requested=stop.is_set)
        for command in role_commands(cfg):
            ot.command(command)
        ot.command("ifconfig up")
        ot.command("thread start")
        log.info("passerelle démarrée : interface %s active", INTERFACE)

        previous = None
        while not stop.is_set():
            if daemon.poll() is not None:
                log.error("ot-daemon s'est arrêté (code %s)", daemon.returncode)
                return 1
            status = read_status(ot, cfg)
            write_status(cfg, status, directory=False)
            key = (status["state"], status["rloc16"], status["mleid"])
            if key != previous:
                log.info("état Thread : %s (RLOC16 %s, ML-EID %s)", status["state"], status["rloc16"], status["mleid"])
                previous = key
            stop.wait(STATUS_PERIOD_S)
    except (OtError, OtTimeout) as exc:
        log.error("échec du pilotage d'ot-daemon : %s", exc)
        return 1
    finally:
        log.info("arrêt d'ot-daemon")
        if daemon.poll() is None:
            daemon.terminate()
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.kill()
    log.info("arrêt propre")
    return 0


if __name__ == "__main__":
    sys.exit(main())
