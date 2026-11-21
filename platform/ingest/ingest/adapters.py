"""Normalisation des messages LoRaWAN, Zigbee et Thread vers le modèle commun (fonctions pures)."""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Union

from iotcommon.constants import MEASURE_FIELDS, NODES, TOPIC_Z2M_BRIDGE_DEVICES
from iotcommon.validation import validate_measure

LORAWAN, ZIGBEE, THREAD = "lorawan", "zigbee", "thread"

# `zigbee2mqtt/+` ne couvre qu'un niveau : pas `/get`, `/availability` ni `bridge/...`.
SUBSCRIPTIONS = (
    "application/+/device/+/event/up",
    "application/+/device/+/event/log",
    "zigbee2mqtt/+",
    TOPIC_Z2M_BRIDGE_DEVICES,
    "thread/+/mesure",
)

# Code du journal ChirpStack signalant une trame rejouée (compteur déjà vu).
REPLAY_CODE = "UPLINK_F_CNT_RETRANSMISSION"

# Un nom de nœud ne contient ni « / », ni « + », ni « # » : il est sûr dans un topic.
NODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
DEV_EUI_RE = re.compile(r"[0-9a-f]{16}")
IEEE_RE = re.compile(r"0x[0-9a-f]{16}")
SAFE_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")  # identifiant d'application ChirpStack (UUID)

MAX_PAYLOAD = 64 * 1024
MAX_MSG_ID = 128
MAX_TEXT = 200


@dataclass(frozen=True)
class Measure:
    network: str
    node: str
    msg_id: str
    received_at: datetime
    values: dict[str, Any]  # temperature, humidity, pressure, battery
    native_id: str | None = None
    link: dict[str, Any] = field(default_factory=dict)
    query_token: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_message(self) -> dict[str, Any]:
        """Message publié sur `iot/{network}/{node}/mesure`."""
        return {
            "node": self.node,
            "network": self.network,
            "native_id": self.native_id,
            "msg_id": self.msg_id,
            "received_at": iso_utc(self.received_at),
            **{name: self.values.get(name) for name in MEASURE_FIELDS},
            "link": self.link,
            "query_token": self.query_token,
        }


@dataclass(frozen=True)
class Reject:
    network: str
    node: str | None
    received_at: datetime
    reason: str  # hors_plage, invalide ou rejeu
    details: list[dict[str, Any]]


@dataclass(frozen=True)
class Directory:
    """Identifiants natifs annoncés par un réseau : nœud -> (identifiant natif, méta)."""

    network: str
    entries: dict[str, tuple[str | None, dict[str, Any]]]


@dataclass(frozen=True)
class Ignored:
    reason: str


Outcome = Union[Measure, Reject, Directory, Ignored]


class InvalidMessage(Exception):
    """Levée par un adaptateur quand le message ne peut pas devenir une mesure."""

    def __init__(self, field_name: str, message: str, value: Any = None, node: str | None = None):
        super().__init__(message)
        self.node = node
        self.detail = {"field": field_name, "value": _preview(value), "message": message}


def normalize(
    topic: str,
    payload: bytes,
    received_at: datetime,
    zigbee_devices: Mapping[str, tuple[str | None, dict[str, Any]]] | None = None,
) -> Outcome:
    """Message brut -> décision. `zigbee_devices` fournit l'adresse IEEE, absente des états Zigbee."""
    parts = topic.split("/")

    # LoRaWAN : application/{appId}/device/{devEui}/event/{type}
    if len(parts) == 6 and parts[0] == "application" and parts[2] == "device" and parts[4] == "event":
        if parts[5] == "up":
            return _measure_or_reject(LORAWAN, payload, received_at, None, lambda d: lorawan_up(d, received_at, parts[3]))
        if parts[5] == "log":
            return lorawan_log(payload, received_at)
        return Ignored(f"événement ChirpStack « {parts[5]} » non traité")

    if parts[0] == "zigbee2mqtt":
        if topic == TOPIC_Z2M_BRIDGE_DEVICES:
            return zigbee_devices_list(payload)
        if len(parts) == 2 and parts[1] != "bridge":
            devices = zigbee_devices or {}
            return _measure_or_reject(
                ZIGBEE, payload, received_at, parts[1], lambda d: zigbee_state(parts[1], d, received_at, devices)
            )
        return Ignored("topic Zigbee2MQTT non traité")

    if parts[0] == "thread":
        if len(parts) == 3 and parts[2] == "mesure":
            return _measure_or_reject(THREAD, payload, received_at, parts[1], lambda d: thread_measure(parts[1], d, received_at))
        return Ignored("topic Thread non traité")

    return Ignored("topic non traité")


