#!/bin/sh
# Crée les bases et les rôles ; PostgreSQL ne lance ce script que sur un volume de données vide.
set -eu

cs_pw="$(cat /run/tp-secrets/postgres/chirpstack)"
pf_pw="$(cat /run/tp-secrets/postgres/platform)"

# Mots de passe alphanumériques : on peut les mettre tels quels entre apostrophes.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" <<EOSQL
CREATE ROLE chirpstack LOGIN PASSWORD '${cs_pw}';
CREATE DATABASE chirpstack OWNER chirpstack;
CREATE ROLE platform LOGIN PASSWORD '${pf_pw}';
CREATE DATABASE platform OWNER platform;
EOSQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname chirpstack <<EOSQL
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS hstore;
EOSQL
