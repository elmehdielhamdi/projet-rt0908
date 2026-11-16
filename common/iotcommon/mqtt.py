"""Client MQTT commun (contrat, section 11).

Il applique les règles partagées : identifiant client fixe, session persistante,
QoS 1, réabonnement à chaque connexion, dernière volonté `offline` retenue,
reconnexion sans fin avec délai croissant.
"""

from __future__ import annotations

import logging
import os
from typing import Callable, Iterable

import paho.mqtt.client as mqtt

from .constants import MQTT_HOST, MQTT_PORT, MQTT_QOS, topic_service_status
from .secrets import read_secret

log = logging.getLogger("mqtt")

MessageHandler = Callable[[str, bytes], None]


def make_client(
    user: str,
    *,
    subscriptions: Iterable[str] = (),
    on_message: MessageHandler | None = None,
    on_ready: Callable[[mqtt.Client], None] | None = None,
) -> mqtt.Client:
    """Prépare un client MQTT pour l'utilisateur `user` (voir la table des droits).

    - `subscriptions` : topics auxquels s'abonner (QoS 1) à chaque connexion ;
    - `on_message(topic, payload)` : appelé pour chaque message reçu ;
    - `on_ready(client)` : appelé après chaque connexion réussie, pour republier
      un état retenu par exemple.

    Appeler ensuite `start(client)`.
    """
    topics = list(subscriptions)
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"tp-{user}",
        clean_session=False,
    )
    client.username_pw_set(user, read_secret(f"mqtt/{user}"))
    client.will_set(topic_service_status(user), "offline", qos=MQTT_QOS, retain=True)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def _on_connect(c, _userdata, _flags, reason_code, _properties):
        if reason_code.is_failure:
            log.warning("connexion au broker refusée : %s", reason_code)
            return
        log.info("connecté au broker en tant que %s", user)
        for topic in topics:
            c.subscribe(topic, qos=MQTT_QOS)
        c.publish(topic_service_status(user), "online", qos=MQTT_QOS, retain=True)
        if on_ready is not None:
            on_ready(c)

    def _on_disconnect(_c, _userdata, _flags, reason_code, _properties):
        if reason_code == 0:
            log.info("déconnecté du broker (arrêt demandé)")
        else:
            log.warning("déconnecté du broker (%s), reconnexion automatique", reason_code)

    def _on_message(_c, _userdata, message):
        if on_message is None:
            return
        try:
            on_message(message.topic, message.payload)
        except Exception:  # un message fautif ne doit jamais arrêter le service
            log.exception("erreur pendant le traitement d'un message de %s", message.topic)

    client.on_connect = _on_connect
    client.on_disconnect = _on_disconnect
    client.on_message = _on_message
    return client


def start(client: mqtt.Client) -> None:
    """Lance la connexion en arrière-plan. Réessaie sans fin si le broker est injoignable."""
    host = os.environ.get("TP_MQTT_HOST", MQTT_HOST)
    port = int(os.environ.get("TP_MQTT_PORT", MQTT_PORT))
    client.connect_async(host, port, keepalive=30)
    client.loop_start()


def stop(client: mqtt.Client, user: str) -> None:
    """Arrêt propre : publie `offline` puis ferme la connexion."""
    try:
        info = client.publish(topic_service_status(user), "offline", qos=MQTT_QOS, retain=True)
        info.wait_for_publish(timeout=2)
    except Exception:
        pass
    client.disconnect()
    client.loop_stop()
