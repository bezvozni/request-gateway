"""Tor in its own container as an ordinary provider: the tor client and its adapter
(``circuits.py``), which keeps a stock of circuits and sends them to the route provider
as routes, like every other provider.

  TOR_CIRCUITS  circuits kept as routes, 1..32 (default: 6)
  TORRC         tor's configuration (default: /etc/tor/torrc)
"""
from request_gateway.route_provider.tor.circuits import CIRCUITS, TorCircuits
from request_gateway.route_provider.providers import supervisor
from request_gateway.shared.env import env_int

PROVIDER = 'tor'


def build(env, where):
    torrc = env.get('TORRC', '').strip() or '/etc/tor/torrc'
    count = env_int(env, 'TOR_CIRCUITS', CIRCUITS, 1, 32)
    return supervisor.Plan(
        # Tor's notices go to the container's log (``Log notice stdout`` in its torrc).
        clients=[supervisor.Client('tor', ['tor', '-f', torrc], stdout=True)],
        adapter=TorCircuits(where.host, count=count,
                            log=lambda event, **fields: supervisor.log(PROVIDER, event, **fields)),
    )


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'tor', build))
