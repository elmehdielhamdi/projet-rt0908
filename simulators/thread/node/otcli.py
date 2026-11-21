"""Pilotage de la CLI OpenThread : nœud simulé (sous-processus) ou ot-daemon (via ot-ctl)."""

from __future__ import annotations

import queue
import re
import subprocess
import threading
import time
from typing import Callable, Sequence

PROMPT = "> "
ERROR_RE = re.compile(r"^Error (\d+): ?(.*)$")
# Lignes que la CLI imprime à tout moment (CoAP) : elles ne font pas partie des réponses.
ASYNC_PREFIXES = (
    "coap request from",
    "coap response sent",
    "coap response from",
    "coap send response error",
    "coap receive response error",
    "coap notification delivery error",
)


class OtError(Exception):
    def __init__(self, command: str, code: int, message: str):
        super().__init__(f"« {command} » : erreur {code} ({message})")
        self.command = command
        self.code = code
        self.message = message


class OtTimeout(Exception):
    """Pas de `Done` ni d'`Error` dans le délai imparti."""


def strip_prompt(line: str) -> str:
    while line.startswith(PROMPT):
        line = line[len(PROMPT):]
    if line == ">":
        return ""
    return line


def is_async_line(line: str) -> bool:
    return line.startswith(ASYNC_PREFIXES)


def parse_response(command: str, lines: Sequence[str]) -> list[str] | None:
    """Lignes utiles si la réponse finit par `Done`, OtError si `Error`, None si incomplète."""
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


def parse_single(lines: Sequence[str]) -> str:
    if not lines:
        raise ValueError("réponse vide")
    return lines[0].strip()


def parse_ipv6(lines: Sequence[str]) -> str:
    import ipaddress

    return str(ipaddress.IPv6Address(parse_single(lines)))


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
        self._lines: queue.Queue[tuple[str, int]] = queue.Queue()
        self._lock = threading.Lock()
        # Une ligne « coap request from … » = une lecture CoAP servie par le nœud.
        self.requests_served = 0
        # Compteur au `Done` de la dernière commande. La CLI écrit dans l'ordre :
        # après `coap set X`, X a été lue si et seulement si requests_served > reads_at_done.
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
        if not self.alive():
            return
        assert self.proc is not None
        self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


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
