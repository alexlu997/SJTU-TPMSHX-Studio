from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
import os
from pathlib import Path
import tempfile

_replace_guard = ContextVar('replace_guard', default=None)

@contextmanager
def guard_replace(path, guard):
    """Guard only the atomic replacement. Leave staging interruptible."""
    token = _replace_guard.set((Path(path), guard))
    try:
        yield
    finally:
        _replace_guard.reset(token)

def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))

def write_json(path, data):
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False))

def write_text(path, text):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
        guard = _replace_guard.get()
        with guard[1]() if guard and guard[0] == path else nullcontext():
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path
