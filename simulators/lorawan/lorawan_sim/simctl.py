"""Commande `simctl` du simulateur LoRaWAN (contrat, section 9).

    docker compose exec lorawan-sim simctl stop lora-01
    docker compose exec lorawan-sim simctl start lora-01
    docker compose exec lorawan-sim simctl replay lora-01
    docker compose exec lorawan-sim simctl bad lora-01
    docker compose exec lorawan-sim simctl gateway-stop gw-02
    docker compose exec lorawan-sim simctl gateway-start gw-02
    docker compose exec lorawan-sim simctl status

Code de retour : 0 si l'action est acceptée, 1 si elle est refusée, 2 en cas
d'erreur d'usage, 3 si le simulateur ne répond pas.
"""

from __future__ import annotations

import json
import socket
import sys

from .control import SOCKET_PATH

ACTIONS_WITH_TARGET = ("stop", "start", "replay", "bad", "gateway-stop", "gateway-start")
ACTIONS_WITHOUT_TARGET = ("status", "health")
USAGE = ("usage : simctl {stop|start|replay|bad} <nœud> | simctl {gateway-stop|gateway-start} <passerelle> "
         "| simctl status | simctl health")


def _print_status(status: dict) -> None:
    print(f"{'nœud':<9} {'état':<11} {'DevEUI':<17} {'DevAddr':<9} {'FCnt':>5} {'dernière trame':>15}")
    for n in status["nodes"]:
        age = "" if n["last_uplink_age_s"] is None else f"il y a {n['last_uplink_age_s']:.0f} s"
        fcnt = "" if n["last_fcnt_up"] is None else str(n["last_fcnt_up"])
        print(f"{n['name']:<9} {n['state']:<11} {n['dev_eui']:<17} {n['dev_addr'] or '':<9} {fcnt:>5} {age:>15}")
    print()
    print(f"{'passerelle':<11} {'état':<8} {'enregistrée':<12} {'reçues':>7} {'émises':>7}")
    for g in status["gateways"]:
        print(f"{g['name']:<11} {'marche' if g['active'] else 'arrêt':<8} {'oui' if g['registered'] else 'non':<12} "
              f"{g['rx_frames']:>7} {g['tx_frames']:>7}")


def _health(response: dict) -> int:
    """Sain si le simulateur répond et si une passerelle en marche est enregistrée auprès du pont.

    Des passerelles toutes arrêtées volontairement (`gateway-stop`) ne rendent pas le service malade.
    """
    if not response["ok"]:
        print("simulateur en erreur", file=sys.stderr)
        return 1
    active = [g for g in response["message"]["gateways"] if g["active"]]
    registered = [g["name"] for g in active if g["registered"]]
    if active and not registered:
        print("aucune passerelle enregistrée auprès du pont", file=sys.stderr)
        return 1
    print("passerelles enregistrées : " + (", ".join(registered) or "aucune en marche"))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or (args[0] in ACTIONS_WITH_TARGET and len(args) != 2) or (
            args[0] in ACTIONS_WITHOUT_TARGET and len(args) != 1) or (
            args[0] not in ACTIONS_WITH_TARGET + ACTIONS_WITHOUT_TARGET):
        print(USAGE, file=sys.stderr)
        return 2
    action = args[0]
    # `health` (contrôle de santé du conteneur) lit le même état que `status`.
    request = {"action": "status" if action == "health" else action, "target": args[1] if len(args) > 1 else None}

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(SOCKET_PATH)
            sock.sendall(json.dumps(request).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError as exc:
        print(f"simulateur injoignable ({exc})", file=sys.stderr)
        return 3

    response = json.loads(data)
    if action == "health":
        return _health(response)
    if request["action"] == "status" and response["ok"]:
        _print_status(response["message"])
    else:
        print(response["message"], file=sys.stdout if response["ok"] else sys.stderr)
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
