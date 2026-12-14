FROM 084690408984.dkr.ecr.us-east-1.amazonaws.com/python-3.13:2026.02.26-16.36.00-38e382b

ARG SERVICE_COMMIT_SHA=unknown

USER root
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git ripgrep jq grep sed findutils coreutils ca-certificates curl util-linux libatomic1 \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://www.charlesproxy.com/packages/apt/charles-repo.asc -o /etc/apt/keyrings/charles-repo.asc \
    && echo 'deb [signed-by=/etc/apt/keyrings/charles-repo.asc] https://www.charlesproxy.com/packages/apt/ charles-proxy main' \
        > /etc/apt/sources.list.d/charles.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends charles-proxy5 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1001 python-worker \
    && useradd --uid 1001 --gid 1001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin python-worker

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CHARLES_CLI_PATH=/usr/bin/charles \
    HOME=/tmp \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SERVICE_COMMIT_SHA=${SERVICE_COMMIT_SHA} \
    PYTHON_WORKER_ENABLED=true \
    PYTHON_WORKER_URL=http://127.0.0.1:8081/execute

COPY requirements.txt .
ENV XDG_CACHE_HOME=/app/.cache
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /app/.cache \
    && python -c "import tree_sitter_language_pack as tslp; manifest = set(tslp.manifest_languages()) if hasattr(tslp, 'manifest_languages') else (set(tslp.available_languages()) if hasattr(tslp, 'available_languages') else None); wanted = ['go', 'python', 'javascript', 'typescript', 'tsx', 'java', 'kotlin', 'rust', 'proto', 'graphql', 'sql', 'bash', 'hcl']; langs = [l for l in wanted if manifest is None or l in manifest]; [tslp.get_language(l) for l in langs]" \
    && chown -R 1000:1000 /app/.cache \
    && chmod -R a+rX /app/.cache
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright
RUN mkdir -p /app/repository-cache && chown -R 1000:1000 /app

COPY --chown=1000:1000 src/ src/
COPY --chown=1000:1000 configs/ configs/
COPY --chown=1000:1000 migrations/ migrations/
COPY --chown=1001:1001 python-worker/ /app/python-worker/
COPY --chown=1000:1000 schema.sql /app/schema.sql
COPY --chown=1000:1000 --chmod=0755 entrypoint.sh /app/entrypoint.sh
RUN mkdir -p /work && chown 1001:1001 /work

# Vault/deployment injects environment variables at runtime; no .env is baked in.
# The entrypoint starts the worker as UID 1001 and the app as UID 1000.
USER root
EXPOSE 8080 9090

HEALTHCHECK --interval=30s --timeout=7s --start-period=90s --retries=3 \
    CMD ["python", "-m", "src.healthcheck"]

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python", "-m", "src.app"]
