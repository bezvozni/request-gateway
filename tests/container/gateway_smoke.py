"""Verify gateway's writable persistent solver journal/lock paths in a read-only container.

Exercises:
1. Unprivileged UID 10001 with --read-only rootfs and a persistent volume at
   /app/request_gateway/session_manager/state.
2. Normal CapSolver journal/lock paths write into the mounted volume while the
   code tree under /app remains strictly read-only.
3. Interrupted pending records for CapSolver and CaptchaAI survive container
   replacement (new container mounting the same volume), and admission preserves
   them as unknown outcomes without blind replay (D-081).
"""
from __future__ import annotations

import subprocess
import sys
import uuid


PHASE1_SCRIPT = r"""
import errno, json, os
from pathlib import Path
import problem_solvers
from problem_solvers.human_emulator.tasks.base import default_state_dir
from problem_solvers.human_emulator.solvers.capsolver import CapSolverClient
from problem_solvers.human_emulator.solvers.captcha_ai import CaptchaAIClient

assert os.geteuid() == 10001, f'expected uid 10001, got {os.geteuid()}'
state_root = Path(os.environ['REQUEST_GATEWAY_STATE_DIR'])
assert state_root == Path('/app/request_gateway/session_manager/state'), state_root

# Rootfs code tree must remain read-only.
code_dir = Path(problem_solvers.__file__).parent
assert code_dir.is_dir(), code_dir
try:
    (code_dir / 'ro-probe').write_text('x')
    raise AssertionError('rootfs unexpectedly writable')
except OSError as error:
    assert error.errno in (errno.EROFS, errno.EACCES), error

# All 4 solver default state dirs must reside inside the writable mount.
for svc in ('capsolver', 'captcha_ai', 'capzy', 'the_impulse'):
    d = default_state_dir(svc)
    assert state_root in d.parents, f'{svc} state dir outside mount: {d}'

class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}
    def json(self):
        return self._payload
    def close(self):
        pass

class FakeCapSolverSession:
    def __init__(self):
        self.calls = 0
        self.trust_env = True
        self.proxies = None
    def post(self, endpoint, **kwargs):
        self.calls += 1
        if endpoint.endswith('createTask'):
            return FakeResp({'errorId': 0, 'taskId': 'task-normal-1'})
        return FakeResp({
            'errorId': 0,
            'status': 'ready',
            'solution': {'cookies': {'cf_clearance': 'tok-1'}, 'userAgent': 'UA-1'},
        })

# 1. Normal CapSolver journal + lock path under read-only rootfs.
solver = CapSolverClient('fake-key-1', session=FakeCapSolverSession(), sleep=lambda _: None)
solver.deadline = solver.clock() + 120
with solver._guard():
    solver._write(status='pending', task_id='task-normal-1')
    solver._write(status='terminal', outcome='ready', task_id='task-normal-1')
assert solver.state_path.is_file(), f'journal missing: {solver.state_path}'
assert state_root in solver.state_path.parents, solver.state_path
assert (solver._parallel_root / 'parallel' / 'scheduler.lock').is_file()

# 2. Leave an unlocked pending CapSolver record AND a pending CaptchaAI record
#    to simulate container crash/replacement right after paid submission.
cap_slot = default_state_dir('capsolver') / 'parallel' / 'slot-0.json'
cap_slot.parent.mkdir(parents=True, exist_ok=True)
cap_slot.write_text(json.dumps({
    'service': 'capsolver',
    'status': 'pending',
    'task_id': 'task-interrupted-cap-1',
    'updated_at': 1700000000.0,
}), encoding='utf-8')

ai_solver = CaptchaAIClient('fake-ai-key', session=FakeCapSolverSession(), sleep=lambda _: None)
ai_slot = default_state_dir('captcha_ai') / 'parallel' / 'slot-0.json'
ai_slot.parent.mkdir(parents=True, exist_ok=True)
ai_slot.write_text(json.dumps({
    'service': 'captcha_ai',
    'status': 'pending',
    'task_id': '99887766',
    'attempt_id': 'a' * 32,
    'credential_scope': ai_solver._credential_scope,
    'updated_at': 1700000000.0,
}), encoding='utf-8')
print('PHASE1_OK')
"""

