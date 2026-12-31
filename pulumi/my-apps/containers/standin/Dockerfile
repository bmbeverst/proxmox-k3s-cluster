# vints stand-in: holds the game port and counts traffic while the real server
# is scaled to zero. Pure stdlib, so the only upgrade surface is the base image.

# Distroless python3: image ENTRYPOINT is /usr/bin/python3, so CMD is the script.
FROM gcr.io/distroless/python3-debian13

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
