"""Code commun aux nœuds Thread et à la passerelle : configuration, radio, dataset, rôles, annuaire."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from otcli import OtError, parse_ipv6, parse_single

log = logging.getLogger("thread")

# Un FTD peut devenir routeur ou Leader ; un MTD reste un terminal (child).
ROLES = ("leader", "router", "child", "sleepy_child", "gateway")
FTD_ROLES = ("leader", "router")

# Réveil du terminal endormi toutes les 3 s : reste sous le délai d'interrogation de 10 s.
DEFAULT_POLL_PERIOD_MS = 3000

# Fiche d'annuaire réécrite toutes les 5 s ; sans mise à jour depuis 15 s, nœud absent.
STATUS_PERIOD_S = 5.0

HEALTH_FILE = Path("/tmp/tp-thread-health.json")
WPAN_INTERFACE = Path("/sys/class/net/wpan0")
SIMCTL_DIR = Path("/tmp/tp-simctl")


@dataclass(frozen=True)
class NodeConfig:
    name: str
    node_id: int  # identifiant de la radio simulée, unique sur tout le réseau radio
    role: str
    state_dir: Path  # volume partagé
    radio_subnet: str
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
        state_dir=Path("/var/lib/tp-thread"),
        radio_subnet=os.environ["THREAD_RADIO_SUBNET"],
        poll_period_ms=int(os.environ.get("THREAD_POLL_PERIOD_MS", DEFAULT_POLL_PERIOD_MS)),
    )


def local_ipv4_addresses() -> list[tuple[str, ipaddress.IPv4Interface]]:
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


def choose_radio_address(addresses: list[tuple[str, ipaddress.IPv4Interface]], subnet: str) -> str:
    """Adresse de la radio simulée (option -L), choisie par sous-réseau : la passerelle en a deux."""
    network = ipaddress.IPv4Network(subnet)
    for _iface, addr in addresses:
        if addr.ip in network:
            return str(addr.ip)
    raise RuntimeError(f"aucune adresse du conteneur dans le sous-réseau radio {subnet}")


def active_dataset(ot) -> str | None:
    try:
        return parse_single(ot.command("dataset active -x")).lower()
    except OtError as exc:
        if exc.message == "NotFound" or exc.code == 23:
            return None
        raise


def ensure_dataset(ot, cfg: NodeConfig, forms_network: bool, stop_requested) -> None:
    """Le Leader crée le dataset dans le volume partagé ; les autres l'attendent puis l'appliquent."""
    current = active_dataset(ot)
    if not cfg.dataset_file.exists() and forms_network:
        if current is None:
            log.info("création d'un nouveau réseau Thread (clé réseau aléatoire)")
            ot.command("dataset init new")
            ot.command("dataset commit active")
            current = active_dataset(ot)
        # Fichier temporaire puis renommage : personne ne lit un fichier à moitié écrit.
        cfg.network_dir.mkdir(parents=True, exist_ok=True)
        tmp = cfg.dataset_file.with_suffix(".tmp")
        tmp.write_text(current + "\n")
        os.replace(tmp, cfg.dataset_file)
        log.info("paramètres du réseau enregistrés dans le volume partagé")

    waited = 0
    while not cfg.dataset_file.exists():
        if stop_requested():
            raise SystemExit(0)
        if waited % 10 == 0:
            log.info("en attente des paramètres du réseau (créés par le Leader)")
        time.sleep(1)
        waited += 1

    shared = cfg.dataset_file.read_text().strip().lower()
    if current != shared:
        ot.command(f"dataset set active {shared}")
        log.info("paramètres du réseau appliqués")
    else:
        log.info("paramètres du réseau déjà présents (réglages conservés)")


def role_commands(cfg: NodeConfig) -> list[str]:
    """Réglages OpenThread du rôle voulu, appliqués avant `thread start`."""
    if cfg.role == "leader":
        return []  # th-01 forme le réseau et en devient le Leader
    if cfg.role == "router":
        # routerselectionjitter 1 : routeur en ~1 s au lieu d'attendre jusqu'à 120 s.
        return ["routerselectionjitter 1"]
    if cfg.role == "child":
        # mode rn : récepteur toujours allumé, données réseau complètes.
        # childtimeout 30 : perte du parent détectée en moins de 30 s (240 s par défaut).
        return ["mode rn", "childtimeout 30"]
    if cfg.role == "sleepy_child":
        # mode - : récepteur éteint entre deux réveils (terminal endormi).
        # pollperiod : il interroge son parent à cette période pour récupérer ses trames.
        return ["mode -", f"pollperiod {cfg.poll_period_ms}"]
    if cfg.role == "gateway":
        # routereligible disable : FTD jamais routeur, pour garder la topologie voulue.
        return ["routereligible disable", "mode rdn"]
    raise ValueError(cfg.role)


def displayed_role(state: str, cfg: NodeConfig) -> str | None:
    """Rôle affiché d'après l'état OpenThread (`state`)."""
    if state in ("leader", "router"):
        return state
    if state == "child":
        return "sleepy_child" if cfg.role == "sleepy_child" else "child"
    return None  # detached, disabled : pas (encore) dans le réseau


def read_status(ot, cfg: NodeConfig) -> dict:
    state = parse_single(ot.command("state"))
    status = {"name": cfg.name, "node_id": cfg.node_id, "state": state, "role": displayed_role(state, cfg)}
    try:
        status["mleid"] = parse_ipv6(ot.command("ipaddr mleid"))
    except (OtError, ValueError):
        status["mleid"] = None
    status["updated_at"] = time.time()
    return status


def write_status(cfg: NodeConfig, status: dict, *, directory: bool = True) -> None:
    """Fichier de santé et, pour un capteur, fiche d'annuaire lue par le collecteur."""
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
    """Efface les demandes simctl restées sur le disque du conteneur, qui survit à un arrêt."""
    (SIMCTL_DIR / "bad").unlink(missing_ok=True)


def health_ok(max_age_s: float = 20.0) -> tuple[bool, str]:
    """Santé : état récent et nœud rattaché au réseau."""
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


def gateway_health_ok() -> tuple[bool, str]:
    """Comme health_ok, avec en plus l'interface wpan0 présente."""
    if not WPAN_INTERFACE.exists():
        return False, "interface wpan0 absente"
    return health_ok()
