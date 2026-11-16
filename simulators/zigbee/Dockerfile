# Simulateur Zigbee (service zigbee-sim).
# Contexte de construction : la racine du dépôt
#   build: {context: ., dockerfile: simulators/zigbee/Dockerfile}
#
# Trois étapes :
#   base    : Python, bibliothèque partagée iotcommon et simulateur installés ;
#   test    : base + pytest et les tests (cible « test », non construite par défaut) ;
#   runtime : image du service (dernière étape, donc construite par défaut).

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Utilisateur non privilégié qui exécutera le service.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin zigbee

# Les deux paquets sont installés ensemble : pip trouve iotcommon dans ./common.
COPY common/ /src/common/
COPY simulators/zigbee/pyproject.toml /src/zigbee/pyproject.toml
COPY simulators/zigbee/zigbee_sim/ /src/zigbee/zigbee_sim/
RUN pip install /src/common /src/zigbee


FROM base AS test
RUN pip install "pytest>=8,<9"
COPY simulators/zigbee/tests/ /src/zigbee/tests/
WORKDIR /src/zigbee
USER zigbee
CMD ["python", "-m", "pytest", "-v"]


FROM base AS runtime
WORKDIR /tmp
USER zigbee
# simctl (contrat, section 9) parle au service par une socket Unix dans /tmp.
ENV ZB_CONTROL_SOCKET=/tmp/zigbee-sim.sock
STOPSIGNAL SIGTERM
CMD ["zigbee-sim"]
