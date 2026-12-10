# Psiphon

Psiphon is a censorship-circumvention network. We use Psiphon Labs' official console
`tunnel-core`. The public bootstrap values in [`config.json`](config.json) come from
psiphon-3x-ui; none of its code runs here. The exact URLs and hashes are in the `Dockerfile`.
The bootstrap source is not the VPN provider.

The service is free with no account; its help pages also describe subscriptions and ads. More
IPs per account are not offered.

The client takes its JSON with `-config` and a separate cache and state folder with
`-dataRootDirectory`. `EgressRegion` picks the region, `LocalHttpProxyPort` the local HTTP
entry. The network picks the exit itself: running more processes does not promise more unique
IPs.

The container ([`container.py`](container.py)) runs `PSIPHON_COUNT` clients (default 20), each
with its own state folder, port and region; the regions cycle through `PSIPHON_REGIONS`
(default `,DE,NL,US,GB,CA,FR,SG,JP,CH`, where an empty item means any region).

A Psiphon route may get a new exit IP on every reconnect, so its `provider.json` says
`rotates_on_reconnect` and its service has `pin_discovery_exit: false` (D-122).

Sources: [the official client](https://github.com/Psiphon-Labs/psiphon-tunnel-core),
[FAQ](https://www.psiphon.ca/en/faq),
[bootstrap values](https://github.com/DonMonro/psiphon-3x-ui/blob/main/panel/psiphon/__init__.py).

## The regions adapter

The adapter [`regions.py`](regions.py) reads the latest `AvailableEgressRegions` notice from the
clients' logs two minutes after the start and then every hour (`PSIPHON_FIND_SECONDS`). For each
offered region that no own client asks for, it adds a client, up to `PSIPHON_MAX` clients in all
(65: Psiphon serves about 60 tunnels per client IP, so more clients add no new exits). Found
regions stay in the state folder and get the same ports after a restart.
