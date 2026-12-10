# Proton VPN

Proton VPN is a commercial VPN with a permanent free plan, paid for by its paying users. The
free plan has no monthly data quota and allows one VPN connection at a time per account. That
limits tunnels, not HTTP requests: one tunnel can carry several sessions on one exit IP.

We use `wireproxy`, a third-party userspace client for standard WireGuard, not Proton's app.
Its version and SHA256 are pinned in the `Dockerfile`. It reads an INI file with `-c`: the
`Interface` and `Peer` sections hold the keys and the server, `Socks5` the local entry.

The container ([`container.py`](container.py)) runs one `wireproxy` per `*.conf` file in
`WIREPROXY_CONFIG_DIR` (default `/config/wireproxy`). Each config is copied to a tmpfs with its
SOCKS5 listener moved to a port on the compose network, so the route provider can reach it.
The copy keeps only the IPv4 entries of `Address` and `DNS` in `Interface` (#14). The route
provider observes and pins a route's IPv4 exit, and a tunnel with an IPv6 address would reach
dual-stack sites from that address instead. A config with IPv6 addresses only is left as it is.
The configs hold private keys: they stay out of Git and images.

Rules:

- `TunnelDomains` stays off: outside its list it would let traffic leave directly, past the VPN.
- One key is never cloned into competing clients.
- More configs do not raise the account's limit of one connection.

It suits steady traffic on a fixed server. The free plan does not give a large parallel pool on
one account.

Sources: [WireGuard configs](https://protonvpn.com/support/wireguard-configurations),
[connection limits](https://protonvpn.com/support/vpn-auth-fail-solution),
[how the free plan is paid for](https://protonvpn.com/why-proton-vpn),
[wireproxy](https://github.com/windtf/wireproxy).
