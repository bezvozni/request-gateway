# hide.me

hide.me is a VPN with free and paid plans. The free plan needs no registration and has no
monthly data quota. The app, the web proxy and the browser extension offer different things;
their server lists are not one list available to us.

Our [`adapter.py`](adapter.py) is our own code, not hide.me's client. It gets the temporary
SOCKS endpoints of one location from the browser extension's API
(`https://188.166.142.39/servers/list`, over verified TLS) and serves them as one local proxy.
That API is not a documented public contract.

An endpoint lives about 60 seconds; the adapter renews it before it ends. When a location is
unavailable the connection fails: there is no direct or stale fallback. Locations of the full
app are not claimed to work with this adapter, and duplicate adapters on the same host and port
give no new IPs.

It suits a small backup that needs no account.

Sources: [extension locations](https://hide.me/en/help/connecting-to-all-locations-in-browser-extension/),
[free vs paid](https://hide.me/en/knowledgebase/what-is-the-difference-between-free-and-paid-account/).

## The locations adapter

The container ([`container.py`](container.py)) starts with `HIDE_ME_COUNTRIES` (default
`Netherlands,Switzerland,USA`; empty turns hide.me off). Every 30 minutes
(`HIDE_ME_FIND_SECONDS`) the adapter [`locations.py`](locations.py) reads the extension's server
list and adds up to two new locations at a time, up to `HIDE_ME_MAX` in all (8: about 25 MiB per
`adapter.py` process, and the container's limit is 256 MiB). When the list offers only the
configured locations, it adds nothing.