def _measure_or_reject(
    network: str,
    payload: bytes,
    received_at: datetime,
    topic_node: str | None,
    adapter: Callable[[dict[str, Any]], Measure],
) -> Measure | Reject:
    """Décode le JSON, applique l'adaptateur du réseau puis valide les valeurs."""
    try:
        data = parse_json_object(payload)
        measure = adapter(data)
    except InvalidMessage as exc:
        node = exc.node or (topic_node if _is_node_name(topic_node) else None)
        return Reject(network, node, received_at, "invalide", [exc.detail])
    return check_values(measure)


def check_values(measure: Measure) -> Measure | Reject:
    """Une seule valeur mauvaise rejette tout le message ; sinon les valeurs passent en float."""
    ok, reason, details = validate_measure(measure.values)
    if not ok:
        return Reject(measure.network, measure.node, measure.received_at, reason or "invalide", _trim(details))
    values = {name: float(measure.values[name]) for name in MEASURE_FIELDS}
    return replace(measure, values=values)


def lorawan_up(data: dict[str, Any], received_at: datetime, topic_dev_eui: str = "") -> Measure:
    """Événement `up` de ChirpStack -> mesure (ChirpStack omet les champs qui valent 0)."""
    info = data.get("deviceInfo")
    if not isinstance(info, dict):
        raise InvalidMessage("deviceInfo", "deviceInfo absent")
    node = _node_name(info.get("deviceName"), LORAWAN)
    msg_id = _msg_id(data.get("deduplicationId"), node)

    obj = data.get("object")
    if not isinstance(obj, dict):
        raise InvalidMessage("object", "charge utile non décodée (object absent)", node=node)

    dev_eui = _match(_lower(info.get("devEui") or topic_dev_eui), DEV_EUI_RE)
    app_id = _match(info.get("applicationId"), SAFE_TOKEN_RE)
    link = best_rx_info(data.get("rxInfo"))
    return Measure(
        network=LORAWAN,
        node=node,
        msg_id=msg_id,
        received_at=received_at,
        values=_pick(obj),
        native_id=dev_eui,
        link=link,
        query_token=_query_token(obj.get("query_token")),
        meta={k: v for k, v in (("application_id", app_id), ("dev_eui", dev_eui)) if v},
    )


def best_rx_info(rx_info: Any) -> dict[str, Any]:
    """Meilleure réception (RSSI le plus fort) et nombre de passerelles."""
    entries = [e for e in rx_info if isinstance(e, dict)] if isinstance(rx_info, list) else []
    if not entries:
        return {"rssi": None, "snr": None, "lqi": None, "gateways": 0}
    best = max(entries, key=lambda e: _number(e.get("rssi"), 0))
    return {
        "rssi": _number(best.get("rssi"), 0),
        "snr": _number(best.get("snr"), 0.0),
        "lqi": None,
        "gateways": len(entries),
    }


def lorawan_log(payload: bytes, received_at: datetime) -> Reject | Ignored:
    """Événement `log` de ChirpStack : seul le code de rejeu nous intéresse."""
    try:
        data = parse_json_object(payload)
    except InvalidMessage:
        return Ignored("journal ChirpStack illisible")
    if data.get("code") != REPLAY_CODE:
        return Ignored(f"journal ChirpStack de code {_preview(data.get('code'))} non traité")
    info = data.get("deviceInfo") if isinstance(data.get("deviceInfo"), dict) else {}
    name = info.get("deviceName")
    node = name if _is_node_name(name) else None
    description = _preview(data.get("description")) or "trame rejouée : compteur de trame déjà reçu"
    return Reject(
        LORAWAN, node, received_at, "rejeu",
        [{"field": "fCnt", "value": _replayed_f_cnt(data.get("context")), "message": description}],
    )


def _replayed_f_cnt(context: Any) -> int | None:
    """Compteur de la trame rejouée : ChirpStack le donne en texte dans `context.f_cnt_up`."""
    raw = context.get("f_cnt_up") if isinstance(context, dict) else None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 0xFFFFFFFF else None
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 10:
        value = int(raw)
        return value if value <= 0xFFFFFFFF else None
    return None


def zigbee_state(
    name: str,
    data: dict[str, Any],
    received_at: datetime,
    devices: Mapping[str, tuple[str | None, dict[str, Any]]],
) -> Measure:
    """État Zigbee2MQTT -> mesure. `last_seen` sert d'identifiant de message."""
    node = _node_name(name, ZIGBEE)
    msg_id = _msg_id(data.get("last_seen"), node)
    # L'adresse IEEE vient de bridge/devices ; inconnue tant qu'il n'est pas arrivé.
    native_id, meta = devices.get(node, (None, {}))
    return Measure(
        network=ZIGBEE,
        node=node,
        msg_id=msg_id,
        received_at=received_at,
        values=_pick(data),
        native_id=native_id,
        link={"rssi": None, "snr": None, "lqi": _number(data.get("linkquality"), None), "gateways": None},
        query_token=None,
        meta=dict(meta),
    )


