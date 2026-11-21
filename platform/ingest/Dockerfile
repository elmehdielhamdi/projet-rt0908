# Image du service d'ingestion. Contexte de construction : racine du dépôt.

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Bibliothèque partagée, avec son option « db » (psycopg).
COPY common/ /tmp/common/
RUN pip install "/tmp/common[db]" && rm -rf /tmp/common

WORKDIR /app
COPY platform/ingest/ingest/ /app/ingest/

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin ingest
USER ingest

CMD ["python", "-m", "ingest"]
