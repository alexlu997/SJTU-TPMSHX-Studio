"""Pure-stdlib readers and validators for desktop packaging pins, wheels, and notices."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import re
import tomllib

COMPONENTS = ('geometry', 'preparation', 'solver', 'result')
NATIVE_PINS_FORMAT = 'tm1.native-pins/1'
RUST_LICENSES_FORMAT = 'tm1.rust-licenses/1'
PLATFORM_WINDOWS = 'windows-x64'
SIDECAR_KEYS = ('component', 'platform', 'source_commit', 'source_changes', 'sha256')
ALLOWED_EXTRA_INDEX_URLS = {'https://download.pytorch.org/whl/cpu'}
ALLOWED_LOCK_INCLUDES = {'base.txt'}
_COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_REQ_PIN_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.+_-]+)$')

# Pin distribution-to-import-root allowlists without duplicating locked versions.
BASE_WHEEL_ROOTS = {
    'numpy': 'numpy numpy.libs',
    'scipy': 'scipy scipy.libs',
    'h5py': 'h5py',
    'pyyaml': 'yaml _yaml',
}
BO_WHEEL_ROOTS = {
    'torch': 'torch functorch torchgen',
    'gpytorch': 'gpytorch',
    'botorch': 'botorch botorch_community',
    'linear_operator': 'linear_operator',
    'fsspec': 'fsspec',
    'jinja2': 'jinja2',
    'markupsafe': 'markupsafe',
    'networkx': 'networkx',
    'sympy': 'sympy',
    'mpmath': 'mpmath',
    'setuptools': 'setuptools _distutils_hack',
    'typing_extensions': 'typing_extensions.py',
    'filelock': 'filelock',
    'scikit_learn': 'sklearn',
    'threadpoolctl': 'threadpoolctl.py',
    'narwhals': 'narwhals',
    'joblib': 'joblib',
    'cloudpickle': 'cloudpickle',
    'ninja': 'ninja',
    'multipledispatch': 'multipledispatch',
    'pyre_extensions': 'pyre_extensions',
    'typing_inspect': 'typing_inspect.py',
    'mypy_extensions': 'mypy_extensions.py',
    'packaging': 'packaging',
}


def sha256_file(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def normalize_dist_name(name: str) -> str:
    return re.sub(r'[-_.]+', '_', name.strip().lower())


def load_strict_json_object(path: Path) -> dict:
    def _reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj: dict[str, object] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f'{path}: duplicate JSON key {key!r}')
            obj[key] = value
        return obj

    def _reject_constant(token: str) -> object:
        raise ValueError(f'{path}: non-finite JSON constant {token!r}')

    data = json.loads(
        path.read_text(encoding='utf-8'),
        object_pairs_hook=_reject_duplicates,
        parse_constant=_reject_constant,
    )
    if not isinstance(data, dict):
        raise ValueError(f'{path}: expected a JSON object')
    return data


def load_native_pins(path: Path) -> dict[str, str]:
    data = load_strict_json_object(path)
    expected_root = {'format', 'platform', 'components'}
    if set(data.keys()) != expected_root:
        raise ValueError(f'{path}: expected keys {sorted(expected_root)}, got {sorted(data.keys())}')
    if data['format'] != NATIVE_PINS_FORMAT:
        raise ValueError(f'{path}: expected format {NATIVE_PINS_FORMAT!r}, got {data["format"]!r}')
    if data['platform'] != PLATFORM_WINDOWS:
        raise ValueError(f'{path}: expected platform {PLATFORM_WINDOWS!r}, got {data["platform"]!r}')
    components = data['components']
    if not isinstance(components, dict) or set(components.keys()) != set(COMPONENTS):
        raise ValueError(f'{path}: components must match {list(COMPONENTS)}')
    pins: dict[str, str] = {}
    for comp in COMPONENTS:
        commit = components[comp]
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise ValueError(f'{path}: invalid commit for {comp!r}: {commit!r}')
        pins[comp] = commit
    return pins


def parse_requirements_lock(
    path: Path,
    *,
    allow_includes: bool = False,
    allow_cpu_extra_index: bool = False,
    selected_names: set[str] | None = None,
    _seen: set[Path] | None = None,
) -> dict[str, str]:
    resolved = path.resolve()
    seen = set() if _seen is None else set(_seen)
    if resolved in seen:
        raise ValueError(f'{path}: cyclic requirements include')
    seen.add(resolved)

    pins: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('-r '):
            if not allow_includes:
                raise ValueError(f'{path}:{lineno}: includes are not allowed here: {line!r}')
            target = line[3:].strip()
            if target not in ALLOWED_LOCK_INCLUDES:
                raise ValueError(f'{path}:{lineno}: unsupported include {target!r}')
            included = parse_requirements_lock(
                path.parent / target,
                allow_includes=False,
                allow_cpu_extra_index=False,
                selected_names=selected_names,
                _seen=seen,
            )
            for name, ver in included.items():
                if name in pins:
                    raise ValueError(f'{path}:{lineno}: duplicate pin for {name!r}')
                pins[name] = ver
            continue
        if line.startswith('--extra-index-url '):
            if not allow_cpu_extra_index:
                raise ValueError(f'{path}:{lineno}: unexpected extra index directive: {line!r}')
            url = line[len('--extra-index-url '):].strip()
            if url not in ALLOWED_EXTRA_INDEX_URLS:
                raise ValueError(f'{path}:{lineno}: unsupported extra index URL {url!r}')
            continue
        if line.startswith('-'):
            raise ValueError(f'{path}:{lineno}: unsupported directive {line!r}')

        spec_part, sep, marker_part = line.partition(';')
        match = _REQ_PIN_RE.fullmatch(spec_part.strip())
        if match is None:
            raise ValueError(f'{path}:{lineno}: expected exact == pin, got {line!r}')
        norm = normalize_dist_name(match.group(1))
        version = match.group(2)
        if sep:
            marker = marker_part.strip()
            if selected_names is not None and norm in selected_names:
                raise ValueError(f'{path}:{lineno}: selected wheel {norm!r} has unsupported marker {marker!r}')
            if marker not in {'sys_platform == "win32"', 'sys_platform == "darwin"'}:
                raise ValueError(f'{path}:{lineno}: unsupported marker {marker!r}')
        if norm in pins:
            raise ValueError(f'{path}:{lineno}: duplicate normalized package {norm!r}')
        pins[norm] = version
    return pins


def resolve_wheel_specs(repo_root: Path, *, include_bo: bool = False) -> dict[str, tuple[str, str]]:
    req_dir = repo_root / 'engineering/requirements'
    base_locks = parse_requirements_lock(
        req_dir / 'base.txt',
        allow_includes=False,
        allow_cpu_extra_index=False,
        selected_names=set(BASE_WHEEL_ROOTS),
    )
    resolved: dict[str, tuple[str, str]] = {}
    for name, roots in BASE_WHEEL_ROOTS.items():
        if name not in base_locks:
            raise ValueError(f'engineering/requirements/base.txt: missing required base wheel {name!r}')
        resolved[name] = (base_locks[name], roots)
    if include_bo:
        bo_locks = parse_requirements_lock(
            req_dir / 'bo-windows.txt',
            allow_includes=True,
            allow_cpu_extra_index=True,
            selected_names=set(BASE_WHEEL_ROOTS) | set(BO_WHEEL_ROOTS),
        )
        for name, roots in BO_WHEEL_ROOTS.items():
            if name not in bo_locks:
                raise ValueError(f'engineering/requirements/bo-windows.txt: missing required BO wheel {name!r}')
            resolved[name] = (bo_locks[name], roots)
    return resolved


def sanitize_build_record(
    record: dict,
    *,
    component: str,
    platform: str,
    commit: str,
    digest: str,
) -> dict[str, object]:
    if not isinstance(record, dict):
        raise ValueError(f'Build record for {component} must be a JSON object')
    if record.get('component') != component:
        raise ValueError(f'Unexpected component in build record for {component}: {record.get("component")!r}')
    if record.get('platform') != platform:
        raise ValueError(f'Unexpected platform in build record for {component}: {record.get("platform")!r}')
    if record.get('source_commit') != commit:
        raise ValueError(
            f'Unexpected source_commit in build record for {component}: '
            f'{record.get("source_commit")!r} != {commit!r}'
        )
    if record.get('source_changes') != [] or not isinstance(record.get('source_changes'), list):
        raise ValueError(f'Dirty or invalid source_changes in build record for {component}: {record.get("source_changes")!r}')
    if record.get('sha256') != digest:
        raise ValueError(f'SHA-256 mismatch in build record for {component}: {record.get("sha256")!r} != {digest!r}')
    return {
        'component': component,
        'platform': platform,
        'source_commit': commit,
        'source_changes': [],
        'sha256': digest,
    }


def validate_sanitized_build_record(
    record: dict,
    *,
    component: str,
    platform: str,
    digest: str,
    commit: str | None = None,
) -> None:
    if not isinstance(record, dict) or set(record.keys()) != set(SIDECAR_KEYS):
        raise ValueError(
            f'Sanitized build record for {component} must have exact keys {list(SIDECAR_KEYS)}, '
            f'got {sorted(record.keys()) if isinstance(record, dict) else type(record).__name__}'
        )
    actual_commit = record['source_commit']
    if not isinstance(actual_commit, str) or not _COMMIT_RE.fullmatch(actual_commit):
        raise ValueError(f'Invalid source_commit in sanitized record for {component}: {actual_commit!r}')
    if commit is not None and actual_commit != commit:
        raise ValueError(f'Commit mismatch in sanitized record for {component}: {actual_commit} != {commit}')
    sanitize_build_record(record, component=component, platform=platform, commit=actual_commit, digest=digest)


def load_rust_license_supplements(
    packaging_dir: Path,
    cargo_lock_path: Path | None = None,
) -> dict[tuple[str, str], dict[str, object]]:
    manifest_path = packaging_dir / 'rust-licenses.json'
    data = load_strict_json_object(manifest_path)
    if set(data.keys()) != {'format', 'supplements'}:
        raise ValueError(f'{manifest_path}: expected keys ["format", "supplements"]')
    if data['format'] != RUST_LICENSES_FORMAT:
        raise ValueError(f'{manifest_path}: expected format {RUST_LICENSES_FORMAT!r}, got {data["format"]!r}')
    supplements = data['supplements']
    if not isinstance(supplements, list):
        raise ValueError(f'{manifest_path}: supplements must be a list')

    lock_index: dict[tuple[str, str], list[dict]] | None = None
    if cargo_lock_path is not None:
        lock_doc = tomllib.loads(cargo_lock_path.read_text(encoding='utf-8'))
        lock_index = {}
        for pkg in lock_doc.get('package', []):
            if isinstance(pkg, dict) and isinstance(pkg.get('name'), str) and isinstance(pkg.get('version'), str):
                lock_index.setdefault((pkg['name'], pkg['version']), []).append(pkg)

    required_keys = {
        'name', 'version', 'license', 'source', 'checksum',
        'upstream_repository', 'upstream_commit', 'upstream_path', 'upstream_url',
        'file', 'sha256',
    }
    base_dir = packaging_dir.resolve()
    result: dict[tuple[str, str], dict[str, object]] = {}
    for idx, entry in enumerate(supplements):
        if not isinstance(entry, dict) or set(entry.keys()) != required_keys:
            raise ValueError(f'{manifest_path}: supplement[{idx}] has invalid keys')
        for field in required_keys:
            val = entry[field]
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f'{manifest_path}: supplement[{idx}].{field} must be a non-empty string')
        if not _SHA256_RE.fullmatch(entry['sha256']):
            raise ValueError(f'{manifest_path}: supplement[{idx}].sha256 must be 64-char lowercase hex')
        if not _SHA256_RE.fullmatch(entry['checksum']):
            raise ValueError(f'{manifest_path}: supplement[{idx}].checksum must be 64-char lowercase hex')
        if not _COMMIT_RE.fullmatch(entry['upstream_commit']):
            raise ValueError(f'{manifest_path}: supplement[{idx}].upstream_commit must be 40-char lowercase hex')
        rel = Path(entry['file'])
        if rel.is_absolute() or '..' in rel.parts or '\\' in entry['file']:
            raise ValueError(f'{manifest_path}: supplement[{idx}].file must be a safe POSIX relative path')
        full = (base_dir / rel).resolve()
        if not full.is_relative_to(base_dir) or not full.is_file():
            raise ValueError(f'{manifest_path}: supplement[{idx}] file missing or outside packaging dir: {entry["file"]}')
        raw = full.read_bytes()
        if not raw.strip():
            raise ValueError(f'{manifest_path}: supplement[{idx}] file is empty: {entry["file"]}')
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != entry['sha256']:
            raise ValueError(
                f'{manifest_path}: supplement[{idx}] sha256 mismatch for {entry["file"]}: '
                f'expected {entry["sha256"]}, got {actual_sha}'
            )
        key = (entry['name'], entry['version'])
        if key in result:
            raise ValueError(f'{manifest_path}: duplicate supplement entry for {key}')
        if lock_index is not None:
            matches = lock_index.get(key, [])
            if not any(m.get('source') == entry['source'] and m.get('checksum') == entry['checksum'] for m in matches):
                raise ValueError(
                    f'{manifest_path}: supplement {key} does not match source/checksum in {cargo_lock_path}'
                )
        result[key] = dict(entry, resolved_path=full)
    return result


def read_expected_abis_ast(extensions_path: Path) -> tuple[dict[str, int], dict[str, int]]:
    tree = ast.parse(extensions_path.read_text(encoding='utf-8'), filename=str(extensions_path))
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            values[node.target.id] = node.value
    versions_node = values.get('_VERSIONS')
    if not isinstance(versions_node, ast.Dict):
        raise ValueError(f'{extensions_path}: missing _VERSIONS dict literal')
    versions: dict[str, int] = {}
    for k_node, v_node in zip(versions_node.keys, versions_node.values, strict=True):
        if not (isinstance(k_node, ast.Constant) and isinstance(k_node.value, str)
                and isinstance(v_node, ast.Constant) and isinstance(v_node.value, int)
                and not isinstance(v_node.value, bool)):
            raise ValueError(f'{extensions_path}: invalid _VERSIONS entry')
        versions[k_node.value] = v_node.value
    if set(versions.keys()) != set(COMPONENTS):
        raise ValueError(f'{extensions_path}: _VERSIONS keys mismatch')

    def _get_int(name: str) -> int:
        node = values.get(name)
        if not (isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool)):
            raise ValueError(f'{extensions_path}: {name} must be an int literal')
        return node.value

    return versions, {
        'a1': _get_int('A1_INTERFACE_VERSION'),
        'phase': _get_int('PHASE_INTERFACE_VERSION'),
        'adjoint': _get_int('ADJOINT_INTERFACE_VERSION'),
    }
