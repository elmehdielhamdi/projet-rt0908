"""Paquets du protocole UDP de Semtech v2 (packet forwarder <-> Gateway Bridge), sans réseau."""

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

# Paquets qui portent l'EUI de la passerelle (8 octets, gros-boutiste) après l'en-tête.
_WITH_EUI = (PUSH_DATA, PULL_DATA, TX_ACK)


def _header(token: int, ident: int) -> bytes:
    # version(1) = 2 | jeton(2) | type(1)
    return bytes([PROTOCOL_VERSION]) + token.to_bytes(2, "big") + bytes([ident])


def build_push_data(token: int, gateway_eui: str, body: dict) -> bytes:
    """PUSH_DATA : trames reçues (`rxpk`) et/ou statistiques (`stat`)."""
    return _header(token, PUSH_DATA) + bytes.fromhex(gateway_eui) + json.dumps(body, separators=(",", ":")).encode()


def build_pull_data(token: int, gateway_eui: str) -> bytes:
    """PULL_DATA : annonce la passerelle et garde la voie descendante ouverte."""
    return _header(token, PULL_DATA) + bytes.fromhex(gateway_eui)


def build_tx_ack(token: int, gateway_eui: str, error: str = "NONE") -> bytes:
    """TX_ACK : réponse à un PULL_RESP, avec le même jeton."""
    body = json.dumps({"txpk_ack": {"error": error}}, separators=(",", ":")).encode()
    return _header(token, TX_ACK) + bytes.fromhex(gateway_eui) + body


@dataclass
class Packet:
    version: int
    token: int
    ident: int
    gateway_eui: str | None
    body: dict | None


def parse_packet(data: bytes) -> Packet:
    """Lève ValueError si le datagramme est mal formé."""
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


def make_rxpk(phy: bytes, *, tmst: int, freq_mhz: float, chan: int, datr: str, codr: str,
              rssi: int, lsnr: float, now: datetime | None = None) -> dict:
    """Objet `rxpk` ; `tmst` (µs, 32 bits) sert au serveur pour dater RX1 = tmst + 1 s."""
    now = now or datetime.now(timezone.utc)
    return {
        "time": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "tmst": tmst & 0xFFFFFFFF,
        "chan": chan,
        "rfch": 0,
        "freq": freq_mhz,
        "stat": 1,  # CRC correct : le Gateway Bridge ignore les autres valeurs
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
    """Objet `stat` ; l'heure a un format imposé (« 2026-11-16 10:00:00 GMT »)."""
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
