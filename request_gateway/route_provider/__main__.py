"""The route provider: one API and one proxy for the routes every provider sends.

``python -m request_gateway.route_provider --config <file>`` runs the Hub with the
route provider's sources and its choice among them (``sources.py``).
"""
from request_gateway.route_provider.sources import SOURCES, source_order
from request_gateway.route_provider.vpn_hub.server import main

main(sources=SOURCES, source_order=source_order)
