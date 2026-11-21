# Image partagée par tous les nœuds Thread (th-01 à th-04) et par la passerelle
# (qui fait aussi tourner le collecteur, sous un utilisateur distinct).
#
# Étape 1 : construction d'OpenThread à partir d'une version figée des sources
# officielles (étiquette + condensé de commit vérifié), pour la plate-forme
# « simulation » (radio simulée en multidiffusion UDP) et pour la plate-forme
# « posix » (ot-daemon, qui crée l'interface wpan0 de la passerelle).
# Étape 2 : image d'exécution légère, avec seulement les binaires utiles.

FROM python:3.12-slim AS build

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake ninja-build git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Version d'OpenThread figée : l'étiquette ET le commit attendu (vérifié).
ARG OT_TAG=v2026.11.0
ARG OT_COMMIT=c6872259f4194fb76c7d333bda209343e8c88e71

WORKDIR /src
RUN git clone --depth 1 --branch "${OT_TAG}" https://github.com/openthread/openthread.git . \
    && test "$(git rev-parse HEAD)" = "${OT_COMMIT}" \
    && git submodule update --init --recursive --depth 1

# La ressource CoAP de la ligne de commande est limitée à 15 caractères
# (kMaxBufferSize = 16). Notre charge JSON en fait environ 60 : on relève la
# limite à 128 octets. Le grep fait échouer la construction si le motif change.
RUN sed -i 's/kMaxBufferSize = 16;/kMaxBufferSize = 128;/' src/cli/cli_coap.hpp \
    && grep -q 'kMaxBufferSize = 128;' src/cli/cli_coap.hpp

# Options communes : CoAP (ressource /sensor), ping (diagnostic).
ARG OT_COMMON="-DOT_COAP=ON -DOT_PING_SENDER=ON -DOT_LINKER_MAP=OFF -DCMAKE_BUILD_TYPE=Release"

# Nœuds simulés : ot-cli-ftd (Leader, routeur), ot-cli-mtd (terminaux),
# ot-rcp (coprocesseur radio simulé piloté par ot-daemon).
RUN cmake -S . -B build/sim -GNinja -DOT_PLATFORM=simulation ${OT_COMMON} \
    && ninja -C build/sim ot-cli-ftd ot-cli-mtd ot-rcp

# Nœud hôte : ot-daemon + ot-ctl (plate-forme posix, interface wpan0 via tun).
RUN cmake -S . -B build/posix -GNinja -DOT_PLATFORM=posix -DOT_DAEMON=ON ${OT_COMMON} \
    && ninja -C build/posix ot-daemon ot-ctl

RUN mkdir -p /out \
    && cp build/sim/examples/apps/cli/ot-cli-ftd build/sim/examples/apps/cli/ot-cli-mtd \
          build/sim/examples/apps/ncp/ot-rcp build/posix/src/posix/ot-daemon build/posix/src/posix/ot-ctl /out/ \
    && strip /out/*


FROM python:3.12-slim

# iproute2 : choix de l'interface radio (ip addr) et diagnostic (ip -6 route) ;
# iputils-ping : démonstration `ping -6 <ML-EID>` depuis la passerelle.
RUN apt-get update \
    && apt-get install -y --no-install-recommends iproute2 iputils-ping \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /out/ /usr/local/bin/

# Bibliothèque partagée du projet (constantes du contrat, journaux, MQTT) et
# client CoAP du collecteur.
COPY common /tmp/common
RUN pip install --no-cache-dir /tmp/common aiocoap==0.4.17 && rm -rf /tmp/common

# Utilisateurs :
# - thread (1000) : nœuds simulés ; propriétaire du volume partagé ;
# - collector (1001) : collecteur, lancé par la passerelle ; pas dans le
#   groupe 1000, donc sans accès aux paramètres du réseau (mode 640).
# La passerelle tourne en root avec le groupe 1000 (user: "0:1000" dans
# Compose) et peu de capacités : NET_ADMIN pour wpan0, SETUID/SETGID pour
# lancer le collecteur. Le volume est inscriptible par le groupe (775) pour
# qu'elle y crée son dossier sans la capacité DAC_OVERRIDE.
RUN useradd --uid 1000 --create-home thread \
    && useradd --uid 1001 --no-create-home --home-dir /tmp collector \
    && mkdir -p /var/lib/tp-thread && chown thread:thread /var/lib/tp-thread \
    && chmod 0775 /var/lib/tp-thread

WORKDIR /app
COPY simulators/thread/node/*.py /app/
COPY simulators/thread/collector/*.py /app/collector/
COPY simulators/thread/node/simctl /usr/local/bin/simctl
RUN chmod 0755 /usr/local/bin/simctl

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER thread
CMD ["python", "/app/node.py"]
