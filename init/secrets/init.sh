#!/bin/sh
# Génère les secrets sans jamais régénérer un secret existant (la base et le broker le refuseraient).
set -eu

S=/secrets
umask 022

# Alphanumérique seulement : sûr dans une commande SQL ou shell.
rand() { head -c 96 /dev/urandom | base64 | tr -d '/+=\n' | cut -c1-"$1"; }
hex() { head -c "$1" /dev/urandom | od -An -v -tx1 | tr -d ' \n'; }

# Crée le secret $1 de longueur $2 s'il n'existe pas encore.
gen() {
    f="$S/$1"
    if [ ! -s "$f" ]; then
        mkdir -p "$(dirname "$f")"
        rand "${2:-32}" > "$f"
        echo "secret créé : $1"
    fi
}

MQTT_USERS="chirpstack gateway-bridge zigbee-sim thread-collector ingest api health"
for u in $MQTT_USERS; do gen "mqtt/$u" 32; done

gen postgres/superuser 32
gen postgres/chirpstack 32
gen postgres/platform 32
gen chirpstack/api_secret 48
gen chirpstack/admin_password 24

# Identifiants LoRaWAN fixes, une AppKey aléatoire par nœud.
f="$S/lorawan/devices.json"
if [ ! -s "$f" ]; then
    mkdir -p "$S/lorawan"
    cat > "$f" <<EOF
{
  "join_eui": "0000000000000000",
  "gateways": [
    {"name": "gw-01", "gateway_id": "0016c001ff000001"},
    {"name": "gw-02", "gateway_id": "0016c001ff000002"}
  ],
  "devices": [
    {"name": "lora-01", "dev_eui": "70b3d57ed0000001", "app_key": "$(hex 16)"},
    {"name": "lora-02", "dev_eui": "70b3d57ed0000002", "app_key": "$(hex 16)"},
    {"name": "lora-03", "dev_eui": "70b3d57ed0000003", "app_key": "$(hex 16)"}
  ]
}
EOF
    echo "secret créé : lorawan/devices.json"
fi

# Mots de passe hachés du broker : reconstruits s'il manque le fichier ou un utilisateur.
mkdir -p "$S/mosquitto"
p="$S/mosquitto/passwd"
rebuild=0
[ -s "$p" ] || rebuild=1
for u in $MQTT_USERS; do grep -q "^$u:" "$p" 2>/dev/null || rebuild=1; done
if [ "$rebuild" = 1 ]; then
    tmp="$p.tmp"
    : > "$tmp"
    chmod 600 "$tmp"
    for u in $MQTT_USERS; do mosquitto_passwd -b "$tmp" "$u" "$(cat "$S/mqtt/$u")"; done
    mv "$tmp" "$p"
    echo "fichier de mots de passe du broker construit"
fi

# ACL copiée à chaque démarrage pour lui donner le bon propriétaire.
cp /config-mosquitto/acl "$S/mosquitto/acl"

# Le broker tourne sous l'uid 1883 et exige d'être propriétaire de ses fichiers.
chown 1883:1883 "$p" "$S/mosquitto/acl"
chmod 600 "$p" "$S/mosquitto/acl"

echo "secrets prêts"
