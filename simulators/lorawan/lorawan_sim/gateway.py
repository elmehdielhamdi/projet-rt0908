"""Passerelle LoRaWAN simulée qui parle UDP Semtech au Gateway Bridge, avec son propre socket (il répond à la source)."""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import time

from . import semtech
from .radio import UPLINK_CHANNELS_MHZ, Radio

log = logging.getLogger("lorawan-sim.gateway")

PULL_INTERVAL_S = 5            # le Gateway Bridge oublie une passerelle muette depuis 1 min
STATS_INTERVAL_S = 30          # = stats_interval déclaré dans ChirpStack
LINK_TIMEOUT_S = 30            # sans PULL_ACK pendant ce délai : on recrée le socket


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    def datagram_received(self, data: bytes, addr) -> None:
        self.gateway.on_datagram(data)

    def error_received(self, exc: Exception) -> None:
        # Typiquement « connexion refusée » (ICMP) tant que le Gateway Bridge n'écoute pas.
        log.debug("%s : erreur UDP %s", self.gateway.name, exc)


class Gateway:
    def __init__(self, name: str, eui: str, radio: Radio, host: str, port: int) -> None:
        self.name = name
        self.eui = eui.lower()
        self.radio = radio
        self.host = host
        self.port = port
        self.active = True
        self.transport: asyncio.DatagramTransport | None = None
        # Horloge interne en µs (compteur 32 bits du concentrateur), départ aléatoire.
        self._tmst_offset = random.randrange(1 << 32)
        self.last_pull_ack: float | None = None
        self._link_up = False
        self.rx_frames = 0
        self.tx_frames = 0
        self.rx_since_stat = 0
        self.tx_since_stat = 0
        self.down_since_stat = 0

    def tmst(self) -> int:
        return (int(time.monotonic() * 1_000_000) + self._tmst_offset) & 0xFFFFFFFF

    def _send(self, data: bytes) -> None:
        if self.transport is not None:
            self.transport.sendto(data)

    @staticmethod
    def _token() -> int:
        return random.randrange(1 << 16)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_pull = next_stat = 0.0
        while True:
            if self.transport is None:
                try:
                    # DNS refait à chaque socket : le Gateway Bridge a pu changer d'adresse.
                    self.transport, _ = await loop.create_datagram_endpoint(
                        lambda: _UdpProtocol(self), remote_addr=(self.host, self.port))
                    self.last_pull_ack = time.monotonic()
                    log.info("%s : socket UDP ouvert vers %s:%d", self.name, self.host, self.port)
                except OSError as exc:
                    log.warning("%s : Gateway Bridge injoignable (%s), nouvel essai dans 5 s", self.name, exc)
                    await asyncio.sleep(5)
                    continue

            now = time.monotonic()
            if self.active:
                if now >= next_pull:
                    self._send(semtech.build_pull_data(self._token(), self.eui))
                    next_pull = now + PULL_INTERVAL_S
                if now >= next_stat:
                    self._send_stats()
                    next_stat = now + STATS_INTERVAL_S
                if self.last_pull_ack is not None and now - self.last_pull_ack > LINK_TIMEOUT_S:
                    if self._link_up:
                        log.warning("%s : plus de réponse du Gateway Bridge, socket recréé", self.name)
                    self._link_up = False
                    self.transport.close()
                    self.transport = None
                    next_pull = 0.0
                    continue
            else:
                # Au redémarrage : PULL_DATA et statistiques immédiats.
                next_pull = next_stat = 0.0
                self._link_up = False
                self.last_pull_ack = now
            await asyncio.sleep(0.5)

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def _send_stats(self) -> None:
        stat = semtech.make_stat(rxnb=self.rx_since_stat, rxok=self.rx_since_stat, rxfw=self.rx_since_stat,
                                 dwnb=self.down_since_stat, txnb=self.tx_since_stat)
        self._send(semtech.build_push_data(self._token(), self.eui, {"stat": stat}))
        self.rx_since_stat = self.tx_since_stat = self.down_since_stat = 0

    def receive(self, phy: bytes, freq_mhz: float, datr: str, codr: str, rssi: int, snr: float) -> None:
        """Relaie au serveur, dans un PUSH_DATA, une trame entendue sur la radio."""
        if not self.active or self.transport is None:
            return
        chan = UPLINK_CHANNELS_MHZ.index(freq_mhz) if freq_mhz in UPLINK_CHANNELS_MHZ else 0
        rxpk = semtech.make_rxpk(phy, tmst=self.tmst(), freq_mhz=freq_mhz, chan=chan,
                                 datr=datr, codr=codr, rssi=rssi, lsnr=snr)
        self._send(semtech.build_push_data(self._token(), self.eui, {"rxpk": [rxpk]}))
        self.rx_frames += 1
        self.rx_since_stat += 1
        log.debug("%s : trame relayée (%d octets, RSSI %d dBm, SNR %.1f dB)", self.name, len(phy), rssi, snr)

    def on_datagram(self, data: bytes) -> None:
        try:
            pkt = semtech.parse_packet(data)
        except ValueError as exc:
            log.warning("%s : paquet UDP ignoré (%s)", self.name, exc)
            return
        if pkt.ident == semtech.PULL_ACK:
            self.last_pull_ack = time.monotonic()
            if not self._link_up:
                log.info("%s : enregistrée auprès du Gateway Bridge (PULL_ACK reçu)", self.name)
                self._link_up = True
        elif pkt.ident == semtech.PULL_RESP:
            self._on_pull_resp(pkt)

    def _on_pull_resp(self, pkt: semtech.Packet) -> None:
        """Le serveur demande l'émission d'une trame descendante."""
        if not self.active:
            return
        self.down_since_stat += 1
        txpk = (pkt.body or {}).get("txpk", {})
        try:
            phy = base64.b64decode(txpk["data"])
            freq = float(txpk["freq"])
            datr = str(txpk["datr"])
        except (KeyError, ValueError, TypeError):
            log.warning("%s : PULL_RESP mal formé, ignoré", self.name)
            return

        # `tmst` demandé = tmst de la trame montante + 1 s (RX1) ou 2 s (RX2), 5 s / 6 s pour un Join Accept.
        delay_us = 0
        if "tmst" in txpk:
            delay_us = (int(txpk["tmst"]) - self.tmst()) & 0xFFFFFFFF
            if delay_us > (1 << 31):        # instant déjà passé : on émet tout de suite
                delay_us = 0

        self._send(semtech.build_tx_ack(pkt.token, self.eui, "NONE"))
        asyncio.get_running_loop().call_later(delay_us / 1e6, self._transmit, phy, freq, datr)
        log.info("%s : message descendant programmé dans %.3f s (%.3f MHz, %s)", self.name, delay_us / 1e6, freq, datr)

    def _transmit(self, phy: bytes, freq: float, datr: str) -> None:
        self.tx_frames += 1
        self.tx_since_stat += 1
        self.radio.downlink(self.name, phy, freq, datr)
