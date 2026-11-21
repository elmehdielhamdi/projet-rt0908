"""Enveloppe d'un nœud Thread simulé (th-01 à th-04).

Ce programme lance un vrai nœud OpenThread (`ot-cli-ftd` ou `ot-cli-mtd`,
plate-forme « simulation ») et le pilote par sa ligne de commande :

1. paramètres du réseau : créés par th-01, appliqués par les autres ;
2. réglages du rôle (Leader, routeur, terminal, terminal endormi) ;
3. `ifconfig up` puis `thread start` : le nœud rejoint le maillage ;
4. serveur CoAP de la pile OpenThread, ressource `/sensor` ;
5. toutes les 5 s, et juste après chaque lecture servie, nouvelle mesure
   (`coap set`) ; toutes les 5 s, mise à jour de la fiche d'annuaire
   (état, RLOC16, ML-EID) dans le volume partagé.

Les réglages OpenThread (fichier `tmp/0_<id>.flash`) sont dans le volume
partagé : un nœud arrêté puis relancé retrouve son réseau et son ML-EID.
"""

from __future__ import annotations

import signal
import sys
import threading
import time

from iotcommon.constants import THREAD_COAP_RESOURCE
from iotcommon.logs import setup_logging

from otcli import CliProcess, OtError, OtTimeout
from sensor import RefreshPolicy, Sensor, encode
from thread_common import (
    SIMCTL_DIR,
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

SAMPLE_PERIOD_S = 5.0  # rafraîchissement de la mesure exposée (contrat : 5 s)


def wait_ready(cli: CliProcess, log, timeout: float = 15.0) -> None:
    """Attend que la CLI réponde (le nœud vient d'être lancé)."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            cli.command("state", timeout=2)
            return
        except OtTimeout:
            if not cli.alive() or time.monotonic() > deadline:
                raise
            log.info("la CLI OpenThread ne répond pas encore")


def main() -> int:
    cfg = load_config()
    log = setup_logging(cfg.name)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    reset_runtime_files()
    radio_ip = choose_radio_address(local_ipv4_addresses(), cfg.radio_subnet)

    # Chaque lecture CoAP servie par le nœud est signalée par la CLI
    # (« coap request from <adresse> GET ») : CliProcess la compte, et cet
    # événement réveille la boucle pour préparer aussitôt une nouvelle mesure
    # (deux lectures ne doivent jamais renvoyer le même couple (e, n)).
    read_served = threading.Event()

    def on_async_line(line: str) -> None:
        if line.startswith("coap request from"):
            log.debug("lecture CoAP servie : %s", line)
            read_served.set()

    argv = [cfg.binary, "-L", radio_ip, str(cfg.node_id)]
    log.info("démarrage du nœud OpenThread %s (identifiant radio %d, rôle voulu %s, radio sur %s)",
             cfg.binary, cfg.node_id, cfg.role, radio_ip)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    cli = CliProcess(argv, cwd=str(cfg.state_dir), on_async_line=on_async_line)
    cli.start()

    try:
        wait_ready(cli, log)
        ensure_dataset(cli, cfg, forms_network=(cfg.role == "leader"), stop_requested=stop.is_set)
        for command in role_commands(cfg):
            cli.command(command)
        cli.command("ifconfig up")
        cli.command("thread start")
        cli.command("coap start")
        cli.command(f"coap resource {THREAD_COAP_RESOURCE}")
        log.info("pile Thread démarrée, ressource CoAP /%s publiée sur le port 5683", THREAD_COAP_RESOURCE)

        sensor = Sensor()
        log.info("valeur aléatoire de démarrage e=%s", sensor.epoch)

        policy = RefreshPolicy(SAMPLE_PERIOD_S)

        def new_sample() -> None:
            """Pose une nouvelle mesure sur la ressource CoAP."""
            bad = sensor.bad_next
            values = sensor.sample()
            cli.command(f"coap set {encode(values)}")
            # Compteur de lectures au `Done` de `coap set` : les lectures
            # comptées au-delà ont servi cette mesure-ci (voir RefreshPolicy).
            policy.exposed(cli.reads_at_done, time.monotonic(), bad)
            if bad:
                log.warning("mesure hors plage exposée (n=%d), jusqu'à sa première lecture", values["n"])

        new_sample()
        last_status = 0.0
        previous: dict = {}
        bad_served_log = False

        while not stop.is_set():
            if not cli.alive():
                log.error("le processus OpenThread s'est arrêté (code %s)", cli.proc.returncode)
                return 1

            # Scénario « mesure hors plage » déclenché par `simctl bad` : elle
            # remplace tout de suite la mesure exposée, quelles que soient les
            # lectures précédentes.
            flag = SIMCTL_DIR / "bad"
            if flag.exists():
                flag.unlink(missing_ok=True)
                sensor.bad_next = True
                read_served.clear()
                new_sample()
                bad_served_log = True

            reads = cli.requests_served
            if bad_served_log and policy.served(reads):
                log.warning("mesure hors plage lue par un client CoAP")
                bad_served_log = False
            now = time.monotonic()
            if policy.should_refresh(reads, now):
                read_served.clear()
                new_sample()

            if now - last_status >= STATUS_PERIOD_S:
                status = read_status(cli, cfg)
                write_status(cfg, status)
                last_status = now
                key = (status["state"], status["rloc16"], status["mleid"])
                if key != (previous.get("state"), previous.get("rloc16"), previous.get("mleid")):
                    log.info("état Thread : %s (rôle %s, RLOC16 %s, ML-EID %s)",
                             status["state"], status["role"], status["rloc16"], status["mleid"])
                previous = status

            read_served.wait(timeout=0.5)
    except (OtError, OtTimeout) as exc:
        log.error("échec du pilotage d'OpenThread : %s", exc)
        return 1
    finally:
        log.info("arrêt du nœud OpenThread")
        cli.stop()
    log.info("arrêt propre")
    return 0


if __name__ == "__main__":
    sys.exit(main())
