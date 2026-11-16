# Service d'ingestion. Contexte de construction : racine du dépôt.
#   docker build -f platform/ingest/Dockerfile .                 -> image du service (étape runtime)
#   docker build -f platform/ingest/Dockerfile --target test .   -> image des tests (pytest)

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

# Utilisateur non privilégié.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin ingest
USER ingest

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-m", "ingest.healthcheck"]

CMD ["python", "-m", "ingest"]


# Image des tests : même code, plus pytest et le dossier tests/.
FROM runtime AS test
USER root
RUN pip install "pytest==8.3.3"
COPY platform/ingest/tests/ /app/tests/
USER ingest
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider", "-v", "tests"]
