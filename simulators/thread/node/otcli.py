"""Pilotage de la ligne de commande OpenThread (CLI).

Deux façons de parler à un nœud OpenThread, avec la même interface `command()` :

- `CliProcess` : un nœud simulé `ot-cli-ftd` / `ot-cli-mtd`, lancé comme
  sous-processus. On écrit les commandes sur son entrée standard et on lit les
  réponses sur sa sortie standard. Attention : le nœud s'arrête dès que son
  entrée standard est fermée (fin de fichier), il faut donc la garder ouverte
  pendant toute la vie du nœud.
- `OtCtl` : le nœud hôte `ot-daemon` de la passerelle, interrogé par l'outil
  `ot-ctl` (une exécution par commande, via le socket Unix du démon).

Une réponse de la CLI se termine toujours par `Done` (succès) ou par
`Error <code>: <message>` (échec). Les lignes asynchrones (par exemple
« coap request from … » quand un client lit la ressource CoAP) peuvent
arriver à tout moment : elles sont transmises à un rappel et ne font pas
partie de la réponse.
"""

from __future__ import annotations

import queue
import re
import subprocess
import threading
import time
from typing import Callable, Sequence

PROMPT = "> "
ERROR_RE = re.compile(r"^Error (\d+): ?(.*)$")
# Préfixes des lignes que le serveur et le client CoAP de la CLI impriment
# d'eux-mêmes, hors de toute commande (src/cli/cli_coap.cpp).
ASYNC_PREFIXES = (
    "coap request from",
    "coap response sent",
    "coap response from",
    "coap send response error",
    "coap receive response error",
    "coap notification delivery error",
)


class OtError(Exception):
    """Une commande OpenThread a répondu `Error <code>: <message>`."""

    def __init__(self, command: str, code: int, message: str):
        super().__init__(f"« {command} » : erreur {code} ({message})")
        self.command = command
        self.code = code
        self.message = message


class OtTimeout(Exception):
    """Pas de `Done` ni d'`Error` dans le délai imparti."""


def strip_prompt(line: str) -> str:
    """Retire l'invite `> ` (éventuellement répétée) en tête de ligne."""
    while line.startswith(PROMPT):
        line = line[len(PROMPT):]
    if line == ">":
        return ""
    return line


def is_async_line(line: str) -> bool:
    return line.startswith(ASYNC_PREFIXES)


def parse_response(command: str, lines: Sequence[str]) -> list[str] | None:
    """Analyse les lignes reçues après l'envoi de `command`.

    Renvoie la liste des lignes utiles si la réponse est complète (`Done`),
    lève `OtError` si elle se termine par une erreur, et renvoie `None` si la
    réponse n'est pas encore complète. L'écho de la commande et les lignes
    vides sont ignorés.
    """
    body: list[str] = []
    echo_skipped = False
    for raw in lines:
        line = strip_prompt(raw.rstrip("\r\n")).strip()
        if not line:
            continue
        if not echo_skipped and line == command.strip():
            echo_skipped = True
            continue
        if line == "Done":
            return body
        match = ERROR_RE.match(line)
        if match:
            raise OtError(command, int(match.group(1)), match.group(2))
        body.append(line)
    return None


# --------------------------------------------------------------- interprétation


def parse_single(lines: Sequence[str]) -> str:
    """Première ligne d'une réponse à une valeur (`state`, `rloc16`, …)."""
    if not lines:
        raise ValueError("réponse vide")
    return lines[0].strip()


def parse_rloc16(lines: Sequence[str]) -> str:
    """`rloc16` répond par exemple `8c02` ou `0x8c02` : on normalise en `0x8c02`."""
    value = parse_single(lines).lower()
    if value.startswith("0x"):
        value = value[2:]
    return f"0x{int(value, 16):04x}"


def parse_ipv6(lines: Sequence[str]) -> str:
    """Adresse IPv6 renvoyée par `ipaddr mleid`, avec contrôle de format."""
    import ipaddress

    return str(ipaddress.IPv6Address(parse_single(lines)))


# --------------------------------------------------------------- nœud simulé


class CliProcess:
    """Un nœud OpenThread simulé lancé comme sous-processus."""

    def __init__(
        self,
        argv: Sequence[str],
        cwd: str,
        on_async_line: Callable[[str], None] | None = None,
    ):
        self.argv = list(argv)
        self.cwd = cwd
        self.on_async_line = on_async_line
        self.proc: subprocess.Popen[str] | None = None
        # Chaque ligne reçue est mise en file avec le nombre de lectures CoAP
        # servies au moment où elle a été lue (voir `reads_at_done`).
        self._lines: queue.Queue[tuple[str, int]] = queue.Queue()
        self._lock = threading.Lock()
        # Nombre de lectures CoAP servies par le nœud (lignes « coap request
        # from … »), compté par le fil de lecture.
        self.requests_served = 0
        # Valeur de ce compteur quand le `Done` de la dernière commande a été
        # lu. La CLI traite les commandes et la radio dans une seule boucle et
        # écrit sur sa sortie dans l'ordre : une lecture servie AVANT la
        # commande apparaît avant son `Done`, une lecture servie APRÈS, après.
        # Après `coap set X`, la mesure X a donc été servie si et seulement si
        # `requests_served > reads_at_done`.
        self.reads_at_done = 0

    def start(self) -> None:
        self.proc = subprocess.Popen(
            self.argv,
            cwd=self.cwd,
            stdin=subprocess.PIPE,  # gardée ouverte : sa fermeture arrêterait le nœud
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._read_loop, name="ot-cli-reader", daemon=True).start()

    def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = strip_prompt(raw.rstrip("\r\n")).strip()
            if is_async_line(line):
                if line.startswith("coap request from"):
                    self.requests_served += 1
                if self.on_async_line is not None:
                    self.on_async_line(line)
                continue
            self._lines.put((line, self.requests_served))

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def command(self, command: str, timeout: float = 5.0) -> list[str]:
        """Envoie une commande et attend sa réponse complète."""
        if not self.alive():
            raise OtTimeout("le processus du nœud est arrêté")
        assert self.proc is not None and self.proc.stdin is not None
        with self._lock:
            # Les restes d'une commande précédente (expirée) sont jetés.
            while not self._lines.empty():
                self._lines.get_nowait()
            self.proc.stdin.write(command + "\n")
            self.proc.stdin.flush()
            received: list[str] = []
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OtTimeout(f"pas de réponse à « {command} »")
                try:
                    line, reads = self._lines.get(timeout=remaining)
                except queue.Empty:
                    continue
                received.append(line)
                result = parse_response(command, received)
                if result is not None:
                    self.reads_at_done = reads
                    return result

    def stop(self, timeout: float = 5.0) -> None:
        """Arrêt propre : SIGTERM (le nœud le gère), puis SIGKILL si besoin."""
        if not self.alive():
            return
        assert self.proc is not None
        self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


# --------------------------------------------------------------- nœud hôte


class OtCtl:
    """Le nœud hôte `ot-daemon`, piloté par `ot-ctl` (une exécution par commande)."""

    def __init__(self, interface: str = "wpan0"):
        self.interface = interface

    def command(self, command: str, timeout: float = 5.0) -> list[str]:
        try:
            done = subprocess.run(
                ["ot-ctl", "-I", self.interface, *command.split()],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise OtTimeout(f"pas de réponse à « {command} »") from exc
        lines = (done.stdout + done.stderr).splitlines()
        result = parse_response(command, lines)
        if result is None:
            raise OtTimeout(f"réponse incomplète à « {command} » : {lines[-3:]}")
        return result
