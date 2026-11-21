# Image du provisionnement de ChirpStack, exécuté une fois (contexte : racine du dépôt).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY common /tmp/common
COPY init/chirpstack/requirements.txt /tmp/requirements.txt
RUN pip install /tmp/common -r /tmp/requirements.txt && rm -rf /tmp/common /tmp/requirements.txt

COPY init/chirpstack/provision.py init/chirpstack/codec.js /app/

RUN useradd --system --uid 10001 --no-create-home app
USER app

CMD ["python", "/app/provision.py"]