def zigbee_devices_list(payload: bytes) -> Directory | Ignored:
    """`zigbee2mqtt/bridge/devices` -> adresses IEEE et réseau des nœuds."""
    try:
        data = json.loads(_checked(payload))
    except (InvalidMessage, ValueError, RecursionError):
        return Ignored("liste des équipements Zigbee illisible")
    if not isinstance(data, list):
        return Ignored("liste des équipements Zigbee : tableau attendu")
    entries: dict[str, tuple[str | None, dict[str, Any]]] = {}
    for device in data:
        if not isinstance(device, dict) or device.get("type") == "Coordinator":
            continue
        name = device.get("friendly_name")
        if not _is_node_name(name):
            continue
        meta: dict[str, Any] = {}
        nwk = device.get("network_address")
        if isinstance(nwk, int) and not isinstance(nwk, bool) and 0 <= nwk <= 0xFFFF:
            meta["network_address"] = f"0x{nwk:04x}"
        entries[name] = (_match(_lower(device.get("ieee_address")), IEEE_RE), meta)
    return Directory(ZIGBEE, entries)


def thread_measure(topic_name: str, data: dict[str, Any], received_at: datetime) -> Measure:
    """Message du collecteur Thread -> mesure. Identifiant : `e` + `-` + `n`."""
    raw_name = data.get("name", topic_name)
    node = _node_name(raw_name, THREAD)
    if node != topic_name:
        raise InvalidMessage("name", "nom du nœud différent de celui du topic", value=raw_name)
    e, n = data.get("e"), data.get("n")
    if not (isinstance(e, str) and e and isinstance(n, int) and not isinstance(n, bool) and n >= 0):
        raise InvalidMessage("msg_id", "champs e ou n absents ou invalides", node=node)
    values = {"temperature": data.get("t"), "humidity": data.get("h"), "pressure": data.get("p"), "battery": data.get("b")}
    return Measure(
        network=THREAD,
        node=node,
        msg_id=_msg_id(f"{e}-{n}", node),
        received_at=received_at,
        values=values,
        native_id=_ipv6(data.get("mleid")),
        link={"rssi": None, "snr": None, "lqi": None, "gateways": None},
        query_token=_query_token(data.get("query_token")),
    )


def iso_utc(moment: datetime) -> str:
    """Date UTC au format ISO 8601 à la milliseconde : 2026-11-16T14:02:11.123Z."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_json_object(payload: bytes) -> dict[str, Any]:
    try:
        data = json.loads(_checked(payload))
    except (ValueError, RecursionError):  # UnicodeDecodeError est un ValueError
        raise InvalidMessage("message", "JSON invalide") from None
    if not isinstance(data, dict):
        raise InvalidMessage("message", "objet JSON attendu")
    return data


def _checked(payload: bytes) -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise InvalidMessage("message", f"message trop long ({len(payload)} octets)")
    return payload


def _node_name(raw: Any, network: str) -> str:
    """Un nœud hors liste est accepté ; un nœud connu doit venir de son réseau."""
    if not _is_node_name(raw):
        raise InvalidMessage("node", "nom de nœud absent ou invalide", value=raw)
    known = NODES.get(raw)
    if known is not None and known[0] != network:
        raise InvalidMessage("network", f"le nœud {raw} appartient au réseau {known[0]}", value=network, node=raw)
    return raw


def _is_node_name(raw: Any) -> bool:
    return isinstance(raw, str) and NODE_RE.fullmatch(raw) is not None


def _msg_id(raw: Any, node: str) -> str:
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)  # last_seen peut être un horodatage numérique selon la configuration
    if not isinstance(raw, str) or not raw or len(raw) > MAX_MSG_ID or not raw.isprintable():
        raise InvalidMessage("msg_id", "identifiant de message absent ou invalide", value=raw, node=node)
    return raw


def _pick(source: Mapping[str, Any]) -> dict[str, Any]:
    """Les quatre mesures telles quelles : la validation vient après."""
    return {name: source.get(name) for name in MEASURE_FIELDS}


def _number(value: Any, default: Any) -> Any:
    """Nombre fini (bool exclu), sinon la valeur par défaut."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
        return default
    return value


def _query_token(value: Any) -> int | None:
    """Entier de 1 à 65535, sinon None. ChirpStack envoie `4711.0` : on accepte un flottant entier."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    return value if 1 <= value <= 65535 else None


def _lower(value: Any) -> Any:
    return value.lower() if isinstance(value, str) else value


def _match(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _ipv6(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 45:
        return None
    try:
        ipaddress.IPv6Address(value)
    except ValueError:
        return None
    return value


def _preview(value: Any) -> str | None:
    """Extrait court et sûr d'une valeur reçue, pour un rejet ou un journal."""
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text[:MAX_TEXT]


def _trim(details: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "value": d["value"][:MAX_TEXT]} if isinstance(d.get("value"), str) else d for d in details]
