"""Trames LoRaWAN 1.0.3 faites à la main (AES, MIC AES-CMAC) ; sur la radio, tout champ multi-octets est petit-boutiste."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import cmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# PHYPayload = MHDR(1) | MACPayload | MIC(4) ; MType = 3 bits de poids fort du MHDR.
MTYPE_JOIN_REQUEST = 0x00
MTYPE_JOIN_ACCEPT = 0x20
MTYPE_UNCONFIRMED_UP = 0x40
MTYPE_UNCONFIRMED_DOWN = 0x60
MTYPE_CONFIRMED_DOWN = 0xA0

DIR_UP = 0
DIR_DOWN = 1


class MicError(ValueError):
    """MIC invalide : la trame n'est pas pour nous ou a été altérée."""


def aes128_encrypt(key: bytes, block: bytes) -> bytes:
    """Chiffre un seul bloc de 16 octets (AES-128 ECB)."""
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(block) + encryptor.finalize()


def aes_cmac(key: bytes, data: bytes) -> bytes:
    """AES-CMAC (RFC 4493), 16 octets."""
    c = cmac.CMAC(algorithms.AES(key))
    c.update(data)
    return c.finalize()


def eui_to_wire(eui_hex: str) -> bytes:
    """EUI-64 lisible ("70b3d57ed0000001") -> 8 octets petit-boutistes."""
    return bytes.fromhex(eui_hex)[::-1]


def devaddr_to_wire(devaddr_hex: str) -> bytes:
    """DevAddr lisible ("01020304") -> 4 octets petit-boutistes."""
    return bytes.fromhex(devaddr_hex)[::-1]


def build_join_request(app_key: bytes, join_eui: str, dev_eui: str, dev_nonce: int) -> bytes:
    """Join Request (spéc. 6.2.4) : MHDR | JoinEUI(8) | DevEUI(8) | DevNonce(2) | MIC(4), non chiffré."""
    # MIC = AES-CMAC(AppKey, MHDR | JoinEUI | DevEUI | DevNonce)[0:4]
    msg = bytes([MTYPE_JOIN_REQUEST]) + eui_to_wire(join_eui) + eui_to_wire(dev_eui) + struct.pack("<H", dev_nonce)
    return msg + aes_cmac(app_key, msg)[:4]


@dataclass
class JoinAccept:
    join_nonce: int        # AppNonce en 1.0.x, 3 octets, tiré par le serveur
    net_id: bytes          # 3 octets, forme lisible (gros-boutiste)
    dev_addr: str
    rx1_dr_offset: int
    rx2_dr: int
    rx_delay: int          # délai de RX1 en secondes (0 signifie 1)


def parse_join_accept(app_key: bytes, phy: bytes) -> JoinAccept:
    """Déchiffre et vérifie un Join Accept (spéc. 6.2.5)."""
    # Clair = JoinNonce(3) | NetID(3) | DevAddr(4) | DLSettings(1) | RxDelay(1) | [CFList(16)] | MIC(4)
    if len(phy) not in (17, 33) or phy[0] & 0xE0 != MTYPE_JOIN_ACCEPT:
        raise ValueError("pas un Join Accept")
    mhdr, encrypted = phy[:1], phy[1:]
    # Le serveur chiffre avec AES decrypt : le nœud déchiffre donc avec AES encrypt.
    clear = b"".join(aes128_encrypt(app_key, encrypted[i:i + 16]) for i in range(0, len(encrypted), 16))
    body, mic = clear[:-4], clear[-4:]
    # MIC = AES-CMAC(AppKey, MHDR | clair sans le MIC)[0:4]
    if aes_cmac(app_key, mhdr + body)[:4] != mic:
        raise MicError("MIC du Join Accept invalide")
    dl_settings = body[10]
    return JoinAccept(
        join_nonce=int.from_bytes(body[0:3], "little"),
        net_id=body[3:6][::-1],
        dev_addr=body[6:10][::-1].hex(),
        rx1_dr_offset=(dl_settings >> 4) & 0x07,
        rx2_dr=dl_settings & 0x0F,
        rx_delay=body[11] & 0x0F,
    )


def derive_session_keys(app_key: bytes, join_nonce: int, net_id: bytes, dev_nonce: int) -> tuple[bytes, bytes]:
    """Clés de session (spéc. 6.2.5) : NwkSKey pour le MIC et les commandes MAC, AppSKey pour les données."""
    # Bloc = 0x01 (NwkSKey) ou 0x02 (AppSKey) | JoinNonce(3) | NetID(3) | DevNonce(2) | 0x00 jusqu'à 16 octets
    common = join_nonce.to_bytes(3, "little") + net_id[::-1] + struct.pack("<H", dev_nonce)
    pad = bytes(16 - 1 - len(common))
    nwk_s_key = aes128_encrypt(app_key, b"\x01" + common + pad)
    app_s_key = aes128_encrypt(app_key, b"\x02" + common + pad)
    return nwk_s_key, app_s_key


