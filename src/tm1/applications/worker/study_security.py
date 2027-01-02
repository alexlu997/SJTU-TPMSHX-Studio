"""Bind private study members to a fixed workspace and their byte digests."""

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
from time import sleep
from uuid import uuid4

from .history_store import (
    _ensure_local_subtree,
    _pin_members,
    _require_local_regular_file,
    _resolve_root_final_path,
    _sha256_file_raw,
)
from .job_store import compact
from .study_protocol import reject


def digest(data):
    return hashlib.sha256(compact(data).encode()).hexdigest()


def unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("Duplicate key")
    return out


def read(path, limit=32 * 1024**2):
    if path.stat().st_size > limit:
        reject("capacity")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    compact(data)
    return data


_WIN_RESERVED_CHARS = frozenset(
    {chr(i) for i in range(32)} | {'"', "*", ":", "<", ">", "?", "|", "/", "\\"}
)
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{c}" for c in "123456789\xb9\xb2\xb3"}
    | {f"LPT{c}" for c in "123456789\xb9\xb2\xb3"}
)


def _is_reserved_windows_name(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    if part[-1:] in (".", " "):
        return part not in (".", "..")
    if _WIN_RESERVED_CHARS.intersection(part):
        return True
    return part.partition(".")[0].rstrip(" ").upper() in _WIN_RESERVED_NAMES


def relative(name):
    if (
        not isinstance(name, str)
        or ":" in name
        or Path(name).anchor
        or any(
            x in ("", ".", "..")
            or x.rstrip(" .") != x
            or (os.name == "nt" and _is_reserved_windows_name(x))
            for x in name.replace("\\", "/").split("/")
        )
    ):
        reject("path_denied")
    return Path(name)


def file_info(path, root=None):
    return dict(
        name=path.name if root is None else path.relative_to(root).as_posix(),
        bytes=path.stat().st_size,
        sha256=_sha256_file_raw(path),
    )


def check_hdf(path):
    import h5py

    seen = set()

    def visit(group):
        if group.id in seen:
            return
        seen.add(group.id)
        for name in group:
            if not isinstance(group.get(name, getlink=True), h5py.HardLink):
                reject("path_denied")
            member = group[name]
            if isinstance(member, h5py.Group):
                visit(member)
            elif isinstance(member, h5py.Dataset):
                opts = member.id.get_create_plist()
                if (
                    member.is_virtual
                    or member.external
                    or any(
                        opts.get_filter(i)[0] not in (1, 2, 3, 4, 5, 6)
                        for i in range(opts.get_nfilters())
                    )
                ):
                    reject("path_denied")
            else:
                reject("path_denied")

    with h5py.File(path, "r") as root:
        visit(root)


def check_paths(value):
    if isinstance(value, dict):
        for k, v in value.items():
            if (
                k
                in (
                    "directory",
                    "case_file",
                    "record_file",
                    "coarse_rounded_directory",
                    "metrics_file",
                    "result_file",
                    "run_file",
                    "checkpoint_file",
                    "native_file",
                    "fine_check_directory",
                )
                and v
            ):
                relative(v)
            check_paths(v)
    elif isinstance(value, list):
        for v in value:
            check_paths(v)


@contextmanager
def pinned_tree(root, folder, expected=None):
    """Hold every directory and file through the last native read."""
    final = _resolve_root_final_path(root)
    files = []
    with ExitStack() as pins:

        def visit(path):
            _pin_members(pins, root, final, path, ())
            for child in sorted(path.iterdir()):
                _ensure_local_subtree(root, child)
                if child.is_dir():
                    visit(child)
                    continue
                _require_local_regular_file(root, child)
                _pin_members(pins, root, final, path, (child.name,))
                files.append(file_info(child, folder))
                if child.suffix == ".h5":
                    check_hdf(child)
                elif child.name == "case.yaml":
                    from tm1.file_io.case_io import load_case_header

                    _require_local_regular_file(root, path / "case.h5")
                    load_case_header(child, path / "case.h5")
                elif child.suffix == ".json" and child.name not in (
                    "quick_design.json",
                    "metrics.json",
                ):
                    check_paths(read(child, 256 * 1024**2))

        visit(folder)
        if expected is not None and files != expected:
            reject("evidence_invalid")
        yield files


@contextmanager
def desktop_copies(root, source, files):
    from tm1.file_io.file_snapshot import copy_policy

    def copy_tree(src, dst, *, copy_function, ignore=None):
        path = Path(src)
        target = Path(dst)
        if source is not None and path.is_relative_to(source):
            members = [
                source / relative(f["name"])
                for f in files
                if (source / f["name"]).is_relative_to(path)
            ]
        else:
            with pinned_tree(root, path) as items:
                return copy_members(
                    path,
                    target,
                    [path / relative(f["name"]) for f in items],
                    copy_function,
                    ignore,
                )
        return copy_members(path, target, members, copy_function, ignore)

    with copy_policy(copy_tree):
        yield


def copy_members(src, dst, members, copy_function, ignore):
    if shutil.disk_usage(dst.parent).free < sum(f.stat().st_size for f in members):
        reject("disk_full")
    dst.mkdir()
    for f in members:
        if ignore and f.name in ignore(str(f.parent), [f.name]):
            continue
        target = dst / f.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_function(str(f), str(target))
        if target.stat().st_nlink != 1 or _sha256_file_raw(f) != _sha256_file_raw(
            target
        ):
            reject("evidence_invalid")
    return os.fspath(dst)


def private_folder(stack, root, path):
    """Create a new task folder below a pinned private parent."""
    final = _resolve_root_final_path(root)
    _ensure_local_subtree(root, path.parent, allow_missing_tail=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _pin_members(stack, root, final, path.parent, ())
    path.mkdir(mode=0o700)
    _pin_members(stack, root, final, path, ())


def write_once(path, data):
    with path.open("xb") as stream:
        stream.write((compact(data) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def publish_document(path, data, *, staging, exclusive=False):
    """Flush and verify a document on the same volume before publication."""
    temp = staging / f".{uuid4()}.tmp"
    try:
        write_once(temp, data)
        if digest(read(temp)) != digest(data):
            reject("evidence_invalid")
        if exclusive:
            if os.name == "nt":
                os.rename(temp, path)
            else:
                os.link(temp, path)
                temp.unlink()
        else:
            # A Windows trace reader can briefly hold the previous head.
            for retry in range(21):
                try:
                    os.replace(temp, path)
                    break
                except PermissionError as error:
                    if getattr(error, "winerror", None) not in (5, 32) or retry == 20:
                        raise
                    sleep(0.01)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temp.unlink(missing_ok=True)
