"""Paquets du protocole UDP de Semtech, version 2 (fichier PROTOCOL.TXT du
dépôt Lora-net/packet_forwarder). C'est le protocole historique entre une
passerelle LoRa (le « packet forwarder ») et le serveur, ici le Gateway Bridge.

En-tête commun (4 octets) : version (2) | jeton (2 octets aléatoires) | type.

    PUSH_DATA 0x00  passerelle -> serveur : en-tête | EUI (8) | JSON (rxpk, stat)
    PUSH_ACK  0x01  serveur -> passerelle : en-tête
    PULL_DATA 0x02  passerelle -> serveur : en-tête | EUI (8)   (maintien de la voie descendante)
    PULL_RESP 0x03  serveur -> passerelle : en-tête | JSON (txpk) (trame à émettre)
    PULL_ACK  0x04  serveur -> passerelle : en-tête
    TX_ACK    0x05  passerelle -> serveur : en-tête | EUI (8) | JSON facultatif (txpk_ack)

L'EUI de la passerelle est écrit octet de poids fort en premier.
Fonctions pures, sans réseau : faciles à tester.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timezone

PROTOCOL_VERSION = 2

PUSH_DATA = 0x00
PUSH_ACK = 0x01
PULL_DATA = 0x02
PULL_RESP = 0x03
PULL_ACK = 0x04
TX_ACK = 0x05

PACKET_NAMES = {PUSH_DATA: "PUSH_DATA", PUSH_ACK: "PUSH_ACK", PULL_DATA: "PULL_DATA",
                PULL_RESP: "PULL_RESP", PULL_ACK: "PULL_ACK", TX_ACK: "TX_ACK"}

# Paquets qui portent l'EUI de la passerelle après l'en-tête.
_WITH_EUI = (PUSH_DATA, PULL_DATA, TX_ACK)


def _header(token: int, ident: int) -> bytes:
    return bytes([PROTOCOL_VERSION]) + token.to_bytes(2, "big") + bytes([ident])


def build_push_data(token: int, gateway_eui: str, body: dict) -> bytes:
    """PUSH_DATA : trames reçues (`rxpk`) et/ou statistiques (`stat`)."""
    return _header(token, PUSH_DATA) + bytes.fromhex(gateway_eui) + json.dumps(body, separators=(",", ":")).encode()


def build_pull_data(token: int, gateway_eui: str) -> bytes:
    """PULL_DATA : annonce la passerelle et ouvre la voie descendante (à répéter toutes les quelques secondes)."""
    return _header(token, PULL_DATA) + bytes.fromhex(gateway_eui)


def build_tx_ack(token: int, gateway_eui: str, error: str = "NONE") -> bytes:
    """TX_ACK : réponse à un PULL_RESP, avec le jeton du PULL_RESP. `error` vaut NONE si la trame est acceptée."""
    body = json.dumps({"txpk_ack": {"error": error}}, separators=(",", ":")).encode()
    return _header(token, TX_ACK) + bytes.fromhex(gateway_eui) + body


@dataclass
class Packet:
    version: int
    token: int
    ident: int
    gateway_eui: str | None
    body: dict | None

    @property
    def name(self) -> str:
        return PACKET_NAMES.get(self.ident, f"0x{self.ident:02x}")


def parse_packet(data: bytes) -> Packet:
    """Analyse un datagramme UDP du protocole. Lève ValueError s'il est mal formé."""
    if len(data) < 4:
        raise ValueError("datagramme trop court")
    version, token, ident = data[0], int.from_bytes(data[1:3], "big"), data[3]
    if ident not in PACKET_NAMES:
        raise ValueError(f"type de paquet inconnu 0x{ident:02x}")
    rest = data[4:]
    eui = None
    if ident in _WITH_EUI:
        if len(rest) < 8:
            raise ValueError("EUI de passerelle manquant")
        eui, rest = rest[:8].hex(), rest[8:]
    body = json.loads(rest) if rest else None
    return Packet(version, token, ident, eui, body)


def lora_datr(sf: int, bw_khz: int = 125) -> str:
    """Débit LoRa au format du protocole, par exemple « SF7BW125 »."""
    return f"SF{sf}BW{bw_khz}"


def make_rxpk(phy: bytes, *, tmst: int, freq_mhz: float, chan: int, datr: str, codr: str,
              rssi: int, lsnr: float, now: datetime | None = None) -> dict:
    """Description d'une trame reçue par la passerelle (objet `rxpk`).

    - `tmst` : horloge interne de la passerelle en µs (entier non signé 32 bits) ;
      le serveur s'en sert pour dater la réponse (RX1 = tmst + 1 s) ;
    - `stat` : 1 = CRC correct (le Gateway Bridge ignore les autres valeurs) ;
    - `data` : la trame LoRaWAN (PHYPayload) en base64.
    """
    now = now or datetime.now(timezone.utc)
    return {
        "time": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "tmst": tmst & 0xFFFFFFFF,
        "chan": chan,
        "rfch": 0,
        "freq": freq_mhz,
        "stat": 1,
        "modu": "LORA",
        "datr": datr,
        "codr": codr,
        "rssi": rssi,
        "lsnr": lsnr,
        "size": len(phy),
        "data": base64.b64encode(phy).decode(),
    }


def make_stat(*, rxnb: int, rxok: int, rxfw: int, dwnb: int, txnb: int, ackr: float = 100.0,
              now: datetime | None = None) -> dict:
    """Statistiques périodiques de la passerelle (objet `stat`). Format d'heure imposé : « 2026-11-16 10:00:00 GMT »."""
    now = now or datetime.now(timezone.utc)
    return {
        "time": now.strftime("%Y-%m-%d %H:%M:%S GMT"),
        "rxnb": rxnb,
        "rxok": rxok,
        "rxfw": rxfw,
        "ackr": ackr,
        "dwnb": dwnb,
        "txnb": txnb,
    }
