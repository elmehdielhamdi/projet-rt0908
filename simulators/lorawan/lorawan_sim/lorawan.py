"""Trames LoRaWAN 1.0.x construites à la main : chiffrement AES et MIC AES-CMAC.

Référence : spécification LoRaWAN 1.0.3 (LoRa Alliance), sections 4 et 6.
Seules les primitives AES-128 (mode ECB, un bloc à la fois) et AES-CMAC
viennent de la bibliothèque `cryptography` ; tout le reste (format des trames,
blocs B0 et Ai, dérivation des clés) est écrit ici.

Règle d'or : sur la radio, **tous les champs multi-octets sont petit-boutistes**
(octet de poids faible en premier). Les identifiants (DevEUI, JoinEUI,
DevAddr) sont manipulés ici dans leur forme lisible, gros-boutiste
("70b3d57ed0000001"), et retournés au moment de l'écriture dans la trame.

Structure d'une trame (PHYPayload) :

    MHDR (1) | MACPayload (n) | MIC (4)

MHDR = MType (3 bits) | RFU (3 bits) | Major (2 bits). Types utilisés :

    0x00 Join Request        0x20 Join Accept
    0x40 Unconfirmed Data Up 0x60 Unconfirmed Data Down
    0x80 Confirmed Data Up   0xA0 Confirmed Data Down
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import cmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MTYPE_JOIN_REQUEST = 0x00
MTYPE_JOIN_ACCEPT = 0x20
MTYPE_UNCONFIRMED_UP = 0x40
MTYPE_UNCONFIRMED_DOWN = 0x60
MTYPE_CONFIRMED_UP = 0x80
MTYPE_CONFIRMED_DOWN = 0xA0

DIR_UP = 0
DIR_DOWN = 1


class MicError(ValueError):
    """MIC invalide : la trame n'est pas pour nous ou a été altérée."""


# ---------------------------------------------------------------- primitives


def aes128_encrypt(key: bytes, block: bytes) -> bytes:
    """Chiffre un bloc de 16 octets avec AES-128 (mode ECB = bloc par bloc, sans chaînage)."""
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(block) + encryptor.finalize()


def aes128_decrypt(key: bytes, data: bytes) -> bytes:
    """Déchiffre en AES-128 ECB (utilisé seulement côté serveur, pour les tests)."""
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def aes_cmac(key: bytes, data: bytes) -> bytes:
    """AES-CMAC (RFC 4493) : code d'authentification de 16 octets."""
    c = cmac.CMAC(algorithms.AES(key))
    c.update(data)
    return c.finalize()


def eui_to_wire(eui_hex: str) -> bytes:
    """EUI-64 lisible ("70b3d57ed0000001") -> 8 octets petit-boutistes."""
    return bytes.fromhex(eui_hex)[::-1]


def devaddr_to_wire(devaddr_hex: str) -> bytes:
    """DevAddr lisible ("01020304") -> 4 octets petit-boutistes."""
    return bytes.fromhex(devaddr_hex)[::-1]


# ---------------------------------------------------------------- activation OTAA


def build_join_request(app_key: bytes, join_eui: str, dev_eui: str, dev_nonce: int) -> bytes:
    """Join Request (spéc. 6.2.4) : MHDR | JoinEUI | DevEUI | DevNonce | MIC.

    MIC = 4 premiers octets de AES-CMAC(AppKey, MHDR | JoinEUI | DevEUI | DevNonce).
    La trame n'est pas chiffrée : le serveur doit lire le DevEUI pour trouver la clé.
    """
    msg = bytes([MTYPE_JOIN_REQUEST]) + eui_to_wire(join_eui) + eui_to_wire(dev_eui) + struct.pack("<H", dev_nonce)
    return msg + aes_cmac(app_key, msg)[:4]


@dataclass
class JoinAccept:
    join_nonce: int        # AppNonce en 1.0.x, 3 octets, tiré par le serveur
    net_id: bytes          # 3 octets, forme lisible (gros-boutiste)
    dev_addr: str          # adresse attribuée, forme lisible
    rx1_dr_offset: int
    rx2_dr: int
    rx_delay: int          # délai de RX1 en secondes (0 signifie 1)
    cflist: bytes = b""    # liste de canaux supplémentaires (16 octets ou vide)

    def extra_channels_hz(self) -> list[int]:
        """Fréquences du CFList (EU868 : 5 fréquences de 3 octets, en centaines de Hz)."""
        if len(self.cflist) != 16:
            return []
        out = []
        for i in range(5):
            f = int.from_bytes(self.cflist[3 * i: 3 * i + 3], "little") * 100
            if f:
                out.append(f)
        return out


