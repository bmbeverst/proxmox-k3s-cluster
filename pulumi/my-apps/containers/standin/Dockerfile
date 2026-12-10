# vints stand-in: holds the game port and counts traffic while the real server
# is scaled to zero. Pure stdlib, so the only upgrade surface is the base image.

# renovate: datasource=docker depName=python
ARG PYTHON_TAG=3.13-slim

FROM python:${PYTHON_TAG}
# APT_REFRESH is stamped weekly by CI: max ~7 days of apt security lag.
ARG APT_REFRESH
RUN apt-get update \
 && apt-get upgrade -y \
 && rm -rf /var/lib/apt/lists/*
COPY --chmod=0755 standin.py /app/standin.py
# No volumes and no writes: a numeric nonroot uid is all this needs.
USER 65532:65532
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=42420 \
    METRICS_PORT=9091 \
    VINTS_TARGET=vints-internal.vintagestory.svc.cluster.local:42420
EXPOSE 42420/tcp 42420/udp 9091/tcp
CMD ["/app/standin.py"]
