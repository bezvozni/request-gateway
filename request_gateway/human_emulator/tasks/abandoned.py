"""Preserve an unlocked incomplete attempt; never replay its provider request."""
import hashlib
import json
from pathlib import Path
import time

from request_gateway.shared.files import write_atomic


def preserve_unknown(path, root):
    """Caller owns the slot's OS lock. Returns the saved snapshot.

    Publish exact bytes and an unknown audit before removing the live marker.
    A crash before removal leaves the marker for a later idempotent local pass;
    a crash after removal leaves both durable files. No terminal fact is invented.
    """
    path, root = Path(path), Path(root)
    if not path.exists():
        return None
    raw = path.read_bytes()
    try:
        state = json.loads(raw)
    except (ValueError, UnicodeError):
        state = None
    if isinstance(state, dict) and state.get('status') == 'terminal':
        return None
    digest = hashlib.sha256(raw).hexdigest()
    folder = root / 'unknown-outcomes' / (path.stem + '-' + digest)
    folder.mkdir(parents=True, exist_ok=True)
    original = folder / 'original.json'
    if original.exists() and original.read_bytes() != raw:
        raise OSError('unknown_snapshot_conflict')
    write_atomic(original, raw)
    write_atomic(folder / 'record.json', (json.dumps({
        'source': str(path.relative_to(root)), 'sha256': digest,
        'outcome': 'unknown', 'recorded_at': time.time(),
        'policy': 'continue_independent_requests',
        'decision': 'D-081',
        'automatic_original_retry': False, 'provider_calls': 0,
    }, indent=2) + '\n').encode('utf-8'))
    if path.read_bytes() != raw:
        raise OSError('unknown_source_changed')
    path.unlink()
    return original
