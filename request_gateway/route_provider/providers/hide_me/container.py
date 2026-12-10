"""hide.me routes in their own container: one ``adapter.py`` process per location,
kept by the container's adapter, which also adds the locations hide.me's list offers
(``locations.py``).

  HIDE_ME_COUNTRIES      the locations to serve first (default: Netherlands,Switzerland,USA;
                         empty: hide.me is off)
  HIDE_ME_MAX            locations in all, 1..32 (default: 8, about 25 MiB each)
  HIDE_ME_FIND_SECONDS   how often to look for new locations (default: 1800; 0: never)
"""
from request_gateway.route_provider.providers import supervisor
from request_gateway.route_provider.providers.hide_me import locations
from request_gateway.shared.env import env_int, env_list

PROVIDER = 'hide_me'


def build(env, where):
    countries = env_list(env, 'HIDE_ME_COUNTRIES', 'Netherlands,Switzerland,USA')
    if not countries:
        return supervisor.Plan()
    maximum = env_int(env, 'HIDE_ME_MAX', locations.MAX_LOCATIONS, 1, 32)
    interval = env_int(env, 'HIDE_ME_FIND_SECONDS', locations.FIND_SECONDS, 0, 7 * 86400)
    return supervisor.Plan(adapter=locations.HideMeLocations(where, countries, maximum=maximum, interval=interval))


if __name__ == '__main__':
    raise SystemExit(supervisor.main(PROVIDER, 'hide-me', build))