def _block(first: int, direction: int, dev_addr: str, fcnt: int, last: int) -> bytes:
    """Bloc commun à B0 (MIC) et Ai (chiffrement), spéc. 4.3.3 et 4.4."""
    # first | 0x00 ×4 | Dir | DevAddr(4) | FCnt(4, sur 32 bits) | 0x00 | last
    return (
        bytes([first]) + bytes(4) + bytes([direction])
        + devaddr_to_wire(dev_addr) + struct.pack("<I", fcnt) + b"\x00" + bytes([last])
    )


def crypt_frm_payload(key: bytes, dev_addr: str, fcnt: int, direction: int, payload: bytes) -> bytes:
    """Chiffre ou déchiffre FRMPayload (spéc. 4.3.3) : XOR avec aes(A_1) | aes(A_2) | …, même opération."""
    out = bytearray()
    for i in range(0, len(payload), 16):
        s = aes128_encrypt(key, _block(0x01, direction, dev_addr, fcnt, i // 16 + 1))
        chunk = payload[i:i + 16]
        out += bytes(a ^ b for a, b in zip(chunk, s))
    return bytes(out)


def compute_data_mic(nwk_s_key: bytes, dev_addr: str, fcnt: int, direction: int, msg: bytes) -> bytes:
    """MIC d'une trame de données (spéc. 4.4) : AES-CMAC(NwkSKey, B0 | msg)[0:4], msg = trame sans le MIC."""
    # FCnt entre sur 32 bits dans le MIC, mais seuls ses 16 bits bas voyagent dans la trame.
    b0 = _block(0x49, direction, dev_addr, fcnt, len(msg))
    return aes_cmac(nwk_s_key, b0 + msg)[:4]


def build_data_uplink(
    nwk_s_key: bytes,
    app_s_key: bytes,
    dev_addr: str,
    fcnt: int,
    fport: int | None,
    payload: bytes = b"",
) -> bytes:
    """Trame montante non confirmée (spéc. 4.3)."""
    # MHDR | DevAddr(4) | FCtrl(1) = 0 (ni ADR, ni ACK, ni FOpts) | FCnt(2) | FPort(1) | FRMPayload | MIC(4)
    fhdr = devaddr_to_wire(dev_addr) + bytes([0]) + struct.pack("<H", fcnt & 0xFFFF)
    msg = bytes([MTYPE_UNCONFIRMED_UP]) + fhdr
    if fport is not None:
        key = nwk_s_key if fport == 0 else app_s_key
        msg += bytes([fport]) + crypt_frm_payload(key, dev_addr, fcnt, DIR_UP, payload)
    return msg + compute_data_mic(nwk_s_key, dev_addr, fcnt, DIR_UP, msg)


@dataclass
class DataDown:
    """Trame descendante déchiffrée."""
    dev_addr: str
    fcnt: int
    fport: int | None
    payload: bytes = field(default=b"")


def peek_dev_addr(phy: bytes) -> str | None:
    """DevAddr d'une trame de données (sans vérification), None pour un autre type."""
    if len(phy) < 12 or phy[0] & 0xE0 not in (MTYPE_UNCONFIRMED_DOWN, MTYPE_CONFIRMED_DOWN):
        return None
    return phy[1:5][::-1].hex()


def parse_data_downlink(nwk_s_key: bytes, app_s_key: bytes, phy: bytes) -> DataDown:
    """Vérifie le MIC et déchiffre une trame descendante (FCnt 16 bits suffit : il reste petit)."""
    mtype = phy[0] & 0xE0
    if mtype not in (MTYPE_UNCONFIRMED_DOWN, MTYPE_CONFIRMED_DOWN) or len(phy) < 12:
        raise ValueError("pas une trame de données descendante")
    msg, mic = phy[:-4], phy[-4:]
    # MHDR(1) | DevAddr(4) | FCtrl(1, 4 bits bas = longueur FOpts) | FCnt(2) | FOpts | FPort | FRMPayload
    dev_addr = msg[1:5][::-1].hex()
    fctrl = msg[5]
    fcnt = struct.unpack("<H", msg[6:8])[0]
    fopts_len = fctrl & 0x0F
    rest = msg[8 + fopts_len:]

    if compute_data_mic(nwk_s_key, dev_addr, fcnt, DIR_DOWN, msg) != mic:
        raise MicError("MIC de la trame descendante invalide")

    fport = None
    payload = b""
    if rest:
        fport = rest[0]
        key = nwk_s_key if fport == 0 else app_s_key
        payload = crypt_frm_payload(key, dev_addr, fcnt, DIR_DOWN, rest[1:])
    return DataDown(
        dev_addr=dev_addr,
        fcnt=fcnt,
        fport=fport,
        payload=payload,
    )
