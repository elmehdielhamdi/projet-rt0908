#!/bin/sh
# Point d'entrée du conteneur ChirpStack.
#
# ChirpStack ne sait pas lire un secret dans un fichier, mais remplace les
# `$NOM` de sa configuration par les variables d'environnement. Ce script lit
# donc les secrets dans le volume (monté en lecture seule), les exporte, puis
# remplace le shell par ChirpStack (exec : ChirpStack reçoit directement SIGTERM).
#
# Les noms TP_CS_* ont été choisis pour qu'aucun ne soit le préfixe d'un autre :
# ChirpStack fait un simple remplacement de texte.
set -eu

S=/run/tp-secrets

TP_CS_PG_PASSWORD="$(cat "$S/postgres/chirpstack")"
TP_CS_MQTT_PASSWORD="$(cat "$S/mqtt/chirpstack")"
TP_CS_API_SECRET="$(cat "$S/chirpstack/api_secret")"
export TP_CS_PG_PASSWORD TP_CS_MQTT_PASSWORD TP_CS_API_SECRET

exec /usr/bin/chirpstack "$@"
