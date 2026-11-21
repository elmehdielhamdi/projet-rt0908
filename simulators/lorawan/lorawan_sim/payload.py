"""Charge utile applicative des nœuds (gros-boutiste), décodée côté serveur par init/chirpstack/codec.js."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from iotcommon.constants import LORAWAN_CMD_READ_NOW


@dataclass
class Measure:
    temperature: float  # °C
    humidity: float     # %
    pressure: float     # hPa
    battery: int        # %


def encode_measure(m: Measure) -> bytes:
    """Port 1, 7 octets : temp int16 (0,01 °C) | hum uint16 (0,01 %) | pression uint16 (0,1 hPa) | batterie uint8 (%)."""
    return struct.pack(
        ">hHHB",
        round(m.temperature * 100),
        round(m.humidity * 100),
        round(m.pressure * 10),
        m.battery,
    )


def encode_query_reply(token: int, m: Measure) -> bytes:
    """Port 2, 9 octets : jeton uint16 | les 7 octets du port 1."""
    return struct.pack(">H", token) + encode_measure(m)


def decode_query_command(data: bytes) -> int | None:
    """Port 10, 3 octets : 0x01 | jeton uint16. Renvoie le jeton, ou None."""
    if len(data) == 3 and data[0] == LORAWAN_CMD_READ_NOW:
        return struct.unpack(">H", data[1:3])[0]
    return None
