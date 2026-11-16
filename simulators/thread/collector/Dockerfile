# Collecteur Thread : client CoAP (aiocoap) sur IPv6 et publication MQTT.
# Il s'exécute dans l'espace réseau de la passerelle (interface wpan0).
FROM python:3.12-slim

# Bibliothèque partagée du projet (contrat, client MQTT, journaux).
COPY common /tmp/common
RUN pip install --no-cache-dir /tmp/common aiocoap==0.4.17 && rm -rf /tmp/common

# Utilisateur non privilégié, distinct de celui des nœuds (uid 1000) : il lit
# l'annuaire du volume partagé mais pas les paramètres du réseau (clé réseau).
RUN useradd --uid 1001 --create-home collector \
    && mkdir -p /var/lib/tp-thread && chown 1000:1000 /var/lib/tp-thread

WORKDIR /app
COPY simulators/thread/collector/*.py /app/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER collector
CMD ["python", "/app/collector.py"]
