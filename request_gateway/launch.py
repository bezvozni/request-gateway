"""Windowless entry point of the request gateway (127.0.0.1:18890) for a Windows
scheduled task (``autostart.ps1``).

A release tool outside this repository may leave ``.release.json`` one folder above
the folder that holds this package; its ``current`` tag is passed on as
REQUEST_GATEWAY_VERSION ("dev" when there is none).
Output goes to state/autostart.log inside this package.
"""
import json
import os
from pathlib import Path
import sys

package = Path(__file__).resolve().parent
root = package.parent                      # the folder that holds request_gateway
checkout = root.parent                     # one level up: where .release.json may be
sys.path.insert(0, str(root))
os.chdir(root)
try:
    release = json.loads((checkout / '.release.json').read_text(encoding='utf-8'))
    os.environ.setdefault('REQUEST_GATEWAY_VERSION', str(release['current']))
except (OSError, ValueError, KeyError, TypeError):
    os.environ.setdefault('REQUEST_GATEWAY_VERSION', 'dev')
state = package / 'state'
state.mkdir(exist_ok=True)
log = state / 'autostart.log'
if log.exists() and log.stat().st_size > 10 * 1024 * 1024:
    log.replace(state / 'autostart.previous.log')
sys.stdout = sys.stderr = log.open('a', encoding='utf-8', buffering=1)
from request_gateway.server import main
main()
