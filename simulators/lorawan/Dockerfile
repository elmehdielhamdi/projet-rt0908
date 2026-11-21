# Image du simulateur LoRaWAN (contexte de construction : racine du dépôt).

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY common /tmp/common
COPY simulators/lorawan/pyproject.toml /tmp/lorawan/pyproject.toml
COPY simulators/lorawan/lorawan_sim /tmp/lorawan/lorawan_sim
RUN pip install /tmp/common /tmp/lorawan && rm -rf /tmp/common /tmp/lorawan

# Utilisateur non privilégié, le même pour simctl via docker compose exec.
RUN useradd --system --uid 10001 --no-create-home app


FROM base AS runtime
USER app
CMD ["lorawan-sim"]
