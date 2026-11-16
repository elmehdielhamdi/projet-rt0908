"""Commande `simctl` du simulateur Zigbee (contrat, section 9).

    docker compose exec zigbee-sim simctl <action> [nœud] [arguments]

Code de retour : 0 si l'action est acceptée, 1 si elle est refusée,
2 si le simulateur est injoignable.
"""

from __future__ import annotations

import sys

from .control import send_command

USAGE = """usage : simctl <action> [nœud] [arguments]

actions :
  stop <nœud>                arrête le nœud (plus de publication, disponibilité offline)
  start <nœud>               relance le nœud
  sleep <nœud> <secondes>    sommeil forcé : ni publication ni lecture pendant cette durée
  wake <nœud>                fin du sommeil forcé, réveil immédiat et publication
  duplicate <nœud>           republie à l'identique le dernier état (même last_seen)
  bad <nœud>                 la prochaine mesure publiée sera hors plage
  status                     état des nœuds
  health                     0 si le simulateur tourne et est connecté au broker

nœuds : zb-01 (toujours éveillé), zb-02 et zb-03 (endormis par périodes)"""


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if args else 1
    try:
        ok, message = send_command(args)
    except (OSError, ValueError) as exc:
        print(f"simulateur injoignable : {exc}", file=sys.stderr)
        return 2
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
