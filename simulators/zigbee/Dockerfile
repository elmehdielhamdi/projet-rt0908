# Image du simulateur Zigbee (contexte de construction : racine du dépôt).

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin zigbee

# Installés ensemble pour que pip trouve la dépendance iotcommon.
COPY common/ /src/common/
COPY simulators/zigbee/pyproject.toml /src/zigbee/pyproject.toml
COPY simulators/zigbee/zigbee_sim/ /src/zigbee/zigbee_sim/
RUN pip install /src/common /src/zigbee


FROM base AS runtime
WORKDIR /tmp
USER zigbee
CMD ["zigbee-sim"]
