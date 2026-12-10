# Opera

Opera Free VPN is a free feature of the Opera browser, with no account and no traffic quota.
Our `opera-proxy` is not Opera's client: it is a maintained third-party fork, no longer kept by
its first author. The binary's version and SHA256 are pinned in the `Dockerfile`.

The client gets temporary credentials and a list of servers for the regions EU, AM and AS,
encrypts the connection to the upstream and opens an HTTP proxy on loopback. `-list-proxies`
lists the servers, `-override-proxy-address` pins an endpoint, `-refresh` renews the
credentials. The server list output holds secrets: never save it whole.

The container runs two kinds of routes ([`container.py`](container.py)):

- one regional client per region in `OPERA_REGIONS` (default `EU,AM,AS`);
- the multi-exit pool [`direct.py`](direct.py): one process that serves many exit IPs, one
  route per exit (`OPERA_DIRECT_ENABLED`, `OPERA_DIRECT_PORT`, `OPERA_DIRECT_CREDENTIALS`).

It needs no account. Switching the client between first, random and fastest servers creates no
new servers, and regions are not extra IPs: the route provider removes duplicate exits.

Sources: [Opera Free VPN](https://www.opera.com/features/free-vpn),
[the fork we use](https://github.com/snawoot-proxies-forks/opera-proxy).

## The pool's adapter

The adapter [`exits.py`](exits.py) keeps the pool's exits. It starts from the known exits
(`OPERA_DIRECT_ENDPOINTS`, `/config/opera-endpoints.json`, and the ones found before), scans
the ranges in `OPERA_DIRECT_SCAN_PREFIXES` at once while it knows no exit and then every 6 hours
(`OPERA_DIRECT_SCAN_SECONDS`), and adds new exits to `opera-endpoints.json` in its state
folder. `direct.py` rereads that file without a restart. Found exits are never dropped; the
limit is 400.
