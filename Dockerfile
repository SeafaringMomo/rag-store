# rag-store: REST-first gateway over Milvus, MinIO and Neo4j.
#
# Two stages so the runtime image carries no build tooling. There is no wheel
# to publish any more: the service is deployed as this image, and the gateway
# is the only entry point.
FROM python:3.12-slim AS build

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY rag_store ./rag_store

# Dependencies come from pyproject.toml, not a second hand-maintained list: a
# dependency added there must not be missing here. The install needs build
# isolation, so setuptools is fetched from the index during the build.
RUN python -m venv /opt/venv && \
    /opt/venv/bin/pip install --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir .

FROM python:3.12-slim AS runtime

# Run unprivileged. The gateway writes only under /data, which is a volume.
RUN useradd --create-home --uid 10001 ragstore
COPY --from=build /opt/venv /opt/venv

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# A container is exactly the case RAG_STORE_HOME exists for: no `.env` is baked
# into the image, so configuration arrives through the container environment.
ENV RAG_STORE_HOME=/data \
    RAG_STORE_GATEWAY_HOST=0.0.0.0 \
    RAG_STORE_GATEWAY_PORT=8765 \
    RAG_STORE_ALLOW_PUBLIC_BIND=true \
    RAG_STORE_AUTH_MODE=oauth

RUN mkdir -p /data && chown ragstore:ragstore /data
VOLUME ["/data"]

USER ragstore
WORKDIR /data
EXPOSE 8765

# `/healthz` is unauthenticated on purpose: it reports liveness and the bind
# configuration, not backend contents. It is the right probe here because a
# failing Milvus must not restart the gateway — backend status belongs in the
# authenticated `/v1/health`.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"]

CMD ["python", "-m", "rag_store.gateway.main"]
