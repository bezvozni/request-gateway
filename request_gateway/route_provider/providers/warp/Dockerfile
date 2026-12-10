# Cloudflare WARP route for VPN Hub: usque HTTP proxy with the private config from /config/warp.
# Build from the repository root (compose does): -f request_gateway/route_provider/providers/warp/Dockerfile .
# Same pinned Python 3.11 base as the other images (docker/python-base.index.json).
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app GOGC=30
WORKDIR /app
# The route provider's package: the provider runtime and this provider's folder.
ARG RP=request_gateway/route_provider

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 3 -o /tmp/usque.zip \
        https://github.com/Diniboy1123/usque/releases/download/v4.2.1/usque_4.2.1_linux_amd64.zip \
    && echo "4117e20695078af9c11edecd1a826c009bbc7ea0b7f64458612b4198910bc313  /tmp/usque.zip" | sha256sum -c - \
    && python -c "import zipfile; zipfile.ZipFile('/tmp/usque.zip').extract('usque', '/usr/local/bin')" \
    && rm -f /tmp/usque.zip \
    && chmod 755 /usr/local/bin/usque \
    && useradd --system --uid 10002 --create-home tunnel \
    && mkdir -p /run/providers /var/lib/provider $RP/providers/warp \
    && chown tunnel /run/providers /var/lib/provider \
    && touch request_gateway/__init__.py \
        $RP/__init__.py $RP/providers/__init__.py $RP/providers/warp/__init__.py

COPY ${RP}/providers/supervisor.py ${RP}/providers/
# The helpers every layer shares: the code above imports them.
COPY request_gateway/shared/*.py request_gateway/shared/
COPY ${RP}/providers/warp/container.py ${RP}/providers/warp/

USER tunnel
STOPSIGNAL SIGTERM
CMD ["python", "-X", "utf8", "-B", "-m", "request_gateway.route_provider.providers.warp.container"]
