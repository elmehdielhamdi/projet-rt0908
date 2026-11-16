#!/bin/sh
# Création des bases et des rôles au premier démarrage de PostgreSQL.
# Ce script ne s'exécute que sur un volume de données vide.
set -eu

cs_pw="$(cat /run/tp-secrets/postgres/chirpstack)"
pf_pw="$(cat /run/tp-secrets/postgres/platform)"

# Les mots de passe sont alphanumériques (voir init/secrets/init.sh),
# ils peuvent donc être placés tels quels entre apostrophes.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" <<EOSQL
CREATE ROLE chirpstack LOGIN PASSWORD '${cs_pw}';
CREATE DATABASE chirpstack OWNER chirpstack;
CREATE ROLE platform LOGIN PASSWORD '${pf_pw}';
CREATE DATABASE platform OWNER platform;
EOSQL

# Extensions exigées par ChirpStack dans sa base.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname chirpstack <<EOSQL
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS hstore;
EOSQL