def parse_join_accept(app_key: bytes, phy: bytes) -> JoinAccept:
    """Déchiffre et vérifie un Join Accept (spéc. 6.2.5).

    Astuce de la spécification : le serveur « chiffre » le Join Accept avec
    l'opération AES *decrypt*, pour que le nœud n'ait besoin que de l'opération
    AES *encrypt* (plus simple à implanter dans un petit microcontrôleur).
    Le nœud retrouve donc le clair en appliquant aes128_encrypt.

    Clair = JoinNonce(3) | NetID(3) | DevAddr(4) | DLSettings(1) | RxDelay(1) | [CFList(16)] | MIC(4)
    MIC   = AES-CMAC(AppKey, MHDR | JoinNonce | NetID | DevAddr | DLSettings | RxDelay | CFList)[0:4]
    """
    if len(phy) not in (17, 33) or phy[0] & 0xE0 != MTYPE_JOIN_ACCEPT:
        raise ValueError("pas un Join Accept")
    mhdr, encrypted = phy[:1], phy[1:]
    clear = b"".join(aes128_encrypt(app_key, encrypted[i:i + 16]) for i in range(0, len(encrypted), 16))
    body, mic = clear[:-4], clear[-4:]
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
        cflist=body[12:],
    )


def derive_session_keys(app_key: bytes, join_nonce: int, net_id: bytes, dev_nonce: int) -> tuple[bytes, bytes]:
    """Clés de session LoRaWAN 1.0.x (spéc. 6.2.5).

    NwkSKey = aes128_encrypt(AppKey, 0x01 | JoinNonce | NetID | DevNonce | 0x00…)
    AppSKey = aes128_encrypt(AppKey, 0x02 | JoinNonce | NetID | DevNonce | 0x00…)

    NwkSKey sert au MIC (intégrité, vérifiée par le serveur réseau) et au
    chiffrement des commandes MAC ; AppSKey chiffre les données applicatives
    (le serveur réseau ne pourrait pas les lire sans elle).
    """
    common = join_nonce.to_bytes(3, "little") + net_id[::-1] + struct.pack("<H", dev_nonce)
    pad = bytes(16 - 1 - len(common))
    nwk_s_key = aes128_encrypt(app_key, b"\x01" + common + pad)
    app_s_key = aes128_encrypt(app_key, b"\x02" + common + pad)
    return nwk_s_key, app_s_key


# ---------------------------------------------------------------- trames de données


def _block(first: int, direction: int, dev_addr: str, fcnt: int, last: int) -> bytes:
    """Bloc de 16 octets commun à B0 (MIC) et Ai (chiffrement), spéc. 4.3.3 et 4.4 :

    first | 0x00 ×4 | Dir | DevAddr(4) | FCnt(4, compteur complet sur 32 bits) | 0x00 | last
    """
    return (
        bytes([first]) + bytes(4) + bytes([direction])
        + devaddr_to_wire(dev_addr) + struct.pack("<I", fcnt) + b"\x00" + bytes([last])
    )


