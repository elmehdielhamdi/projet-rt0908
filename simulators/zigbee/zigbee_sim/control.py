"""Canal de commande local entre `simctl` et le simulateur.

Mécanisme : une socket Unix (un fichier dans le conteneur, invisible depuis le
réseau). `simctl` s'y connecte, envoie une ligne JSON avec ses arguments, par
exemple `["sleep", "zb-02", "60"]`, et reçoit une ligne JSON
`{"ok": true, "message": "..."}`. Une connexion = une commande.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import threading
from typing import Callable

log = logging.getLogger("zigbee-sim")

DEFAULT_SOCKET = "/tmp/zigbee-sim.sock"
MAX_REQUEST = 4096

Executor = Callable[[list[str]], tuple[bool, str]]


def socket_path() -> str:
    return os.environ.get("ZB_CONTROL_SOCKET", DEFAULT_SOCKET)


class ControlServer:
    """Serveur de commandes : exécute chaque commande reçue avec `executor`."""

    def __init__(self, executor: Executor, path: str | None = None):
        self.path = path or socket_path()
        executor_ref = executor

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    args = json.loads(self.rfile.readline(MAX_REQUEST))
                    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                        raise ValueError
                    ok, message = executor_ref(args)
                except ValueError:
                    ok, message = False, "requête illisible"
                except Exception:  # une commande fautive ne doit pas arrêter le serveur
                    log.exception("erreur pendant une commande simctl")
                    ok, message = False, "erreur interne, voir les journaux du service"
                reply = json.dumps({"ok": ok, "message": message}, ensure_ascii=False) + "\n"
                self.wfile.write(reply.encode("utf-8"))

        # Une socket restée d'une exécution précédente empêcherait le démarrage.
        if os.path.exists(self.path):
            os.unlink(self.path)
        self._server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="simctl", daemon=True)

    def start(self) -> None:
        self._thread.start()
        log.info("commandes simctl acceptées sur %s", self.path)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def send_command(args: list[str], path: str | None = None, timeout: float = 5.0) -> tuple[bool, str]:
    """Côté `simctl` : envoie une commande au simulateur et renvoie sa réponse."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path or socket_path())
        sock.sendall((json.dumps(args) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data)
    return bool(reply["ok"]), str(reply["message"])
