# Simulateur LoRaWAN : deux passerelles (UDP Semtech) et trois nœuds classe A.
# Contexte de construction : racine du dépôt.
#
# Sans --target, c'est la dernière étape (« runtime ») qui est construite.
# Cible « test » : la même base, avec pytest et les tests :
#   docker build -f simulators/lorawan/Dockerfile --target test -t lorawan-sim-test . && docker run --rm lorawan-sim-test

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Bibliothèque partagée du TP, puis le simulateur (installe les commandes
# `lorawan-sim` et `simctl` dans /usr/local/bin).
COPY common /tmp/common
COPY simulators/lorawan/pyproject.toml /tmp/lorawan/pyproject.toml
COPY simulators/lorawan/lorawan_sim /tmp/lorawan/lorawan_sim
RUN pip install /tmp/common /tmp/lorawan && rm -rf /tmp/common /tmp/lorawan

# Utilisateur non privilégié (simctl s'exécute sous le même utilisateur via docker compose exec).
RUN useradd --system --uid 10001 --no-create-home app


FROM base AS test
RUN pip install "pytest>=8,<9"
COPY simulators/lorawan/tests /app/tests
COPY simulators/lorawan/pyproject.toml /app/pyproject.toml
USER app
CMD ["python", "-m", "pytest", "-v", "-p", "no:cacheprovider", "/app/tests"]


FROM base AS runtime
USER app
CMD ["lorawan-sim"]
