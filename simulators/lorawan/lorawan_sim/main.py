"""Point d'entrée du simulateur LoRaWAN : deux passerelles et trois nœuds, lus dans `lorawan/devices.json`."""

from __future__ import annotations

import asyncio
import json
import signal

from iotcommon.logs import setup_logging
from iotcommon.secrets import read_secret

from . import simctl
from .gateway import Gateway
from .node import PERIOD_S, Node
from .radio import Radio

log = setup_logging("lorawan-sim")

BRIDGE_HOST = "gateway-bridge"
BRIDGE_PORT = 1700


async def run() -> None:
    inventory = json.loads(read_secret("lorawan/devices.json"))

    radio = Radio()
    gateways = [Gateway(g["name"], g["gateway_id"], radio, BRIDGE_HOST, BRIDGE_PORT) for g in inventory["gateways"]]
    nodes = [Node(d["name"], d["dev_eui"], inventory["join_eui"], d["app_key"], radio) for d in inventory["devices"]]
    radio.gateways = gateways
    radio.nodes = nodes

    gateway_tasks = [asyncio.create_task(gw.run(), name=gw.name) for gw in gateways]
    # Nœuds après les passerelles, étalés sur une période pour ne pas émettre ensemble.
    for i, node in enumerate(nodes):
        node.start(initial_delay=3 + i * PERIOD_S / len(nodes))

    server = await simctl.serve(nodes, gateways)
    log.info("simulateur démarré : %d passerelles, %d nœuds", len(gateways), len(nodes))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()

    log.info("arrêt demandé")
    server.close()
    for node in nodes:
        node.stop()
    for task in gateway_tasks:
        task.cancel()
    await asyncio.gather(*gateway_tasks, return_exceptions=True)
    for gw in gateways:
        gw.close()
    log.info("simulateur arrêté")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
