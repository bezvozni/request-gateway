# Cloudflare WARP

WARP is Cloudflare's tunnel for safer internet access; the free product exists next to WARP+.
WARP+ is sold as a better network path, not as a pool of IPs.

Our `usque` is not Cloudflare's client: it is a third-party open-source MASQUE implementation by
Diniboy1123. The release checksum is pinned in the `Dockerfile`.

`usque register` creates device credentials once, in a private config. The container
([`container.py`](container.py)) copies that config (`WARP_CONFIG_PATH`, default
`/config/warp/config.json`) to a tmpfs, because `usque` writes to it, and runs
`usque http-proxy` on the compose network. TUN mode is not needed.

Rules:

- never use `--insecure`;
- the proxy has no password, so it is never published outside the compose network.

Two QUIC clients and one HTTP/2 client on the same registration all showed the same exit IP, so
the container runs one route. It is a backup transport; no region choice and no pool of IPs are
promised. A new registration per process is not tested as a way to get more IPs.

Sources: [WARP](https://one.one.one.one/), [usque](https://github.com/Diniboy1123/usque).
