"""The human emulator bound to the session manager's sites.

The human emulator knows no site. Its catalog binds each protection's solution to
the site entries of ``resources/`` (``solver_sites``), and its workflow reads their
policies (``get_resource_policy``): both come in here. The session manager, the
gateway's public names and the checks take the bound names from this module.
"""
from request_gateway.human_emulator.catalog import Catalog
from request_gateway.human_emulator.workflow import Workflow
from request_gateway.session_manager.resources import get_resource_policy, solver_sites

CATALOG = Catalog(solver_sites())
WORKFLOW = Workflow(CATALOG, get_resource_policy)

bound, resource_for, service_order = CATALOG.bound, CATALOG.resource_for, CATALOG.service_order
captcha_types, captcha_services = CATALOG.captcha_types, CATALOG.captcha_services
create_solver, session_domains = WORKFLOW.create_solver, WORKFLOW.session_domains
# Public names: request_gateway.CaptchaAISolver and ImpulseSolver.
CaptchaAISolver = CATALOG.bound('upwork', 'captcha_ai')
ImpulseSolver = CATALOG.bound('fiverr', 'the_impulse')
