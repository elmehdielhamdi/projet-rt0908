"""Nœud LoRaWAN classe A simulé (il ne reçoit qu'en RX1/RX2 après une émission) : OTAA, mesures, interrogations."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass

from iotcommon.constants import (
    LORAWAN_FPORT_MEASURE,
    LORAWAN_FPORT_QUERY_DOWN,
    LORAWAN_FPORT_QUERY_REPLY,
    PERIODS_S,
)

from . import lorawan
from .payload import Measure, decode_query_command, encode_measure, encode_query_reply
from .radio import UPLINK_CHANNELS_MHZ, Radio

log = logging.getLogger("lorawan-sim.node")

PERIOD_S = PERIODS_S["lorawan"]
JOIN_ACCEPT_DELAY2_S = 6                 # RX2 d'un Join Accept (JOIN_ACCEPT_DELAY1 = 5 s)
RX_MARGIN_S = 0.7                        # marge après l'ouverture de RX2


@dataclass
class Session:
    """Contexte de sécurité obtenu par l'activation OTAA."""
    dev_addr: str
    nwk_s_key: bytes
    app_s_key: bytes
    rx1_delay_s: int
    fcnt_up: int = 0


class Sensor:
    """Capteur fictif : valeurs plausibles qui évoluent lentement."""

    def __init__(self, name: str) -> None:
        rnd = random.Random(name)
        self.base_t = rnd.uniform(17.0, 24.0)
        self.base_h = rnd.uniform(38.0, 60.0)
        self.base_p = rnd.uniform(1005.0, 1020.0)
        self.battery = 100.0
        self.phase = rnd.uniform(0, 2 * math.pi)

    def read(self, out_of_range: bool = False) -> Measure:
        t = time.time() / 600 + self.phase  # oscillation lente (période ~1 h)
        self.battery = max(5.0, self.battery - 0.01)
        m = Measure(
            temperature=round(self.base_t + 1.5 * math.sin(t) + random.gauss(0, 0.1), 2),
            humidity=round(min(100, max(0, self.base_h - 3 * math.sin(t) + random.gauss(0, 0.3))), 2),
            pressure=round(self.base_p + random.gauss(0, 0.3), 1),
            battery=round(self.battery),
        )
        if out_of_range:
            m.temperature = 85.0  # hors de la plage −40…60 °C : l'ingestion doit rejeter
        return m


