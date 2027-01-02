from contextlib import contextmanager
from contextvars import ContextVar
import errno
import hashlib
import os
from pathlib import Path
import shutil
import stat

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


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def snapshot_manifest(root, *, independent=False):
    """Bind local file contents and identities before reading a recovery archive."""
    members = {}
    digests = {}

    def visit(path):
        info = path.lstat()
        relative = path.relative_to(root)
        if stat.S_ISLNK(info.st_mode) or path.is_junction():
            raise ValueError(f'linked snapshot member: {relative}')
        identity = _identity(info)
        if stat.S_ISDIR(info.st_mode):
            members[relative] = (identity, None)
            for child in path.iterdir():
                visit(child)
        else:
            if not stat.S_ISREG(info.st_mode) or (independent and info.st_nlink != 1):
                raise ValueError(f'invalid snapshot member: {relative}')
            if identity not in digests:
                with path.open('rb') as stream:
                    if _identity(os.fstat(stream.fileno())) != identity:
                        raise ValueError(f'snapshot member changed: {relative}')
                    digests[identity] = hashlib.file_digest(stream, 'sha256').digest()
            members[relative] = (identity, digests[identity])
        if _identity(path.lstat()) != identity:
            raise ValueError(f'snapshot member changed: {relative}')

    visit(root)
    return members


def copy_verified_tree(source, target, manifest, *, exclude, on_output_created=None):
    """Copy independent files under the active copy policy. Verify both trees before publication."""
    def copy_file(src, dst):
        nonlocal on_output_created
        if on_output_created is not None:
            on_output_created(target)
            on_output_created = None
        path = Path(src)
        name = path.relative_to(source)
        if name not in manifest or _identity(path.lstat()) != manifest[name][0]:
            raise ValueError(f'source snapshot changed: {name}')
        with path.open('rb') as original, Path(dst).open('xb') as copy:
            shutil.copyfileobj(original, copy)

    def ignore(directory, names):
        return {exclude} if Path(directory) == source else set()

    copy_tree(source, target, copy_function=copy_file, ignore=ignore)
    if snapshot_manifest(source) != manifest:
        raise ValueError('source snapshot changed during recovery')
    copied = snapshot_manifest(target, independent=True)
    expected = {p: digest for p, (_, digest) in manifest.items() if digest is not None and p != Path(exclude)}
    if {p: digest for p, (_, digest) in copied.items() if digest is not None} != expected:
        raise ValueError('copied snapshot differs from the verified source')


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