PHASE2_SCRIPT = r"""
import json, os
from pathlib import Path
from problem_solvers.human_emulator.tasks.base import default_state_dir
from problem_solvers.human_emulator.solvers.capsolver import CapSolverClient
from problem_solvers.human_emulator.solvers.captcha_ai import CaptchaAIClient

assert os.geteuid() == 10001, f'expected uid 10001, got {os.geteuid()}'

# 1. Verify pending CapSolver record survived container replacement and admission preserves it.
cap_dir = default_state_dir('capsolver')
cap_slot = cap_dir / 'parallel' / 'slot-0.json'
assert cap_slot.is_file(), 'pending capsolver record did not survive container replacement'
assert json.loads(cap_slot.read_text(encoding='utf-8'))['task_id'] == 'task-interrupted-cap-1'

class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}
    def json(self):
        return self._payload
    def close(self):
        pass

class FakeSession:
    def __init__(self):
        self.trust_env = True
        self.proxies = None

cap = CapSolverClient('fake-key-1', session=FakeSession(), sleep=lambda _: None)
cap.deadline = cap.clock() + 120
with cap._guard():
    cap._write(status='terminal', outcome='ready', task_id='task-after-restart-2')

preserved = list((cap_dir / 'unknown-outcomes').glob('slot-0-*/original.json'))
assert len(preserved) == 1, f'expected 1 preserved unknown snapshot, found {preserved}'
orig = json.loads(preserved[0].read_text(encoding='utf-8'))
rec = json.loads((preserved[0].parent / 'record.json').read_text(encoding='utf-8'))
assert orig['task_id'] == 'task-interrupted-cap-1'
assert rec['outcome'] == 'unknown' and rec['automatic_original_retry'] is False

# 2. Verify pending CaptchaAI record survived container replacement and admission preserves it.
ai_dir = default_state_dir('captcha_ai')
ai_slot = ai_dir / 'parallel' / 'slot-0.json'
assert ai_slot.is_file(), 'pending captcha_ai record did not survive container replacement'
ai = CaptchaAIClient('fake-ai-key', session=FakeSession(), sleep=lambda _: None)
ai.deadline = ai.clock() + 120
with ai._guard():
    ai._write(status='terminal', outcome='ready', task_id='99887767')

preserved = list((ai_dir / 'unknown-outcomes').glob('slot-0-*/original.json'))
assert len(preserved) == 1, f'expected 1 preserved unknown snapshot, found {preserved}'
assert json.loads(preserved[0].read_text(encoding='utf-8'))['task_id'] == '99887766'
assert json.loads(ai_slot.read_text(encoding='utf-8'))['task_id'] == '99887767'
print('PHASE2_OK')
"""


def smoke(image: str) -> None:
    volume = f'gateway-smoke-state-{uuid.uuid4().hex[:12]}'
    subprocess.run(['docker', 'volume', 'create', volume], check=True, stdout=subprocess.DEVNULL)
    common = [
        'docker', 'run', '--rm', '--network', 'none', '--read-only',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--tmpfs', '/tmp',
        '--mount', f'type=volume,source={volume},target=/app/request_gateway/session_manager/state',
        image,
    ]
    try:
        r1 = subprocess.run([*common, 'python', '-X', 'utf8', '-B', '-c', PHASE1_SCRIPT],
                            capture_output=True, text=True, timeout=45)
        if r1.returncode != 0 or 'PHASE1_OK' not in r1.stdout:
            raise RuntimeError(f'gateway smoke phase 1 failed ({r1.returncode}): {r1.stdout}\n{r1.stderr}')

        r2 = subprocess.run([*common, 'python', '-X', 'utf8', '-B', '-c', PHASE2_SCRIPT],
                            capture_output=True, text=True, timeout=45)
        if r2.returncode != 0 or 'PHASE2_OK' not in r2.stdout:
            raise RuntimeError(f'gateway smoke phase 2 failed ({r2.returncode}): {r2.stdout}\n{r2.stderr}')
        print('gateway writable journal + replacement smoke OK')
    finally:
        subprocess.run(['docker', 'volume', 'rm', '-f', volume], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    smoke(sys.argv[1])
