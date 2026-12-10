# The CAPTCHA solver's entry: the Pinggy tunnel, the grants and the entry they open.
# Build from the repository root (compose does): -f request_gateway/pinggy/Dockerfile .
# Same pinned base as the route image (docker/python-base.index.json).
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PINGGY_STATE_DIR=/var/lib/pinggy
WORKDIR /app
COPY ci/requirements-routes.txt /tmp/requirements-routes.txt
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -r /tmp/requirements-routes.txt \
    && rm -f /tmp/requirements-routes.txt \
    && useradd --system --uid 10001 --create-home pinggy \
    && mkdir -p /var/lib/pinggy \
    && chown -R pinggy /var/lib/pinggy

# The whole service: .dockerignore keeps its tests out.
COPY request_gateway/pinggy/*.py request_gateway/pinggy/
# The route provider's client and its stream, and the proxy helpers the entry shares.
COPY request_gateway/route_provider/__init__.py request_gateway/route_provider/network.py request_gateway/route_provider/
COPY request_gateway/route_provider/vpn_hub/__init__.py request_gateway/route_provider/vpn_hub/client.py request_gateway/route_provider/vpn_hub/follow.py request_gateway/route_provider/vpn_hub/
# The helpers every layer shares: the code above imports them.
COPY request_gateway/shared/*.py request_gateway/shared/
USER pinggy
EXPOSE 18886
STOPSIGNAL SIGTERM
CMD ["python", "-m", "request_gateway.pinggy"]
