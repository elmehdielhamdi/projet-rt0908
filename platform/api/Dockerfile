# Service API (HTTP, flux SSE, interrogations, tableau de bord). Contexte : racine du dépôt.
#   docker build -f platform/api/Dockerfile --target runtime . -> image du service
#   docker build -f platform/api/Dockerfile --target test .   -> image des tests (pytest)

# Fichiers du tableau de bord utiles à l'exécution seulement : on retire ses
# outils de développement, ses tests et ses notes (rien de tout cela n'est servi).
# Dossier vide accepté : la page d'accueil indique alors que l'interface n'est
# pas encore installée.
FROM python:3.12-slim AS static
COPY platform/dashboard/ /static/
RUN rm -rf /static/dev /static/tests /static/NOTES.md /static/*.md


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Bibliothèque partagée (option « db » : psycopg) et dépendances, versions épinglées.
# Paquets en Python pur ou roues multi-architectures : rien ne dépend du processeur.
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
# Fichiers statiques du tableau de bord (voir l'étape « static »).
COPY --from=static /static/ /app/static/

# Utilisateur non privilégié.
RUN useradd --system --uid 10002 --no-create-home --shell /usr/sbin/nologin api
USER api

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "api.healthcheck"]

CMD ["python", "-m", "api"]


# Image des tests : même code, plus pytest, httpx et le dossier tests/.
FROM runtime AS test
USER root
RUN pip install "pytest==9.1.1" "httpx==0.28.1"
COPY platform/api/tests/ /app/tests/
USER api
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider", "-v", "tests"]
