#!/bin/sh
# Point d'entrée du conteneur Gateway Bridge.
#
# Le Gateway Bridge ne lit pas de secret dans un fichier, mais toute clé de sa
# configuration peut être remplacée par une variable d'environnement. Ce script
# exporte le mot de passe MQTT lu dans le volume de secrets, puis remplace le
# shell par le Gateway Bridge (exec : il reçoit directement SIGTERM).
set -eu

INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD="$(cat /run/tp-secrets/mqtt/gateway-bridge)"
export INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD

exec /usr/bin/chirpstack-gateway-bridge -c /etc/chirpstack-gateway-bridge/chirpstack-gateway-bridge.toml
