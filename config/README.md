# Local configuration of the Docker stack

This folder is mounted read-only as `/config` into the provider containers `opera`,
`proton` and `warp`. A stack whose private files live outside the checkout mounts
`CONFIG_DIR` instead, `<private folder>/config` (DEPLOY.md, section 1), with the same
files in it. Every file here except this README and the `*.example` files is
ignored by Git and never goes into an image. Each file is optional: without it, the
provider runs with what it finds itself (Opera) or sends no routes (Proton, WARP).

| File | Read by | What it is | Example |
|---|---|---|---|
| `opera-endpoints.json` | `opera` | A JSON array of public IPv4 addresses of Opera's proxy servers to start from. Without it, `opera` scans `OPERA_DIRECT_SCAN_PREFIXES` on its first start and keeps what it finds in its volume. | [`opera-endpoints.example.json`](opera-endpoints.example.json) |
| `wireproxy/*.conf` | `proton` | WireGuard configs in the [wireproxy](https://github.com/windtf/wireproxy) format, one per route, for example the WireGuard configs Proton VPN lets you download. | [`wireproxy/proton.conf.example`](wireproxy/proton.conf.example) |
| `warp/config.json` | `warp` | A Cloudflare WARP device registration written by [usque](https://github.com/Diniboy1123/usque)'s `register` command (the image pins usque v4.2.1). | none: usque writes this file itself |

To use an example, copy it without `.example` and put your own values in:

```bash
cp config/opera-endpoints.example.json config/opera-endpoints.json
cp config/wireproxy/proton.conf.example config/wireproxy/proton-nl.conf
```

- **Opera.** Addresses outside the public internet are ignored, and so are the example's
  addresses, which come from a documentation range.
- **Proton.** Each `*.conf` file becomes one route, `proton-<file name>`. The container
  copies the file to its own temporary folder and moves its `[Socks5] BindAddress` to
  `0.0.0.0:<port>`, so the route provider can reach it; a config without a `[Socks5]`
  section gets one. Do not run one key in two places at once.
- **WARP.** The container copies `config.json` to its temporary folder, because usque
  writes to it, and runs `usque http-proxy` as the route `warp`.

`config/extra-providers.json` is no longer read. An extra upstream is a provider like the
others: its own container sends its routes to the route provider through the same API,
`PUT http://routes:18889/v1/providers/<name>/routes` with
`{"routes": [{"id": "custom-1", "upstream": "socks5://my-proxy:1080"}]}`.
