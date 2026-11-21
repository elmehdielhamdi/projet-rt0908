"""Éléments communs aux nœuds Thread simulés et à la passerelle.

- lecture de la configuration (variables d'environnement fixées dans Compose) ;
- choix de l'adresse IPv4 qui porte la radio simulée ;
- jeu de paramètres réseau (« dataset ») partagé par tous les nœuds ;
- réglages propres à chaque rôle ;
- annuaire : chaque nœud publie dans le volume partagé son ML-EID, son
  RLOC16 et son rôle, que le collecteur lit pour savoir qui interroger.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from otcli import OtError, parse_ipv6, parse_rloc16, parse_single

log = logging.getLogger("thread")

# Rôles voulus (contrat, section 4.3) et binaire OpenThread correspondant :
# FTD (Full Thread Device) peut devenir routeur ou Leader, MTD (Minimal Thread
# Device) reste un terminal (« child »).
ROLES = ("leader", "router", "child", "sleepy_child", "gateway")
FTD_ROLES = ("leader", "router")

# Période de réveil du terminal endormi : le parent garde les trames qui lui
# sont destinées jusqu'à sa prochaine interrogation (data poll). 3 s rend
# l'attente visible tout en restant sous le délai d'interrogation de 10 s.
DEFAULT_POLL_PERIOD_MS = 3000

# Un nœud réécrit sa fiche d'annuaire toutes les 5 s ; au-delà de 15 s sans
# mise à jour, il est considéré comme absent du réseau.
STATUS_PERIOD_S = 5.0
STATUS_STALE_S = 15.0

HEALTH_FILE = Path("/tmp/tp-thread-health.json")
# Écrit par le collecteur (uid 1001), lu par le contrôle de santé de la passerelle.
COLLECTOR_HEALTH_FILE = Path("/tmp/tp-collector-health.json")
WPAN_INTERFACE = Path("/sys/class/net/wpan0")
# Le collecteur doit avoir lu au moins un nœud dans les 30 dernières secondes.
COLLECTOR_READ_MAX_AGE_S = 30.0
SIMCTL_DIR = Path("/tmp/tp-simctl")


@dataclass(frozen=True)
class NodeConfig:
    name: str  # nom court : th-01 … ou thread-gateway
    node_id: int  # identifiant de la radio simulée, unique sur tout le réseau radio
    role: str  # rôle voulu (voir ROLES)
    state_dir: Path  # volume partagé
    radio_subnet: str | None  # sous-réseau Docker de la radio simulée
    poll_period_ms: int

    @property
    def network_dir(self) -> Path:
        return self.state_dir / "network"

    @property
    def dataset_file(self) -> Path:
        return self.network_dir / "dataset.hex"

    @property
    def directory(self) -> Path:
        return self.state_dir / "nodes"

    @property
    def binary(self) -> str:
        return "ot-cli-ftd" if self.role in FTD_ROLES else "ot-cli-mtd"


def load_config() -> NodeConfig:
    role = os.environ["THREAD_ROLE"]
    if role not in ROLES:
        raise SystemExit(f"rôle inconnu : {role}")
    return NodeConfig(
        name=os.environ["THREAD_NODE_NAME"],
        node_id=int(os.environ["THREAD_NODE_ID"]),
        role=role,
        state_dir=Path(os.environ.get("THREAD_STATE_DIR", "/var/lib/tp-thread")),
        radio_subnet=os.environ.get("THREAD_RADIO_SUBNET") or None,
        poll_period_ms=int(os.environ.get("THREAD_POLL_PERIOD_MS", DEFAULT_POLL_PERIOD_MS)),
    )


# --------------------------------------------------------------- radio simulée


def local_ipv4_addresses() -> list[tuple[str, ipaddress.IPv4Interface]]:
    """(interface, adresse/préfixe) de chaque adresse IPv4 du conteneur."""
    out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True, check=True).stdout
    return parse_ip_addr(out)


def parse_ip_addr(output: str) -> list[tuple[str, ipaddress.IPv4Interface]]:
    """Analyse la sortie de `ip -o -4 addr show`."""
    result = []
    for line in output.splitlines():
        fields = line.split()
        if "inet" not in fields:
            continue
        iface = fields[1]
        addr = ipaddress.IPv4Interface(fields[fields.index("inet") + 1])
        if not addr.ip.is_loopback:
            result.append((iface, addr))
    return result


def choose_radio_address(addresses: list[tuple[str, ipaddress.IPv4Interface]], subnet: str | None) -> str:
    """Adresse IPv4 sur laquelle la radio simulée émet et écoute (option -L).

    La radio simulée d'OpenThread est une multidiffusion UDP (224.0.0.116,
    port 9000 + identifiant du nœud). Tous les nœuds sont sur un réseau Docker
    dédié ; la passerelle est en plus sur le réseau du broker, d'où le choix par
    sous-réseau.
    """
    if subnet:
        network = ipaddress.IPv4Network(subnet)
        for _iface, addr in addresses:
            if addr.ip in network:
                return str(addr.ip)
        raise RuntimeError(f"aucune adresse du conteneur dans le sous-réseau radio {subnet}")
    if len(addresses) != 1:
        raise RuntimeError("plusieurs interfaces : préciser THREAD_RADIO_SUBNET")
    return str(addresses[0][1].ip)


# --------------------------------------------------------------- jeu de paramètres


# Paramètres du réseau : lisibles par le propriétaire (les nœuds, uid 1000) et
# par le groupe 1000 (la passerelle tourne en root avec ce groupe, sans la
# capacité DAC_OVERRIDE), pas par les autres (le collecteur, uid 1001).
DATASET_MODE = 0o640


def write_private(path: Path, text: str) -> None:
    """Écriture atomique d'un fichier réservé au propriétaire et à son groupe."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, DATASET_MODE)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, DATASET_MODE)  # indépendant du umask
    os.replace(tmp, path)


