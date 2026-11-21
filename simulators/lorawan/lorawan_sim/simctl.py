"""Commande `simctl` du simulateur LoRaWAN (socket Unix) ; réponse : « ok » ou « non », puis le message."""

import asyncio
import logging
import os
import socket
import sys

log = logging.getLogger("lorawan-sim.simctl")

SOCKET = "/tmp/lorawan-sim.sock"


def main() -> int:
    """Client : envoie la commande et affiche la réponse."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(SOCKET)
            sock.sendall((" ".join(sys.argv[1:]) + "\n").encode())
            reponse = sock.makefile(encoding="utf-8").read()
    except OSError as exc:
        print(f"simulateur injoignable ({exc})", file=sys.stderr)
        return 1
    statut, _, message = reponse.partition("\n")
    print(message.rstrip("\n"), file=sys.stdout if statut == "ok" else sys.stderr)
    return 0 if statut == "ok" else 1


async def serve(nodes: list, gateways: list) -> asyncio.AbstractServer:
    """Serveur : une connexion = une commande."""
    nodes = {n.name: n for n in nodes}
    gateways = {g.name: g for g in gateways}

    async def repondre(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ligne = (await reader.readline()).decode().strip()
        ok, message = executer(ligne.split(), nodes, gateways)
        if not ligne.startswith(("status", "health")):  # health tourne toutes les 15 s
            log.info("simctl %s : %s", ligne, message)
        writer.write(f"{'ok' if ok else 'non'}\n{message}\n".encode())
        await writer.drain()
        writer.close()

    if os.path.exists(SOCKET):  # socket restée d'une exécution précédente
        os.unlink(SOCKET)
    return await asyncio.start_unix_server(repondre, path=SOCKET)


def executer(mots: list[str], nodes: dict, gateways: dict) -> tuple[bool, str]:
    """Renvoie (acceptée, message)."""
    action, cible = (mots + ["", ""])[:2]

    if action == "status":
        return True, "\n".join([ligne_noeud(n) for n in nodes.values()] + [ligne_passerelle(g) for g in gateways.values()])

    if action == "health":  # des passerelles arrêtées exprès ne rendent pas le service malade
        enregistrees = [g.name for g in gateways.values() if g.active and g._link_up]
        if any(g.active for g in gateways.values()) and not enregistrees:
            return False, "aucune passerelle enregistrée auprès du pont"
        return True, "passerelles enregistrées : " + (", ".join(enregistrees) or "aucune en marche")

    if action in ("stop", "start", "replay", "bad"):
        node = nodes.get(cible)
        if node is None:
            return False, f"nœud inconnu : {cible} (attendu : {', '.join(nodes)})"
        if action == "stop":
            return True, f"{node.name} arrêté" if node.stop() else f"{node.name} était déjà arrêté"
        if action == "start":
            return True, f"{node.name} démarré, activation OTAA en cours" if node.start() else f"{node.name} était déjà en marche"
        if action == "replay":
            return node.replay()
        node.bad_next = True
        return True, f"{node.name} : la prochaine mesure sera hors plage"

    if action in ("gateway-stop", "gateway-start"):
        gw = gateways.get(cible)
        if gw is None:
            return False, f"passerelle inconnue : {cible} (attendu : {', '.join(gateways)})"
        gw.active = action == "gateway-start"
        return True, f"{gw.name} {'démarrée' if gw.active else 'arrêtée'}"

    return False, f"action inconnue : {action}"


def ligne_noeud(n) -> str:
    s = n.session
    return f"{n.name} : {n.state}" + (f", DevAddr {s.dev_addr}, prochain FCnt {s.fcnt_up}" if s else "")


def ligne_passerelle(g) -> str:
    return (f"{g.name} : {g.rx_frames} trames reçues, {g.tx_frames} émises, "
            f"{'en marche' if g.active else 'arrêtée'}, {'' if g._link_up else 'non '}enregistrée auprès du pont")
