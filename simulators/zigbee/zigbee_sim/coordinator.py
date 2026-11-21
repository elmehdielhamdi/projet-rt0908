"""Coordinateur Zigbee simulé au format Zigbee2MQTT ; un verrou car trois fils l'appellent (boucle, MQTT, simctl)."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from iotcommon.constants import TOPIC_Z2M_BRIDGE_DEVICES, TOPIC_Z2M_BRIDGE_LOGGING

from . import zcl
from .nodes import BAD_TEMPERATURE_C, SensorNode

log = logging.getLogger("zigbee-sim")

PublishFn = Callable[[str, str, bool], None]


def compact_json(data) -> str:
    """JSON compact, sans espace, comme `JSON.stringify` dans Zigbee2MQTT."""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


BASE_TOPIC = "zigbee2mqtt"
ONLINE = compact_json({"state": "online"})
OFFLINE = compact_json({"state": "offline"})


def format_last_seen(moment: datetime) -> str:
    """ISO 8601 à la milliseconde, en UTC."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class Coordinator:
    def __init__(
        self,
        nodes: list[SensorNode],
        publish: PublishFn,
        *,
        period_s: float,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        is_connected: Callable[[], bool] = lambda: True,
    ):
        self.nodes = {n.name: n for n in nodes}
        self._publish = publish
        self.period_s = period_s
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._is_connected = is_connected
        self._lock = threading.RLock()
        self._last_wall: dict[str, datetime] = {}

        start = monotonic()
        for node in nodes:
            node.next_report_at = start + node.spec.phase_s

    def on_connected(self) -> None:
        """Après chaque connexion au broker : republie les messages retenus."""
        with self._lock:
            self._publish(TOPIC_Z2M_BRIDGE_DEVICES, compact_json(self.bridge_devices()), True)
            for node in self.nodes.values():
                self._publish_availability(node)
        log.info("messages retenus publiés : bridge/devices et disponibilité des %d nœuds", len(self.nodes))

    def _publish_availability(self, node: SensorNode) -> None:
        self._publish(f"{BASE_TOPIC}/{node.name}/availability", ONLINE if node.running else OFFLINE, True)

    def _bridge_log(self, level: str, message: str) -> None:
        self._publish(TOPIC_Z2M_BRIDGE_LOGGING, compact_json({"level": level, "message": message, "namespace": "z2m"}), False)

    def _next_last_seen(self, node: SensorNode) -> str:
        """Horodatage strictement croissant par nœud : `last_seen` sert d'identifiant de message."""
        moment = self._wall_clock()
        previous = self._last_wall.get(node.name)
        if previous is not None and moment <= previous:
            moment = previous + timedelta(milliseconds=1)
        self._last_wall[node.name] = moment
        return format_last_seen(moment)

    def publish_state(self, node: SensorNode) -> str:
        """Fait mesurer le nœud, convertit ses attributs bruts et publie l'état."""
        node.measure()
        raw = node.read_attributes([m.attribute for m in zcl.MEASUREMENTS.values()])
        state = zcl.raw_to_state(raw)
        state["linkquality"] = node.link_quality()
        state["last_seen"] = self._next_last_seen(node)
        payload = compact_json(state)
        self._publish(f"{BASE_TOPIC}/{node.name}", payload, False)
        node.last_payload = payload
        node.last_seen = state["last_seen"]
        return payload

    def tick(self) -> None:
        """Publie l'état des nœuds dont l'émission est due."""
        with self._lock:
            now = self._monotonic()
            for node in self.nodes.values():
                if now < node.next_report_at:
                    continue
                node.next_report_at += self.period_s
                if node.next_report_at <= now:  # retard important (machine suspendue…)
                    node.next_report_at = now + self.period_s
                if node.can_report(now):
                    node.on_wake(now)
                    payload = self.publish_state(node)
                    log.info("%s : état publié %s", node.name, payload)

    def handle_message(self, topic: str, payload: bytes) -> None:
        """Seul `zigbee2mqtt/{nom}/get` est attendu."""
        parts = topic.split("/")
        if len(parts) == 3 and parts[0] == BASE_TOPIC and parts[2] == "get":
            self.handle_get(parts[1], payload)
        else:
            log.warning("message ignoré sur %s", topic)

    def handle_get(self, name: str, payload: bytes) -> None:
        with self._lock:
            node = self.nodes.get(name)
            if node is None:
                log.warning("lecture demandée pour un nœud inconnu : %s", name)
                return
            try:
                request = json.loads(payload)
            except ValueError:
                request = None
            if not isinstance(request, dict):
                log.warning("%s : demande de lecture illisible ignorée", name)
                return

            props = [p for p in request if p in zcl.MEASUREMENTS]
            if not props:
                return

            now = self._monotonic()
            if node.is_awake(now):
                payload_out = self.publish_state(node)
                log.info("%s : lecture de %s réussie, état publié %s", name, ", ".join(props), payload_out)
            else:
                # Nœud endormi ou arrêté : trame non acquittée, une erreur par propriété comme Zigbee2MQTT.
                for prop in props:
                    message = zcl.read_failure_message(name, node.spec.nwk, prop)
                    self._bridge_log("error", message)
                log.info("%s : lecture de %s échouée (%s)", name, ", ".join(props), node.state_label(now))

    def bridge_devices(self) -> list[dict]:
        return [self._device_entry(node) for node in self.nodes.values()]

    def _device_entry(self, node: SensorNode) -> dict:
        spec = node.spec
        return {
            "ieee_address": spec.ieee_address,
            "type": "EndDevice",
            "network_address": spec.nwk,
            "supported": True,
            "disabled": False,
            "friendly_name": spec.name,
            "endpoints": {
                str(zcl.ENDPOINT): {
                    "bindings": [],
                    "clusters": {"input": [zcl.CLUSTERS[c] for c in zcl.SENSOR_INPUT_CLUSTERS], "output": []},
                    "scenes": [],
                }
            },
        }

    def execute(self, args: list[str]) -> tuple[bool, str]:
        """Exécute une commande `simctl`. Renvoie (acceptée, message)."""
        if not args:
            return False, "action manquante"
        action, rest = args[0], args[1:]
        with self._lock:
            if action == "status":
                return True, self.status_text()
            if action == "health":
                return (True, "connecté au broker") if self._is_connected() else (False, "non connecté au broker")
            handler = {
                "stop": self._cmd_stop,
                "start": self._cmd_start,
                "sleep": self._cmd_sleep,
                "wake": self._cmd_wake,
                "duplicate": self._cmd_duplicate,
                "bad": self._cmd_bad,
            }.get(action)
            if handler is None:
                return False, f"action inconnue : {action}"
            if not rest:
                return False, f"usage : simctl {action} <nœud>"
            node = self.nodes.get(rest[0])
            if node is None:
                return False, f"nœud inconnu : {rest[0]} (nœuds : {', '.join(self.nodes)})"
            ok, message = handler(node, rest[1:])
            log.info("simctl %s : %s", " ".join(args), message)
            return ok, message

    def _cmd_stop(self, node: SensorNode, _args) -> tuple[bool, str]:
        node.running = False
        self._publish_availability(node)
        return True, f"{node.name} arrêté : plus aucune publication, disponibilité offline"

    def _cmd_start(self, node: SensorNode, _args) -> tuple[bool, str]:
        if node.running:
            return True, f"{node.name} déjà en marche"
        now = self._monotonic()
        node.running = True
        node.forced_sleep_until = None
        self._publish_availability(node)
        node.on_wake(now)
        self.publish_state(node)
        node.next_report_at = now + self.period_s
        return True, f"{node.name} relancé : disponibilité online, état publié"

    def _cmd_sleep(self, node: SensorNode, args) -> tuple[bool, str]:
        try:
            seconds = float(args[0])
        except (IndexError, ValueError):
            return False, "usage : simctl sleep <nœud> <secondes>"
        if seconds <= 0:
            return False, "la durée doit être positive"
        node.force_sleep(self._monotonic(), seconds)
        return True, f"{node.name} endormi pour {seconds:g} s : ni publication ni lecture possible"

    def _cmd_wake(self, node: SensorNode, _args) -> tuple[bool, str]:
        if not node.running:
            return False, f"{node.name} est arrêté : utilisez start"
        now = self._monotonic()
        node.wake(now)
        self.publish_state(node)
        detail = f"fenêtre d'éveil de {node.awake_window_s:g} s ouverte" if node.sleepy else "toujours éveillé"
        return True, f"{node.name} réveillé, état publié ({detail})"

    def _cmd_duplicate(self, node: SensorNode, _args) -> tuple[bool, str]:
        if node.last_payload is None:
            return False, f"{node.name} n'a encore rien publié"
        self._publish(f"{BASE_TOPIC}/{node.name}", node.last_payload, False)
        return True, f"dernier état de {node.name} republié à l'identique (last_seen {node.last_seen})"

    def _cmd_bad(self, node: SensorNode, _args) -> tuple[bool, str]:
        node.bad_pending = True
        return True, f"prochaine mesure publiée par {node.name} hors plage (température {BAD_TEMPERATURE_C} °C)"

    def status_text(self) -> str:
        now = self._monotonic()
        return "\n".join(f"{n.name} : {n.state_label(now)}, dernier last_seen {n.last_seen or '-'}"
                         for n in self.nodes.values())
