"""Passerelle Thread : lance ot-daemon puis le collecteur ; si l'un s'arrête, le conteneur s'arrête.
Les deux sont dans le même conteneur pour éviter `network_mode: service:…`, que Docker relance mal."""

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
COLLECTOR = Path("/app/collector/collector.py")


def radio_url(radio_ip: str, node_id: int) -> str:
    """URL Spinel : ot-daemon lance lui-même `ot-rcp -L <ip> <id>` dans un pseudo-terminal."""
    args = "&".join(f"forkpty-arg={arg}" for arg in ("-L", radio_ip, str(node_id)))
    return f"spinel+hdlc+forkpty:///usr/local/bin/ot-rcp?{args}"


def stop_process(proc: subprocess.Popen | None, timeout: float = 4.0) -> None:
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
    # Réglages d'ot-daemon dans le volume : même identité après redémarrage.
    data_dir = cfg.state_dir / "gateway"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Le disque du conteneur survit à un arrêt : on retire le socket d'un ancien ot-daemon.
    for leftover in (SOCKET, SOCKET.with_suffix(".lock")):
        leftover.unlink(missing_ok=True)

    # ot-daemon fait tourner la pile OpenThread et crée wpan0 (tun), par où le collecteur joint les nœuds.
    url = radio_url(radio_ip, cfg.node_id)
    log.info("démarrage d'ot-daemon (interface %s, radio simulée %d sur %s)", INTERFACE, cfg.node_id, radio_ip)
    daemon = subprocess.Popen(
        ["ot-daemon", "--data-path", str(data_dir), "-I", INTERFACE, url],
        cwd=str(data_dir),
        stdin=subprocess.DEVNULL,
    )
    collector: subprocess.Popen | None = None

    try:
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

        collector = subprocess.Popen([sys.executable, str(COLLECTOR)], cwd=str(COLLECTOR.parent))
        log.info("collecteur lancé (pid %d)", collector.pid)
        last_status = 0.0

        while not stop.is_set():
            if daemon.poll() is not None:
                log.error("ot-daemon s'est arrêté (code %s) : arrêt du conteneur", daemon.returncode)
                return 1
            if collector.poll() is not None:
                log.error("le collecteur s'est arrêté (code %s) : arrêt du conteneur", collector.returncode)
                return 1

            now = time.monotonic()
            if now - last_status >= STATUS_PERIOD_S:
                status = read_status(ot, cfg)
                write_status(cfg, status, directory=False)
                last_status = now
            stop.wait(1.0)
    except (OtError, OtTimeout) as exc:
        log.error("échec du pilotage d'ot-daemon : %s", exc)
        return 1
    finally:
        log.info("arrêt du collecteur et d'ot-daemon")
        stop_process(collector)
        stop_process(daemon)
    log.info("arrêt propre")
    return 0


if __name__ == "__main__":
    sys.exit(main())
