"""Simulateur Zigbee du TP IoT : trois nœuds et un coordinateur au format Zigbee2MQTT.

Modules :
- `zcl`         : modèle ZCL (clusters, attributs, types) et conversions d'unités ;
- `nodes`       : nœuds simulés (attributs, mesures, sommeil) ;
- `coordinator` : coordinateur qui parle le format Zigbee2MQTT ;
- `control`     : canal local (socket Unix) entre `simctl` et le processus ;
- `simctl`      : commande de simulation (contrat, section 9) ;
- `main`        : point d'entrée du service.
"""
