#!/bin/sh
# Exporte les secrets : ChirpStack ne lit pas de fichier, mais remplace les $NOM de sa config par l'environnement.
# Aucun nom TP_CS_* n'est le préfixe d'un autre, car ce remplacement est textuel.
set -eu

S=/run/tp-secrets

TP_CS_PG_PASSWORD="$(cat "$S/postgres/chirpstack")"
TP_CS_MQTT_PASSWORD="$(cat "$S/mqtt/chirpstack")"
TP_CS_API_SECRET="$(cat "$S/chirpstack/api_secret")"
export TP_CS_PG_PASSWORD TP_CS_MQTT_PASSWORD TP_CS_API_SECRET

exec /usr/bin/chirpstack "$@"
