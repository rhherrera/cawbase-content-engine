# Reference image of the standalone HTTP service (A10, D-A10-04). Built FROM THE CANDIDATE WHEEL, never from the tree.
#
#   docker build -f deploy/service/Dockerfile \
#     --build-arg WHEEL=cawbase_content_engine-0.8.0rc1-py3-none-any.whl \
#     --build-arg WHEEL_SHA256=<sha256 from the release manifest> \
#     -t cawbase-content-engine:0.8.0rc1 <directory that holds the wheel>
#
# The build fails unless the wheel matches WHEEL_SHA256. The image is a reference for operators: it is built locally
# and is not published by this repository. Base image: the official Python image (Debian); its own licenses apply.
ARG PYTHON_IMAGE=python:3.13-slim-bookworm
FROM ${PYTHON_IMAGE}

ARG WHEEL
ARG WHEEL_SHA256
# http + one driver is the reference profile; add documents,protection only with the A05 storage/isolation setup.
ARG EXTRAS=http,postgres

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CAWBASE_CONTENT_ENGINE_HOST=0.0.0.0 \
    CAWBASE_CONTENT_ENGINE_PORT=8080

RUN groupadd --system --gid 10001 cce \
 && useradd --system --uid 10001 --gid cce --home-dir /var/lib/cce --create-home --shell /usr/sbin/nologin cce

COPY ${WHEEL} /tmp/wheels/
RUN set -eu; \
    test -n "${WHEEL_SHA256}" || { echo "WHEEL_SHA256 is required" >&2; exit 1; }; \
    whl="/tmp/wheels/$(basename "${WHEEL}")"; \
    echo "${WHEEL_SHA256}  ${whl}" | sha256sum -c -; \
    pip install "cawbase-content-engine[${EXTRAS}] @ file://${whl}"; \
    rm -rf /tmp/wheels; \
    cawbase-content-engine version

USER cce
WORKDIR /var/lib/cce
EXPOSE 8080
# Liveness only (no database): readiness is GET /readyz, for the orchestrator's readiness probe.
HEALTHCHECK --interval=10s --timeout=3s --start-period=120s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/livez', timeout=2).status == 200 else 1)"]
ENTRYPOINT ["cawbase-content-engine"]
CMD ["serve"]
