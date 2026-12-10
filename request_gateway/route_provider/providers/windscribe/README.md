# Windscribe

Not in use: there is no container and no working login, so the route provider serves no
Windscribe route. The folder keeps its catalogue entry ([`provider.json`](provider.json)) and
these notes.

Windscribe is a VPN with a permanent free plan and a Pro plan. The free plan gives 2 GB a month
without an e-mail, 10 GB with a confirmed one, ten countries and any number of devices per
account. The quota is per account, not per process.

The client considered is `windscribe-proxy`, a third-party fork of a client for the browser
extension's proxies. It is neither Windscribe's product nor its old hosted SOCKS5 service, which
is closed. It supports `-username`/`-password`, `-2fa`, `-state-file`, `-list-locations`,
`-list-proxies` and `-location`. The number of countries is not the number of IPs available.

It would suit rare tasks or a backup, not large volumes, because of the quota. The app's own
Proxy Gateway uses the app's VPN tunnel and gives no separate IP by itself.

Sources: [free plan](https://windscribe.com/features/use-for-free?itemName=Windscribe),
[client](https://github.com/snawoot-proxies-forks/windscribe-proxy),
[the SOCKS5 service's end](https://windscribe.com/knowledge-base/articles/how-to-use-windscribe-with-bittorrent-classic).
