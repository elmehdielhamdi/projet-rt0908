#!/bin/sh
# Exporte le mot de passe MQTT en variable : le Gateway Bridge ne lit pas de secret dans un fichier.
set -eu

INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD="$(cat /run/tp-secrets/mqtt/gateway-bridge)"
export INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD

exec /usr/bin/chirpstack-gateway-bridge -c /etc/chirpstack-gateway-bridge/chirpstack-gateway-bridge.toml