def fix_dataset_mode(path: Path) -> None:
    """Un volume créé par une version précédente contient le fichier en mode
    600 : son propriétaire (un nœud) le passe en 640."""
    try:
        if path.stat().st_uid == os.getuid() and path.stat().st_mode & 0o777 != DATASET_MODE:
            os.chmod(path, DATASET_MODE)
    except OSError:
        pass


def active_dataset(ot) -> str | None:
    """Jeu de paramètres actif du nœud en hexadécimal, ou None s'il n'en a pas."""
    try:
        return parse_single(ot.command("dataset active -x")).lower()
    except OtError as exc:
        if exc.message == "NotFound" or exc.code == 23:
            return None
        raise


def ensure_dataset(ot, cfg: NodeConfig, forms_network: bool, stop_requested) -> None:
    """Donne au nœud le jeu de paramètres commun à tout le réseau.

    Le jeu (clé réseau aléatoire, PAN ID, canal, préfixe maillage local…) est
    créé une seule fois par le nœud qui forme le réseau (th-01), puis écrit
    dans le volume partagé (fichier lisible par les seuls nœuds). Les autres
    nœuds l'attendent puis l'appliquent. Il n'est jamais écrit dans le dépôt
    ni dans les journaux.
    """
    current = active_dataset(ot)
    if not cfg.dataset_file.exists() and forms_network:
        if current is None:
            log.info("création d'un nouveau réseau Thread (clé réseau aléatoire)")
            ot.command("dataset init new")
            ot.command("dataset networkname TP-IoT")
            ot.command("dataset commit active")
            current = active_dataset(ot)
        write_private(cfg.dataset_file, current + "\n")
        log.info("paramètres du réseau enregistrés dans le volume partagé")

    waited = 0
    while not cfg.dataset_file.exists():
        if stop_requested():
            raise SystemExit(0)
        if waited % 10 == 0:
            log.info("en attente des paramètres du réseau (créés par le Leader)")
        time.sleep(1)
        waited += 1

    fix_dataset_mode(cfg.dataset_file)
    shared = cfg.dataset_file.read_text().strip().lower()
    if current != shared:
        ot.command(f"dataset set active {shared}")
        log.info("paramètres du réseau appliqués")
    else:
        log.info("paramètres du réseau déjà présents (réglages conservés)")


# --------------------------------------------------------------- rôles


