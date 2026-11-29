# Overlay the fork's Python code and web UI onto an official Frigate image.
# Build the web UI first (cd web && npm ci && npm run build), then from the
# repository root:
#   docker build -f docker/jrs/Dockerfile --build-arg VERSION=<version> -t frigate-jrs:<tag> .
# Use BASE=ghcr.io/blakeblackshear/frigate:0.18.2-tensorrt for an NVIDIA build.
ARG BASE=ghcr.io/blakeblackshear/frigate:0.18.2
FROM ${BASE}
ARG VERSION=0.18.2-jrs

RUN rm -rf /opt/frigate/frigate /opt/frigate/migrations /opt/frigate/web
COPY frigate/ /opt/frigate/frigate/
COPY migrations/ /opt/frigate/migrations/
COPY web/dist/ /opt/frigate/web/
COPY docker/main/rootfs/usr/local/nginx/conf/nginx.conf /usr/local/nginx/conf/nginx.conf
# the upstream build moves the editor workers next to the other assets
RUN if [ -d /opt/frigate/web/BASE_PATH ]; then \
        mv /opt/frigate/web/BASE_PATH/monacoeditorwork/* /opt/frigate/web/assets/ \
        && rm -rf /opt/frigate/web/BASE_PATH; \
    fi \
    && echo "VERSION = \"${VERSION}\"" > /opt/frigate/frigate/version.py
