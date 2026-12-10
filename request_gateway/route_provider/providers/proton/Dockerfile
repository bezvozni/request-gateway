# Proton routes for VPN Hub: wireproxy with the private WireGuard configs from /config/wireproxy.
# Build from the repository root (compose does): -f request_gateway/route_provider/providers/proton/Dockerfile .
# Same pinned Python 3.11 base as the other images (docker/python-base.index.json).
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app GOGC=30
WORKDIR /app
# The route provider's package: the provider runtime and this provider's folder.
ARG RP=request_gateway/route_provider

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 3 -o /tmp/wireproxy.tgz \
        https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_linux_amd64.tar.gz \
    && echo "e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c  /tmp/wireproxy.tgz" | sha256sum -c - \
    && tar -xzf /tmp/wireproxy.tgz -C /usr/local/bin wireproxy \
    && rm -f /tmp/wireproxy.tgz \
    && chmod 755 /usr/local/bin/wireproxy \
    && useradd --system --uid 10002 --create-home tunnel \
    && mkdir -p /run/providers /var/lib/provider $RP/providers/proton \
    && chown tunnel /run/providers /var/lib/provider \
    && touch request_gateway/__init__.py \
        $RP/__init__.py $RP/providers/__init__.py $RP/providers/proton/__init__.py

COPY ${RP}/providers/supervisor.py ${RP}/providers/
# The helpers every layer shares: the code above imports them.
COPY request_gateway/shared/*.py request_gateway/shared/
COPY ${RP}/providers/proton/container.py ${RP}/providers/proton/

USER tunnel
STOPSIGNAL SIGTERM
CMD ["python", "-X", "utf8", "-B", "-m", "request_gateway.route_provider.providers.proton.container"]