def role_commands(cfg: NodeConfig) -> list[str]:
    """Réglages OpenThread propres au rôle voulu, appliqués avant `thread start`."""
    if cfg.role == "leader":
        # Poids de Leader maximal : si deux partitions se rencontrent (après un
        # redémarrage par exemple), celle de th-01 l'emporte.
        return ["leaderweight 255"]
    if cfg.role == "router":
        # Sans ce réglage, un FTD attend jusqu'à 120 s avant de devenir routeur.
        return ["routerselectionjitter 1"]
    if cfg.role == "child":
        # r : récepteur toujours allumé ; n : données réseau complètes.
        # childtimeout 30 : le terminal envoie un message de maintien à son
        # parent toutes les ~25 s (240 s par défaut) ; s'il n'a plus de réponse,
        # il cherche un autre parent. La perte du parent est ainsi détectée en
        # moins de 30 s au lieu de plusieurs minutes.
        return ["mode rn", "childtimeout 30"]
    if cfg.role == "sleepy_child":
        # « - » : récepteur éteint entre deux réveils (terminal endormi) ;
        # il interroge son parent toutes les `pollperiod` millisecondes.
        return ["mode -", f"pollperiod {cfg.poll_period_ms}"]
    if cfg.role == "gateway":
        # Nœud hôte : FTD toujours à l'écoute, mais jamais routeur, pour garder
        # la topologie demandée (un Leader, un routeur, des terminaux).
        return ["routereligible disable", "mode rdn"]
    raise ValueError(cfg.role)


def displayed_role(state: str, cfg: NodeConfig) -> str | None:
    """Rôle au sens du contrat d'après l'état OpenThread (`state`)."""
    if state in ("leader", "router"):
        return state
    if state == "child":
        return "sleepy_child" if cfg.role == "sleepy_child" else "child"
    return None  # detached, disabled : pas (encore) dans le réseau


def read_status(ot, cfg: NodeConfig) -> dict:
    """État courant du nœud, lu par la CLI."""
    state = parse_single(ot.command("state"))
    status = {"name": cfg.name, "node_id": cfg.node_id, "state": state, "role": displayed_role(state, cfg)}
    try:
        status["rloc16"] = parse_rloc16(ot.command("rloc16"))
        status["mleid"] = parse_ipv6(ot.command("ipaddr mleid"))
    except (OtError, ValueError):
        status["rloc16"] = None
        status["mleid"] = None
    status["updated_at"] = time.time()
    return status


def write_status(cfg: NodeConfig, status: dict, *, directory: bool = True) -> None:
    """Fichier de santé du conteneur et, pour un nœud capteur, fiche d'annuaire
    dans le volume partagé (lue par le collecteur)."""
    text = json.dumps(status, ensure_ascii=False)
    HEALTH_FILE.write_text(text)
    if not directory:
        return
    cfg.directory.mkdir(parents=True, exist_ok=True)
    path = cfg.directory / f"{cfg.name}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.chmod(0o644)
    os.replace(tmp, path)


def reset_runtime_files() -> None:
    """Le système de fichiers d'un conteneur survit à `docker compose stop` :
    on efface au démarrage l'état de santé et les demandes simctl d'avant."""
    HEALTH_FILE.unlink(missing_ok=True)
    (SIMCTL_DIR / "bad").unlink(missing_ok=True)


def health_ok(max_age_s: float = 20.0) -> tuple[bool, str]:
    """Contrôle de santé : fichier récent et nœud rattaché au réseau."""
    try:
        status = json.loads(HEALTH_FILE.read_text())
    except (OSError, ValueError):
        return False, "pas encore d'état"
    age = time.time() - status.get("updated_at", 0)
    if age > max_age_s:
        return False, f"état trop ancien ({age:.0f} s)"
    if status.get("state") not in ("leader", "router", "child"):
        return False, f"nœud non rattaché (état {status.get('state')})"
    return True, f"{status.get('name')} : {status.get('state')}"


def collector_health_ok(now: float | None = None) -> tuple[bool, str]:
    """Santé du collecteur : boucle vivante, connecté au broker, lecture récente."""
    now = time.time() if now is None else now
    try:
        health = json.loads(COLLECTOR_HEALTH_FILE.read_text())
    except (OSError, ValueError):
        return False, "collecteur : pas encore d'état"
    if now - health.get("updated_at", 0) > 20:
        return False, "collecteur : boucle arrêtée"
    if not health.get("mqtt_connected"):
        return False, "collecteur : pas connecté au broker"
    last_read = health.get("last_read_at")
    if last_read is None or now - last_read > COLLECTOR_READ_MAX_AGE_S:
        return False, "collecteur : aucun nœud lu récemment"
    return True, f"collecteur : dernière lecture il y a {now - last_read:.0f} s"


def gateway_health_ok() -> tuple[bool, str]:
    """Contrôle de santé unique du conteneur de la passerelle."""
    if not WPAN_INTERFACE.exists():
        return False, "interface wpan0 absente"
    ok, message = health_ok()
    if not ok:
        return ok, message
    ok_collector, message_collector = collector_health_ok()
    return ok_collector, f"{message} ; {message_collector}"
