# TP IoT — supervision de capteurs sur trois réseaux simulés

Plateforme qui supervise des capteurs répartis sur trois réseaux simulés dans Docker : LoRaWAN, Zigbee et Thread. Projet de l'UE RT0908 (Master 2 DAS, Université de Reims Champagne-Ardenne).

## Démarrage

Seul Docker est nécessaire, avec Compose.

```bash
docker compose up
```

Aucune autre action n'est requise : les secrets sont générés au premier démarrage, les réseaux, les passerelles et les nœuds sont créés automatiquement.

- La première fois, la construction des images prend quelques minutes et demande un accès à Internet (images Docker, paquets Python, sources d'OpenThread compilées sur place). L'exécution, elle, est entièrement locale.
- Ensuite, les dix nœuds sont en ligne environ 45 secondes après la commande, sur une machine au repos.
- Après une mise à jour du dépôt, repartir d'images à jour : `docker compose down`, puis `docker compose up --build`.

| Interface | Adresse | Accès |
|---|---|---|
| Tableau de bord | <http://localhost:8000> | Libre |
| ChirpStack (administration LoRaWAN) | <http://localhost:8090> | Compte `admin`, mot de passe généré (voir ci-dessous) |

Mot de passe du compte `admin` de ChirpStack, différent à chaque installation :

```bash
docker compose exec chirpstack cat /run/tp-secrets/chirpstack/admin_password
```

Pour tout arrêter, puis pour repartir de zéro (volumes et secrets supprimés) :

```bash
docker compose down
```

```bash
docker compose down -v
```

## Prérequis et limites connues

- Docker Engine récent avec Compose v2, lancé en mode normal (pas en mode sans privilèges) : le service `thread-gateway` a besoin du périphérique `/dev/net/tun` et de la capacité `NET_ADMIN` pour créer l'interface réseau du maillage Thread. Aucun service n'utilise `privileged`.
- Testé sur Mac à processeur ARM et sur Linux x86 (Ubuntu 24.04, Docker 28). Sur un Mac ARM, ne pas forcer les images en x86 : la radio simulée d'OpenThread ne fonctionne pas sous émulation.
- Ports de l'hôte utilisés : 8000 et 8090. Le broker MQTT, la base de données et le port UDP des passerelles ne sont pas publiés.

## Ce qui tourne

Dix nœuds, tous simulés : `lora-01` à `lora-03` (LoRaWAN, classe A), `zb-01` à `zb-03` (Zigbee, dont deux endormis par périodes), `th-01` à `th-04` (Thread : Leader, routeur, terminal, terminal endormi).

| Service | Rôle |
|---|---|
| `secrets-init` | Génère mots de passe, clés et certificat TLS du broker au premier démarrage, dans un volume |
| `mosquitto` | Broker MQTT : TLS, authentification, droits par topic, persistance |
| `postgres` | Bases de ChirpStack et de la plateforme |
| `redis`, `chirpstack`, `gateway-bridge` | Serveur réseau LoRaWAN et pont des passerelles |
| `chirpstack-init` | Provisionnement de ChirpStack par son API, dont le changement du mot de passe `admin` |
| `chirpstack-ui` | Relais qui publie l'interface de ChirpStack, démarré seulement après `chirpstack-init` |
| `lorawan-sim` | Trois nœuds et deux passerelles LoRaWAN simulés, trames chiffrées avec MIC |
| `zigbee-sim` | Coordinateur et trois nœuds Zigbee simulés, au format Zigbee2MQTT |
| `thread-leader`, `thread-router`, `thread-ed`, `thread-sed` | Nœuds de la pile OpenThread, chacun avec une ressource CoAP |
| `thread-gateway` | Nœud OpenThread hôte, qui donne un accès IPv6 au maillage, et collecteur qui lit les nœuds en CoAP par leur adresse stable |
| `ingest` | Normalise, valide, dédoublonne, stocke et compte les mesures |
| `api` | API, interrogation des nœuds, tableau de bord |

## Agir sur la simulation

Les simulateurs LoRaWAN et Zigbee fournissent la commande `simctl`, pour déclencher les situations à démontrer :

```bash
docker compose exec lorawan-sim simctl replay lora-01
```

```bash
docker compose exec zigbee-sim simctl sleep zb-02 45
```

| Simulateur | Action | Effet |
|---|---|---|
| `lorawan-sim` | `stop <nœud>`, `start <nœud>` | Arrête ou relance un nœud (nouvelle activation au retour) |
| `lorawan-sim` | `replay <nœud>` | Réémet la dernière trame à l'identique |
| `lorawan-sim` | `bad <nœud>` | La prochaine mesure est hors plage |
| `lorawan-sim` | `gateway-stop <passerelle>`, `gateway-start <passerelle>` | Arrête ou relance `gw-01` ou `gw-02` |
| `zigbee-sim` | `stop <nœud>`, `start <nœud>` | Arrête ou relance un nœud |
| `zigbee-sim` | `sleep <nœud> <secondes>`, `wake <nœud>` | Endort un nœud pour une durée, ou le réveille |
| `zigbee-sim` | `duplicate <nœud>` | Republie le dernier état à l'identique |
| `zigbee-sim` | `bad <nœud>` | La prochaine mesure est hors plage |
| les deux | `status` | État de chaque nœud |

Les nœuds Thread ont chacun leur conteneur : on les arrête et on les relance avec Docker, et `simctl bad` s'y lance sans argument.

```bash
docker compose stop thread-ed
```

```bash
docker compose exec thread-router simctl bad
```

## Organisation du dépôt

| Dossier | Contenu |
|---|---|
| `init/` | Services d'initialisation : secrets, provisionnement de ChirpStack |
| `config/` | Configuration des logiciels existants (Mosquitto, PostgreSQL, ChirpStack) |
| `common/` | Bibliothèque Python partagée par nos services |
| `simulators/` | Simulateurs des trois réseaux |
| `platform/` | Ingestion, API et tableau de bord |