def crypt_frm_payload(key: bytes, dev_addr: str, fcnt: int, direction: int, payload: bytes) -> bytes:
    """Chiffre ou déchiffre FRMPayload (spéc. 4.3.3) : c'est la même opération.

    On chiffre les blocs A_i = 0x01 | … | i (i = 1, 2, …) pour obtenir un flot
    de clé S = aes(A_1) | aes(A_2) | …, puis on fait un XOR avec la charge.
    C'est un chiffrement par flot (type CTR) : le XOR est son propre inverse.
    Clé : AppSKey si FPort >= 1, NwkSKey si FPort = 0 (commandes MAC).
    """
    out = bytearray()
    for i in range(0, len(payload), 16):
        s = aes128_encrypt(key, _block(0x01, direction, dev_addr, fcnt, i // 16 + 1))
        chunk = payload[i:i + 16]
        out += bytes(a ^ b for a, b in zip(chunk, s))
    return bytes(out)


def compute_data_mic(nwk_s_key: bytes, dev_addr: str, fcnt: int, direction: int, msg: bytes) -> bytes:
    """MIC d'une trame de données (spéc. 4.4) : AES-CMAC(NwkSKey, B0 | msg)[0:4].

    msg = MHDR | FHDR | FPort | FRMPayload (tout sauf le MIC) ;
    B0  = 0x49 | 0x00 ×4 | Dir | DevAddr | FCnt (32 bits) | 0x00 | len(msg).
    Le compteur complet sur 32 bits entre dans le MIC alors que seuls ses
    16 bits de poids faible voyagent dans la trame.
    """
    b0 = _block(0x49, direction, dev_addr, fcnt, len(msg))
    return aes_cmac(nwk_s_key, b0 + msg)[:4]


def build_data_uplink(
    nwk_s_key: bytes,
    app_s_key: bytes,
    dev_addr: str,
    fcnt: int,
    fport: int | None,
    payload: bytes = b"",
    fopts: bytes = b"",
    confirmed: bool = False,
    adr: bool = False,
    ack: bool = False,
) -> bytes:
    """Construit une trame montante complète (spéc. 4.3).

    MHDR | DevAddr(4) | FCtrl(1) | FCnt(2) | FOpts(0..15) | FPort(1) | FRMPayload | MIC(4)

    FCtrl (montant) : ADR (bit 7) | ADRACKReq (6) | ACK (5) | ClassB (4) | FOptsLen (3..0).
    FOpts transporte des commandes MAC en clair (LoRaWAN 1.0.x).
    """
    if len(fopts) > 15:
        raise ValueError("FOpts limité à 15 octets")
    mhdr = MTYPE_CONFIRMED_UP if confirmed else MTYPE_UNCONFIRMED_UP
    fctrl = (0x80 if adr else 0) | (0x20 if ack else 0) | len(fopts)
    fhdr = devaddr_to_wire(dev_addr) + bytes([fctrl]) + struct.pack("<H", fcnt & 0xFFFF) + fopts
    msg = bytes([mhdr]) + fhdr
    if fport is not None:
        key = nwk_s_key if fport == 0 else app_s_key
        msg += bytes([fport]) + crypt_frm_payload(key, dev_addr, fcnt, DIR_UP, payload)
    return msg + compute_data_mic(nwk_s_key, dev_addr, fcnt, DIR_UP, msg)


@dataclass
class DataDown:
    """Trame descendante déchiffrée."""
    confirmed: bool
    dev_addr: str
    fcnt: int
    ack: bool
    fpending: bool
    fopts: bytes
    fport: int | None
    payload: bytes = field(default=b"")


def peek_dev_addr(phy: bytes) -> str | None:
    """DevAddr d'une trame de données (sans vérification), None pour un autre type."""
    if len(phy) < 12 or phy[0] & 0xE0 not in (MTYPE_UNCONFIRMED_DOWN, MTYPE_CONFIRMED_DOWN):
        return None
    return phy[1:5][::-1].hex()


def parse_data_downlink(nwk_s_key: bytes, app_s_key: bytes, phy: bytes, last_fcnt: int | None) -> DataDown:
    """Vérifie le MIC et déchiffre une trame descendante.

    Seuls 16 bits du compteur voyagent ; on reconstitue le compteur sur 32 bits
    à partir du dernier compteur reçu (`last_fcnt`, None si aucun), puis on
    vérifie le MIC avec cette valeur. Une trame au MIC invalide lève MicError.
    """
    mtype = phy[0] & 0xE0
    if mtype not in (MTYPE_UNCONFIRMED_DOWN, MTYPE_CONFIRMED_DOWN) or len(phy) < 12:
        raise ValueError("pas une trame de données descendante")
    msg, mic = phy[:-4], phy[-4:]
    dev_addr = msg[1:5][::-1].hex()
    fctrl = msg[5]
    fcnt16 = struct.unpack("<H", msg[6:8])[0]
    fopts_len = fctrl & 0x0F
    fopts = msg[8:8 + fopts_len]
    rest = msg[8 + fopts_len:]

    # Reconstitution du compteur : même partie haute que le dernier compteur,
    # ou la suivante si les 16 bits bas ont fait le tour.
    if last_fcnt is None:
        fcnt = fcnt16
    else:
        fcnt = (last_fcnt & 0xFFFF0000) | fcnt16
        if fcnt < last_fcnt:
            fcnt += 0x10000

    if compute_data_mic(nwk_s_key, dev_addr, fcnt, DIR_DOWN, msg) != mic:
        raise MicError("MIC de la trame descendante invalide")

    fport = None
    payload = b""
    if rest:
        fport = rest[0]
        key = nwk_s_key if fport == 0 else app_s_key
        payload = crypt_frm_payload(key, dev_addr, fcnt, DIR_DOWN, rest[1:])
    return DataDown(
        confirmed=mtype == MTYPE_CONFIRMED_DOWN,
        dev_addr=dev_addr,
        fcnt=fcnt,
        ack=bool(fctrl & 0x20),
        fpending=bool(fctrl & 0x10),
        fopts=fopts,
        fport=fport,
        payload=payload,
    )


# ---------------------------------------------------------------- commandes MAC

# Longueur de la charge de chaque commande MAC descendante de LoRaWAN 1.0.3
# (spéc. 5, tableau 4), identifiant -> (nom, longueur).
DOWNLINK_MAC_COMMANDS = {
    0x02: ("LinkCheckAns", 2),
    0x03: ("LinkADRReq", 4),
    0x04: ("DutyCycleReq", 1),
    0x05: ("RXParamSetupReq", 4),
    0x06: ("DevStatusReq", 0),
    0x07: ("NewChannelReq", 5),
    0x08: ("RXTimingSetupReq", 1),
    0x09: ("TxParamSetupReq", 1),
    0x0A: ("DlChannelReq", 4),
    0x0D: ("DeviceTimeAns", 5),
}

CID_LINK_CHECK_REQ = 0x02  # commande montante, sans charge


def parse_mac_commands(data: bytes) -> list[tuple[int, bytes]]:
    """Découpe une suite de commandes MAC descendantes en (identifiant, charge)."""
    out = []
    i = 0
    while i < len(data):
        cid = data[i]
        if cid not in DOWNLINK_MAC_COMMANDS:
            break  # commande inconnue : impossible de connaître sa longueur
        length = DOWNLINK_MAC_COMMANDS[cid][1]
        out.append((cid, data[i + 1:i + 1 + length]))
        i += 1 + length
    return out


# ---------------------------------------------------------------- côté serveur (tests)


def build_join_accept(app_key: bytes, join_nonce: int, net_id: bytes, dev_addr: str,
                      dl_settings: int = 0, rx_delay: int = 1, cflist: bytes = b"") -> bytes:
    """Construit un Join Accept comme le ferait le serveur. Sert aux tests unitaires."""
    mhdr = bytes([MTYPE_JOIN_ACCEPT])
    body = (join_nonce.to_bytes(3, "little") + net_id[::-1] + devaddr_to_wire(dev_addr)
            + bytes([dl_settings, rx_delay]) + cflist)
    mic = aes_cmac(app_key, mhdr + body)[:4]
    return mhdr + aes128_decrypt(app_key, body + mic)


def build_data_downlink(nwk_s_key: bytes, app_s_key: bytes, dev_addr: str, fcnt: int,
                        fport: int | None, payload: bytes = b"", fopts: bytes = b"",
                        confirmed: bool = False) -> bytes:
    """Construit une trame descendante comme le ferait le serveur. Sert aux tests unitaires."""
    mhdr = MTYPE_CONFIRMED_DOWN if confirmed else MTYPE_UNCONFIRMED_DOWN
    fhdr = devaddr_to_wire(dev_addr) + bytes([len(fopts)]) + struct.pack("<H", fcnt & 0xFFFF) + fopts
    msg = bytes([mhdr]) + fhdr
    if fport is not None:
        key = nwk_s_key if fport == 0 else app_s_key
        msg += bytes([fport]) + crypt_frm_payload(key, dev_addr, fcnt, DIR_DOWN, payload)
    return msg + compute_data_mic(nwk_s_key, dev_addr, fcnt, DIR_DOWN, msg)
