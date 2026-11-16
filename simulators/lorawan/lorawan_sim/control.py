"""Serveur de commandes du simulateur, utilisé par `simctl` (contrat, section 9).

Échange sur un socket Unix local au conteneur : une ligne JSON par requête
({"action": "stop", "target": "lora-01"}), une ligne JSON par réponse
({"ok": true, "message": "..."}).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

from .gateway import Gateway
from .node import Node

log = logging.getLogger("lorawan-sim.control")

SOCKET_PATH = os.environ.get("TP_SIMCTL_SOCKET", "/tmp/lorawan-sim.sock")


class Controller:
    def __init__(self, nodes: list[Node], gateways: list[Gateway]) -> None:
        self.nodes = {n.name: n for n in nodes}
        self.gateways = {g.name: g for g in gateways}

    def execute(self, action: str, target: str | None) -> tuple[bool, object]:
        if action == "status":
            return True, {
                "nodes": [n.status() for n in self.nodes.values()],
                "gateways": [g.status() for g in self.gateways.values()],
            }

        if action in ("stop", "start", "replay", "bad"):
            node = self.nodes.get(target or "")
            if node is None:
                return False, f"nœud inconnu : {target} (attendu : {', '.join(self.nodes)})"
            if action == "stop":
                return (True, f"{node.name} arrêté") if node.stop() else (True, f"{node.name} était déjà arrêté")
            if action == "start":
                if node.start():
                    log.info("%s : démarré par simctl", node.name)
                    return True, f"{node.name} démarré, activation OTAA en cours"
                return True, f"{node.name} était déjà en marche"
            if action == "replay":
                return node.replay()
            node.bad_next = True
            log.info("%s : la prochaine mesure sera hors plage", node.name)
            return True, f"{node.name} : la prochaine mesure sera hors plage"

        if action in ("gateway-stop", "gateway-start"):
            gw = self.gateways.get(target or "")
            if gw is None:
                return False, f"passerelle inconnue : {target} (attendu : {', '.join(self.gateways)})"
            gw.active = action == "gateway-start"
            log.info("%s : %s par simctl", gw.name, "démarrée" if gw.active else "arrêtée")
            return True, f"{gw.name} {'démarrée' if gw.active else 'arrêtée'}"

        return False, f"action inconnue : {action}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            request = json.loads(line)
            ok, message = self.execute(str(request.get("action", "")), request.get("target"))
        except Exception as exc:  # requête mal formée : on répond quand même
            ok, message = False, f"requête invalide ({exc})"
        writer.write(json.dumps({"ok": ok, "message": message}, ensure_ascii=False).encode() + b"\n")
        try:
            await writer.drain()
        finally:
            writer.close()

    async def serve(self) -> asyncio.AbstractServer:
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)
        return await asyncio.start_unix_server(self._handle, path=SOCKET_PATH)
