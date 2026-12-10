# Opera routes for VPN Hub: regional opera-proxy clients and the multi-exit pool (direct.py).
# Build from the repository root (compose does): -f request_gateway/route_provider/providers/opera/Dockerfile .
# Same pinned Python 3.11 base as the other images (docker/python-base.index.json).
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

# direct.py registers its pool credentials with this opera-proxy (as /opt/tunnels did in the
# single tunnels image before).
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app GOGC=30 \
    OPERA_PROXY_BINARY=/usr/local/bin/opera-proxy
WORKDIR /app
# The route provider's package: the provider runtime and this provider's folder.
ARG RP=request_gateway/route_provider

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 3 -o /usr/local/bin/opera-proxy \
        https://github.com/snawoot-proxies-forks/opera-proxy/releases/download/v1.15.0-fork/opera-proxy.linux-amd64 \
    && echo "b499205f25c39b365051b7584d1998a949c1326df26863a4be6d3d722cba80a5  /usr/local/bin/opera-proxy" | sha256sum -c - \
    && chmod 755 /usr/local/bin/opera-proxy \
    && useradd --system --uid 10002 --create-home tunnel \
    && mkdir -p /run/providers /var/lib/provider $RP/providers/opera \
    && chown tunnel /run/providers /var/lib/provider \
    && touch request_gateway/__init__.py \
        $RP/__init__.py $RP/providers/__init__.py $RP/providers/opera/__init__.py

COPY ${RP}/network.py ${RP}/
COPY ${RP}/providers/supervisor.py ${RP}/providers/finding.py ${RP}/providers/
# The helpers every layer shares: the code above imports them.
COPY request_gateway/shared/*.py request_gateway/shared/
COPY ${RP}/providers/opera/container.py ${RP}/providers/opera/direct.py ${RP}/providers/opera/exits.py \
     ${RP}/providers/opera/

USER tunnel
STOPSIGNAL SIGTERM
CMD ["python", "-X", "utf8", "-B", "-m", "request_gateway.route_provider.providers.opera.container"]
