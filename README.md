# TP IoT — supervision de capteurs sur trois réseaux simulés

Plateforme qui supervise des capteurs répartis sur trois réseaux simulés dans Docker : LoRaWAN, Zigbee et Thread. Projet de l'UE RT0908 (Master 2 DAS, Université de Reims Champagne-Ardenne).

> Projet en cours de construction. Ce fichier sera complété au fil des étapes.

## Démarrage

Seul Docker est nécessaire (Docker Engine 27 ou plus récent, avec Compose).

```bash
docker compose up
```

Aucune autre action n'est requise : les secrets sont générés au premier démarrage, les réseaux et les nœuds sont créés automatiquement.

Pour repartir de zéro, volumes compris :

```bash
docker compose down -v
```

## Organisation du dépôt

| Dossier | Contenu |
|---|---|
| `docs/` | Contrat entre les composants (`contrats.md`), rapport, maquette de l'interface |
| `init/` | Services d'initialisation : secrets, provisionnement de ChirpStack |
| `config/` | Configuration des logiciels existants (Mosquitto, PostgreSQL, ChirpStack) |
| `common/` | Bibliothèque Python partagée par nos services |
| `simulators/` | Simulateurs des trois réseaux |
| `platform/` | Ingestion, API et tableau de bord |
| `scenarios/` | Scripts des scénarios de robustesse |
| `tests/` | Tests unitaires et test de bout en bout |
