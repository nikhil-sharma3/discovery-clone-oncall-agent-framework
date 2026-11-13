FROM 084690408984.dkr.ecr.us-east-1.amazonaws.com/python-3.13:2026.02.26-16.36.00-38e382b

USER root
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git ripgrep jq grep sed findutils coreutils ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN mkdir -p /app/repository-cache && chown -R 1000:1000 /app

COPY --chown=1000:1000 src/ src/
COPY --chown=1000:1000 configs/ configs/
COPY --chown=1000:1000 schema.sql /app/schema.sql
COPY --chown=1000:1000 --chmod=0755 entrypoint.sh /app/entrypoint.sh

# Vault/deployment injects environment variables at runtime; no .env is baked in.
USER 1000:1000
EXPOSE 8080 9090

HEALTHCHECK --interval=30s --timeout=7s --start-period=90s --retries=3 \
    CMD ["python", "-m", "src.healthcheck"]

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python", "-m", "src.app"]
