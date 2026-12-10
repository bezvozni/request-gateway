"""Checkers: what a route can do for a site, apart from sessions, routes and the solver.

- ``throughput`` counts what real requests did per site and route: answers,
  429s, challenges, warm-ups and paid solves, with no request of its own;
- ``challenges`` holds the classifiers the session service reads a site's answer
  with: a protection's challenge or block, never what the site's own pages say.

Checkers import only ``shared``, own no route and keep no session. A route's
own liveness (exit IP, latency) and its bandwidth probe stay in the route provider,
which runs alone in its container (D-131) and no longer checks pages: nothing
there imports this package. A new route is checked by a session's own visit before
its first issue (D-142).
"""