class Node:
    def __init__(self, name: str, dev_eui: str, join_eui: str, app_key: str, radio: Radio) -> None:
        self.name = name
        self.dev_eui = dev_eui.lower()
        self.join_eui = join_eui.lower()
        self.app_key = bytes.fromhex(app_key)   # secret : jamais journalisé
        self.radio = radio
        self.sensor = Sensor(name)
        self.session: Session | None = None
        self.state = "eteint"
        self.task: asyncio.Task | None = None
        self.bad_next = False
        self.last_uplink: tuple[bytes, float] | None = None   # (trame, fréquence) pour `replay`
        self._used_nonces: set[int] = set()
        self._rx_queue: asyncio.Queue | None = None

    def start(self, initial_delay: float = 0.0) -> bool:
        """Met le nœud sous tension. Renvoie False s'il l'était déjà."""
        if self.task is not None and not self.task.done():
            return False
        self.state = "demarrage"
        self.task = asyncio.get_running_loop().create_task(self._run(initial_delay), name=self.name)
        return True

    def stop(self) -> bool:
        """Coupe l'alimentation : la session (clés, compteurs) est perdue."""
        if self.task is None or self.task.done():
            return False
        self.task.cancel()
        self.task = None
        self.session = None
        self.last_uplink = None
        self._rx_queue = None
        self.state = "eteint"
        log.info("%s : arrêté (session perdue)", self.name)
        return True

    async def _run(self, initial_delay: float) -> None:
        await asyncio.sleep(initial_delay)
        while True:
            if self.session is None:
                await self._join()
                continue
            token = await self._send_uplink(LORAWAN_FPORT_MEASURE, encode_measure(self._read()))
            # Interrogation reçue : réponse immédiate sur le port 2, sans attendre la période.
            while token is not None and self.session is not None:
                token = await self._send_uplink(LORAWAN_FPORT_QUERY_REPLY, encode_query_reply(token, self._read()))
            await asyncio.sleep(PERIOD_S + random.uniform(-1.0, 1.0))

    def _read(self) -> Measure:
        m = self.sensor.read(out_of_range=self.bad_next)
        if self.bad_next:
            log.info("%s : mesure volontairement hors plage (température %.1f °C)", self.name, m.temperature)
            self.bad_next = False
        return m

    def on_air(self, phy: bytes, freq_mhz: float, datr: str, gateway: str) -> None:
        if self._rx_queue is not None:
            self._rx_queue.put_nowait((phy, gateway))

    async def _transmit_and_listen(self, phy: bytes, listen_s: float, accept) -> object | None:
        """Émet puis écoute en continu jusqu'à la fin de RX2 ; c'est la passerelle qui respecte RX1/RX2."""
        freq = random.choice(UPLINK_CHANNELS_MHZ)
        self._rx_queue = asyncio.Queue()
        heard = self.radio.uplink(self.name, phy, freq)
        self.last_uplink = (phy, freq)
        if heard == 0:
            log.warning("%s : aucune passerelle en marche n'a entendu la trame", self.name)
        deadline = asyncio.get_running_loop().time() + listen_s
        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                try:
                    frame, gateway = await asyncio.wait_for(self._rx_queue.get(), remaining)
                except asyncio.TimeoutError:
                    return None
                result = accept(frame, gateway)
                if result is not None:
                    return result
        finally:
            self._rx_queue = None

    def _new_dev_nonce(self) -> int:
        """DevNonce aléatoire jamais réutilisé : ChirpStack refuse un DevNonce déjà vu (anti-rejeu)."""
        while True:
            nonce = random.randrange(1 << 16)
            if nonce not in self._used_nonces:
                self._used_nonces.add(nonce)
                return nonce

    async def _join(self) -> None:
        self.state = "activation"
        backoff = 10.0
        while self.session is None:
            dev_nonce = self._new_dev_nonce()
            phy = lorawan.build_join_request(self.app_key, self.join_eui, self.dev_eui, dev_nonce)
            log.info("%s : Join Request envoyé (DevEUI %s, DevNonce %d)", self.name, self.dev_eui, dev_nonce)

            def accept(frame: bytes, _gateway: str):
                try:
                    return lorawan.parse_join_accept(self.app_key, frame)
                except ValueError:  # autre trame, ou Join Accept d'un autre nœud (MIC invalide)
                    return None

            ja = await self._transmit_and_listen(phy, JOIN_ACCEPT_DELAY2_S + RX_MARGIN_S, accept)
            if ja is not None:
                nwk_s_key, app_s_key = lorawan.derive_session_keys(self.app_key, ja.join_nonce, ja.net_id, dev_nonce)
                self.session = Session(ja.dev_addr, nwk_s_key, app_s_key, rx1_delay_s=max(1, ja.rx_delay))
                self.state = "actif"
                log.info("%s : activé, DevAddr %s (JoinNonce %d)", self.name, ja.dev_addr, ja.join_nonce)
                return
            wait = backoff + random.uniform(0, 5)
            log.warning("%s : pas de Join Accept (ChirpStack pas prêt ?), nouvel essai dans %.0f s", self.name, wait)
            await asyncio.sleep(wait)
            backoff = min(backoff * 2, 60.0)

    async def _send_uplink(self, fport: int, payload: bytes) -> int | None:
        """Émet une trame de données. Renvoie le jeton d'une interrogation reçue, sinon None."""
        s = self.session
        assert s is not None
        phy = lorawan.build_data_uplink(s.nwk_s_key, s.app_s_key, s.dev_addr, s.fcnt_up, fport, payload)
        log.info("%s : trame montante FCnt %d, port %d, %d octets chiffrés", self.name, s.fcnt_up, fport, len(payload))
        s.fcnt_up += 1

        down = await self._transmit_and_listen(phy, s.rx1_delay_s + 1 + RX_MARGIN_S, self._accept_downlink)
        if down is None:
            return None
        return self._handle_downlink(down)

    def _accept_downlink(self, frame: bytes, gateway: str):
        s = self.session
        if s is None or lorawan.peek_dev_addr(frame) != s.dev_addr:
            return None
        try:
            down = lorawan.parse_data_downlink(s.nwk_s_key, s.app_s_key, frame)
        except lorawan.MicError:
            log.warning("%s : trame descendante au MIC invalide, ignorée", self.name)
            return None
        log.info("%s : message descendant reçu via %s (FCnt %d, port %s)", self.name, gateway, down.fcnt, down.fport)
        return down

    def _handle_downlink(self, down: lorawan.DataDown) -> int | None:
        if down.fport == LORAWAN_FPORT_QUERY_DOWN:
            token = decode_query_command(down.payload)
            if token is not None:
                log.info("%s : interrogation reçue (jeton %d), réponse immédiate sur le port %d",
                         self.name, token, LORAWAN_FPORT_QUERY_REPLY)
                return token
            log.warning("%s : commande inconnue sur le port %d : %s", self.name, down.fport, down.payload.hex())
        return None

    def replay(self) -> tuple[bool, str]:
        """Réémet à l'identique la dernière trame montante (même compteur, même MIC)."""
        if self.last_uplink is None:
            return False, f"{self.name} : aucune trame à rejouer"
        phy, freq = self.last_uplink
        self.radio.uplink(self.name, phy, freq)
        fcnt = int.from_bytes(phy[6:8], "little") if phy[0] & 0xE0 != lorawan.MTYPE_JOIN_REQUEST else None
        log.info("%s : trame rejouée à l'identique (FCnt %s)", self.name, fcnt)
        return True, f"{self.name} : dernière trame réémise à l'identique (FCnt {fcnt})"
