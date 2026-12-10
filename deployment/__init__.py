"""The deploy of the Docker Compose stack, which ``deploy.py`` runs from the command line.

- ``images``: the services of a release, and how their images are recorded, compared and
  pinned by immutable digest.
- ``system``: the side effects, replaced by fakes in tests: Docker, Compose and the
  services' loopback HTTP APIs.
- ``manager``: the recorded state, drift, health waits, the gateway replaced beside its
  old container, and deploy and rollback with automatic recovery.

``deploy.py`` stays at the repository root: deploys run it by its absolute path from the
production checkout (D-132), and the folder that holds it is the stack's root.
"""


class DeployError(RuntimeError):
    """Raised when a deploy or rollback cannot complete safely."""
