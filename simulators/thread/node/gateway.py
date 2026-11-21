"""Passerelle Thread (nœud hôte) et superviseur du collecteur.

La passerelle donne au collecteur un accès IPv6 direct au maillage Thread :

- `ot-daemon` est la pile OpenThread « posix » : elle tourne sur l'hôte (ici
  le conteneur) et crée l'interface réseau `wpan0` (périphérique tun) ;
- la radio est un coprocesseur radio simulé (`ot-rcp`, plate-forme
  simulation), lancé par ot-daemon et relié à lui par le protocole Spinel ;
  il émet sur la même radio simulée que les nœuds th-01 à th-04 ;
- une fois rattachée, la passerelle porte sur `wpan0` une adresse du préfixe
  maillage local, avec la route correspondante : le collecteur, lancé dans
  ce même conteneur, envoie ses requêtes CoAP directement aux ML-EID des
  nœuds, comme n'importe quelle application IPv6.

Ce programme est le processus principal du conteneur. Il lance et surveille
les deux processus :

- ot-daemon (avec les capacités réseau du conteneur) : s'il s'arrête, tout
  le conteneur s'arrête et Docker le relance ;
- le collecteur (`collector/collector.py`), sous l'utilisateur `collector`
  (uid 1001), sans aucune capacité ni accès aux paramètres du réseau : s'il
  s'arrête, il est relancé après un délai croissant (plafonné à 30 s).

Avoir les deux dans un seul conteneur évite `network_mode: service:…`, que
Docker ne sait pas relancer si le conteneur porteur n'est pas démarré (après
un redémarrage de la machine, l'ordre de relance n'est pas garanti).

La passerelle est un FTD qui ne devient jamais routeur (`routereligible
disable`) : elle n'est qu'un terminal de plus, rattaché à th-01 ou th-02.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from iotcommon.logs import setup_logging

from otcli import OtCtl, OtError, OtTimeout
from thread_common import (
    COLLECTOR_HEALTH_FILE,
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
COLLECTOR = Path("/app/collector/collector.py")
COLLECTOR_UID = int(os.environ.get("THREAD_COLLECTOR_UID", "1001"))
# Variables transmises au collecteur (aucun secret : il lit son mot de passe
# MQTT lui-même dans /run/tp-secrets).
COLLECTOR_ENV = ("PATH", "TP_LOG_LEVEL", "TP_MQTT_HOST", "TP_MQTT_PORT", "TP_SECRETS_DIR")


def radio_url(radio_ip: str, node_id: int) -> str:
    """URL Spinel : ot-daemon lance lui-même `ot-rcp -L <ip> <id>` dans un pseudo-terminal."""
    args = "&".join(f"forkpty-arg={arg}" for arg in ("-L", radio_ip, str(node_id)))
    return f"spinel+hdlc+forkpty:///usr/local/bin/ot-rcp?{args}"


def collector_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in COLLECTOR_ENV if k in os.environ}
    env.update(
        HOME="/tmp",
        PYTHONUNBUFFERED="1",
        PYTHONDONTWRITEBYTECODE="1",
        THREAD_COLLECTOR_HEALTH=str(COLLECTOR_HEALTH_FILE),
    )
    return env


def start_collector() -> subprocess.Popen:
    """Lance le collecteur sous l'uid 1001, sans groupe supplémentaire.

    Le passage de root à un autre utilisateur fait perdre toutes les
    capacités (NET_ADMIN…) ; l'utilisateur 1001 n'est pas dans le groupe des
    nœuds (gid 1000) et ne peut donc pas lire le fichier des paramètres du
    réseau (mode 640). Changer d'utilisateur demande SETUID et SETGID au
    superviseur, et reste compatible avec `no-new-privileges` (on perd des
    droits, on n'en gagne pas).
    """
    return subprocess.Popen(
        [sys.executable, str(COLLECTOR)],
        cwd=str(COLLECTOR.parent),
        env=collector_env(),
        user=COLLECTOR_UID,
        group=COLLECTOR_UID,
        extra_groups=[],
        # Canal d'arrêt : le collecteur s'arrête proprement quand ce tube se
        # ferme (voir stop_collector). Sans la capacité KILL, root ne peut pas
        # envoyer de signal à un processus d'un autre utilisateur.
        stdin=subprocess.PIPE,
    )


def stop_collector(proc: subprocess.Popen | None, timeout: float = 5.0) -> None:
    """Arrêt propre du collecteur : on ferme son entrée standard.

    S'il ne s'arrête pas à temps, on n'insiste pas : à la sortie du processus
    principal, Docker arrête tous les processus du conteneur.
    """
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.stdin.close()
        proc.wait(timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        pass


def stop_process(proc: subprocess.Popen | None, timeout: float = 4.0) -> None:
    """Arrêt d'ot-daemon (même utilisateur : SIGTERM puis SIGKILL)."""
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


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
    collector: subprocess.Popen | None = None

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

        collector = start_collector()
        collector_since = time.monotonic()
        log.info("collecteur lancé (pid %d, uid %d)", collector.pid, COLLECTOR_UID)
        restart_delay = 1.0
        restart_at: float | None = None
        last_status = 0.0
        previous = None

        while not stop.is_set():
            if daemon.poll() is not None:
                log.error("ot-daemon s'est arrêté (code %s) : arrêt du conteneur", daemon.returncode)
                return 1

            # Collecteur tombé : relance avec un délai croissant.
            now = time.monotonic()
            if collector is not None and collector.poll() is not None:
                log.error("le collecteur s'est arrêté (code %s), relance dans %.0f s", collector.returncode, restart_delay)
                collector = None
                restart_at = now + restart_delay
                restart_delay = min(restart_delay * 2, 30.0)
            if collector is None and restart_at is not None and now >= restart_at:
                collector = start_collector()
                collector_since = now
                log.info("collecteur relancé (pid %d)", collector.pid)
                restart_at = None
            if collector is not None and now - collector_since > 60:
                restart_delay = 1.0  # resté en vie une minute : on repart de 1 s

            if now - last_status >= STATUS_PERIOD_S:
                status = read_status(ot, cfg)
                write_status(cfg, status, directory=False)
                last_status = now
                key = (status["state"], status["rloc16"], status["mleid"])
                if key != previous:
                    log.info("état Thread : %s (RLOC16 %s, ML-EID %s)",
                             status["state"], status["rloc16"], status["mleid"])
                    previous = key
            stop.wait(1.0)
    except (OtError, OtTimeout) as exc:
        log.error("échec du pilotage d'ot-daemon : %s", exc)
        return 1
    finally:
        log.info("arrêt du collecteur et d'ot-daemon")
        stop_collector(collector)
        stop_process(daemon)
    log.info("arrêt propre")
    return 0


if __name__ == "__main__":
    sys.exit(main())
