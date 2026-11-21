# Image du service API (HTTP, interrogations, tableau de bord). Contexte : racine du dépôt.

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Bibliothèque partagée et dépendances, versions épinglées.
COPY common/ /tmp/common/
RUN pip install "/tmp/common[db]" \
        "psycopg[binary]==3.3.7" \
        "paho-mqtt==2.1.0" \
        "fastapi==0.161.0" \
        "starlette==1.9.0" \
        "pydantic==2.14.1" \
        "uvicorn==0.54.0" \
    && rm -rf /tmp/common

WORKDIR /app
COPY platform/api/api/ /app/api/
COPY platform/dashboard/ /app/static/

RUN useradd --system --uid 10002 --no-create-home --shell /usr/sbin/nologin api
USER api

EXPOSE 8000

CMD ["python", "-m", "api"]
