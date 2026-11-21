"""Commande `simctl` du simulateur Zigbee (socket Unix) ; les commandes sont dans `Coordinator.execute`."""

import os
import socket
import socketserver
import sys
import threading

SOCKET = "/tmp/zigbee-sim.sock"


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


def serve(execute) -> None:
    """Serveur dans son propre fil : une connexion = une commande."""

    class Reponse(socketserver.StreamRequestHandler):
        def handle(self):
            ok, message = execute(self.rfile.readline().decode().split())
            self.wfile.write(f"{'ok' if ok else 'non'}\n{message}\n".encode())

    if os.path.exists(SOCKET):  # socket restée d'une exécution précédente
        os.unlink(SOCKET)
    serveur = socketserver.ThreadingUnixStreamServer(SOCKET, Reponse)
    threading.Thread(target=serveur.serve_forever, name="simctl", daemon=True).start()
