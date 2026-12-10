FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY ci/requirements-routes.txt ci/requirements-telemetry.txt /tmp/
RUN python -m pip install --no-cache-dir -r /tmp/requirements-routes.txt -r /tmp/requirements-telemetry.txt \
    && rm -f /tmp/requirements-routes.txt /tmp/requirements-telemetry.txt \
    && useradd --system --uid 10001 --create-home routes \
    && mkdir -p /var/lib/routes/state \
    && chown -R routes /var/lib/routes

# The route provider: its entry and choice of source, its network helpers and the
# Hub. Every provider, Tor too, runs in its own container and sends its routes here.
COPY request_gateway/route_provider/__init__.py request_gateway/route_provider/__main__.py request_gateway/route_provider/network.py request_gateway/route_provider/sources.py request_gateway/route_provider/
COPY request_gateway/route_provider/vpn_hub/*.py request_gateway/route_provider/vpn_hub/
# The helpers every layer shares: the code above imports them.
COPY request_gateway/shared/*.py request_gateway/shared/
COPY docker/routes.json /var/lib/routes/config.json
COPY docker/routes-stack.json /var/lib/routes/stack-config.json
USER routes
EXPOSE 18888 18889
STOPSIGNAL SIGTERM
CMD ["python", "-m", "request_gateway.route_provider", "--config", "/var/lib/routes/config.json"]
