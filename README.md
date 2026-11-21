# TP IoT — supervision de capteurs sur trois réseaux simulés

Plateforme qui supervise des capteurs répartis sur trois réseaux simulés dans Docker : LoRaWAN, Zigbee et Thread. Projet de l'UE RT0908 (Master 2 DAS, Université de Reims Champagne-Ardenne).

## Démarrage

Seul Docker est nécessaire, avec Compose.

```bash
docker compose up
```

Aucune autre action n'est requise : les secrets sont générés au premier démarrage, les réseaux, les passerelles et les nœuds sont créés automatiquement.

- La première fois, la construction des images prend quelques minutes (la pile OpenThread est compilée depuis ses sources).
- Ensuite, les dix nœuds sont en ligne environ 45 secondes après la commande.

| Interface | Adresse | Accès |
|---|---|---|
| Tableau de bord | <http://localhost:8000> | Libre |
| ChirpStack (administration LoRaWAN) | <http://localhost:8090> | Compte `admin`, mot de passe généré (voir ci-dessous) |

Mot de passe du compte `admin` de ChirpStack, différent à chaque installation :

```bash
docker compose exec chirpstack cat /run/tp-secrets/chirpstack/admin_password
```

Pour changer les ports publiés :

```bash
PORT_TABLEAU=8001 PORT_CHIRPSTACK=8091 docker compose up
```

Les deux interfaces ne sont joignables que depuis la machine qui exécute Docker. Pour les ouvrir aux autres postes du réseau, il faut publier sur toutes les adresses et déclarer le nom ou l'adresse par lequel la machine sera appelée (ici `192.168.1.20`, à adapter) :

```bash
ADRESSE_ECOUTE=0.0.0.0 TP_API_ALLOWED_HOSTS=localhost,127.0.0.1,192.168.1.20 docker compose up
```

Le tableau de bord n'a pas d'authentification : n'ouvrir ces ports que sur un réseau de confiance.

Pour tout arrêter, puis pour repartir de zéro (volumes et secrets supprimés) :

```bash
docker compose down
```

```bash
docker compose down -v
```

## Prérequis et limites connues

- Docker Engine récent avec Compose v2, lancé en mode normal (pas en mode sans privilèges) : le service `thread-gateway` a besoin du périphérique `/dev/net/tun` et de quatre capacités (`NET_ADMIN`, `NET_RAW`, `SETUID`, `SETGID`) pour créer l'interface réseau du maillage Thread. Aucun service n'utilise `privileged`.
- Développé et testé sur Mac à processeur ARM. Les images se construisent aussi pour x86 ; l'exécution sur x86 n'a pas pu être vérifiée par émulation (la radio simulée d'OpenThread n'y fonctionne pas) et reste à confirmer sur une machine Linux x86.
- Ports de l'hôte utilisés : 8000 et 8090, sur l'adresse locale `127.0.0.1` seulement. Le broker MQTT, la base de données et le port UDP des passerelles ne sont pas publiés.

## Ce qui tourne

Dix nœuds, tous simulés : `lora-01` à `lora-03` (LoRaWAN, classe A), `zb-01` à `zb-03` (Zigbee, dont deux endormis par périodes), `th-01` à `th-04` (Thread : Leader, routeur, terminal, terminal endormi).

| Service | Rôle |
|---|---|
| `secrets-init` | Génère mots de passe et clés au premier démarrage, dans un volume |
| `mosquitto` | Broker MQTT : authentification, droits par topic, persistance |
| `postgres` | Bases de ChirpStack et de la plateforme |
| `redis`, `chirpstack`, `gateway-bridge` | Serveur réseau LoRaWAN et pont des passerelles |
| `chirpstack-init` | Provisionnement de ChirpStack par son API, dont le changement du mot de passe `admin` |
| `chirpstack-ui` | Relais qui publie l'interface de ChirpStack, démarré seulement après `chirpstack-init` |
| `lorawan-sim` | Trois nœuds et deux passerelles LoRaWAN simulés, trames chiffrées avec MIC |
| `zigbee-sim` | Coordinateur et trois nœuds Zigbee simulés, au format Zigbee2MQTT |
| `thread-leader`, `thread-router`, `thread-ed`, `thread-sed` | Nœuds de la pile OpenThread, chacun avec une ressource CoAP |
| `thread-gateway` | Nœud OpenThread hôte, qui donne un accès IPv6 au maillage, et collecteur qui lit les nœuds en CoAP par leur adresse stable |
| `ingest` | Normalise, valide, dédoublonne, stocke et compte les mesures |
| `api` | API, flux en direct, interrogation des nœuds, tableau de bord |

Le fonctionnement détaillé est dans `docs/contrats.md` (contrat entre les composants) et dans le fichier `NOTES.md` de chaque dossier.

## Agir sur la simulation

Chaque simulateur fournit la commande `simctl` :

```bash
docker compose exec zigbee-sim simctl status
```

```bash
docker compose exec lorawan-sim simctl replay lora-01
```

```bash
docker compose exec zigbee-sim simctl sleep zb-02 120
```

Les nœuds Thread ont chacun leur conteneur :

```bash
docker compose stop thread-ed
```

La liste complète des actions est dans la section 9 de `docs/contrats.md`. Les scénarios de robustesse du sujet sont dans `scenarios/`.

## Organisation du dépôt

| Dossier | Contenu |
|---|---|
| `docs/` | Contrat entre les composants, rapport, déroulé de la vidéo, maquette de l'interface |
| `init/` | Services d'initialisation : secrets, provisionnement de ChirpStack |
| `config/` | Configuration des logiciels existants (Mosquitto, PostgreSQL, ChirpStack) |
| `common/` | Bibliothèque Python partagée par nos services |
| `simulators/` | Simulateurs des trois réseaux |
| `platform/` | Ingestion, API et tableau de bord |
| `scenarios/` | Scripts des scénarios de robustesse |
| `tests/` | Test de bout en bout et test de reprise des services |

Chaque composant a ses propres tests automatisés, décrits dans son `NOTES.md`.
