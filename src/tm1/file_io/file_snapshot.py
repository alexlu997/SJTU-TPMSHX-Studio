from contextlib import contextmanager
from contextvars import ContextVar
import errno
import os
from pathlib import Path
import shutil

from .file_set import staged_files

_runtime_files = {}
_policy = ContextVar('snapshot_copy', default=None)


@contextmanager
def copy_policy(copy_tree):
    token = _policy.set(copy_tree)
    try:
        yield
    finally:
        _policy.reset(token)


def copy_tree(*args, **kwargs):
    return (_policy.get() or shutil.copytree)(*args, **kwargs)

def copy_snapshot(source, target):
    source, target = Path(source), Path(target)
    if _policy.get() is not None:
        return shutil.copyfile(source, target)
    with staged_files([target]) as stage:
        temporary = stage / target.name
        try:
            os.link(source, temporary)
        except OSError as error:
            if (error.errno not in (errno.EXDEV, errno.EPERM, errno.EACCES,
                                   errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK)
                    and getattr(error, 'winerror', None) not in (1, 50, 1142)):
                raise
            shutil.copy2(source, temporary)
    return str(target)

def copy_saved_file(source, target):
    if Path(source).suffix.lower() in ('.h5', '.dylib', '.dll', '.so', '.pyd'):
        return copy_snapshot(source, target)
    return shutil.copy2(source, target)

def register_runtime_snapshot(path):
    path = Path(path).resolve(strict=True)
    _runtime_files[path] = path

def retain_runtime(source, target):
    source, target = Path(source).resolve(strict=True), Path(target)
    if _policy.get() is not None:
        if not target.exists() or source.read_bytes() != target.read_bytes():
            shutil.copyfile(source, target)
        return source
    contents = source.read_bytes()
    retained = _runtime_files.get(source)
    if retained is not None and (not retained.is_file() or retained.read_bytes() != contents):
        retained = None
    if target.is_file() and target.read_bytes() == contents:
        retained = retained or target
    elif retained is not None:
        copy_snapshot(retained, target)
    else:
        with staged_files([target]) as stage:
            temporary = stage / target.name
            shutil.copy2(source, temporary)
            if temporary.read_bytes() != contents or source.read_bytes() != contents:
                raise OSError('native library changed while its runtime was retained')
        retained = target
    _runtime_files[source] = retained
    register_runtime_snapshot(target)
    return retained
