# Image commune aux nœuds Thread et à la passerelle : compile OpenThread puis garde seulement les binaires.

FROM python:3.12-slim AS build

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake ninja-build git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ARG OT_TAG=v2026.11.0

WORKDIR /src
RUN git clone --depth 1 --branch "${OT_TAG}" https://github.com/openthread/openthread.git . \
    && git submodule update --init --recursive --depth 1

# La CLI limite la ressource CoAP à 15 caractères, notre JSON en fait ~60 : kMaxBufferSize passe à 128.
# Le grep fait échouer la construction si le motif change.
RUN sed -i 's/kMaxBufferSize = 16;/kMaxBufferSize = 128;/' src/cli/cli_coap.hpp \
    && grep -q 'kMaxBufferSize = 128;' src/cli/cli_coap.hpp

ARG OT_COMMON="-DOT_COAP=ON -DOT_LINKER_MAP=OFF -DCMAKE_BUILD_TYPE=Release"

# Plate-forme simulation (radio en multidiffusion UDP) ; ot-rcp est la radio simulée d'ot-daemon.
RUN cmake -S . -B build/sim -GNinja -DOT_PLATFORM=simulation ${OT_COMMON} \
    && ninja -C build/sim ot-cli-ftd ot-cli-mtd ot-rcp

# Plate-forme posix : ot-daemon crée l'interface wpan0 (tun) de la passerelle.
RUN cmake -S . -B build/posix -GNinja -DOT_PLATFORM=posix -DOT_DAEMON=ON ${OT_COMMON} \
    && ninja -C build/posix ot-daemon ot-ctl

RUN mkdir -p /out \
    && cp build/sim/examples/apps/cli/ot-cli-ftd build/sim/examples/apps/cli/ot-cli-mtd \
          build/sim/examples/apps/ncp/ot-rcp build/posix/src/posix/ot-daemon build/posix/src/posix/ot-ctl /out/ \
    && strip /out/*


FROM python:3.12-slim

# iproute2 : `ip addr` sert à choisir l'adresse de la radio simulée.
RUN apt-get update \
    && apt-get install -y --no-install-recommends iproute2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /out/ /usr/local/bin/

COPY common /tmp/common
RUN pip install --no-cache-dir /tmp/common aiocoap==0.4.17 && rm -rf /tmp/common

# Les nœuds tournent en utilisateur thread (propriétaire du volume) ; la passerelle en root pour wpan0.
RUN useradd --uid 1000 --create-home thread \
    && mkdir -p /var/lib/tp-thread && chown thread:thread /var/lib/tp-thread

WORKDIR /app
COPY simulators/thread/node/*.py /app/
COPY simulators/thread/collector/*.py /app/collector/
COPY simulators/thread/node/simctl /usr/local/bin/simctl
RUN chmod 0755 /usr/local/bin/simctl

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER thread
CMD ["python", "/app/node.py"]
