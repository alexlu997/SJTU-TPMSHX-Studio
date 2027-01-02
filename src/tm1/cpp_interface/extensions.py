from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import sys
import threading
from types import ModuleType

from tm1.run_control.provenance import PUBLISHED_LIBRARY_DIR

_VERSIONS = {'result': 3, 'geometry': 5, 'preparation': 5, 'solver': 3}
A1_INTERFACE_VERSION = 1
ADJOINT_INTERFACE_VERSION = 1
ADJOINT_METRICS = ('Q_adv_A', 'Q_adv_B', 'dP_A', 'dP_B', 'T_out_A', 'T_out_B', 'exchange_A_to_solid')
PHASE_INTERFACE_VERSION = 3
_PHASE_REQUIRED_SYMBOLS = (
    'phase_sample',
    'phase_surface',
    'lattice_cover',
    'PhaseCancel',
    'Connectivity',
    'xy_coefficients',
    'tensor_knots',
    'axis_coefficients',
)
_LOCK = threading.Lock()
_Identity = tuple[int, int, int, int]

@dataclass
class Loaded:
    module: ModuleType
    path: Path
    sha256: str
    published: dict | None
    identities: set[tuple[Path, _Identity]] = field(default_factory=set)

_loaded: dict[str, Loaded] = {}
_changed: dict[str, str] = {}
_resolved_paths: dict[tuple[str, str | None], Path] = {}

def _path(stage: str, selected: str | Path | None) -> Path:
    variable = f'TPMSHX_{stage.upper()}_EXTENSION'
    if selected is None:
        selected = os.environ.get(variable)
    cache_key = (stage, None if selected is None else str(selected))
    cached = _resolved_paths.get(cache_key)
    if cached is not None:
        return cached
    if selected is None:
        machine = platform.machine().lower()
        if sys.platform == 'darwin' and machine in ('arm64', 'aarch64'):
            host = 'macos-arm64'
        elif sys.platform == 'win32' and machine in ('amd64', 'x86_64'):
            host = 'windows-x64'
        elif stage == 'result' and sys.platform == 'linux' and machine in ('amd64', 'x86_64'):
            host = 'linux-x86_64'
        else:
            raise RuntimeError(f'no default {stage} extension for {sys.platform}/{machine}; set {variable}')
        suffix = '.pyd' if sys.platform == 'win32' else '.abi3.so'
        folder = (Path(getattr(sys, '_MEIPASS')) / 'native' if getattr(sys, 'frozen', False)
                  else PUBLISHED_LIBRARY_DIR / host)
        selected = folder / f'_tm1_{stage}{suffix}'
    elif not str(selected).strip():
        raise RuntimeError(f'{variable} must name a prebuilt {stage} extension')
    resolved = Path(selected).expanduser().resolve()
    _resolved_paths[cache_key] = resolved
    return resolved

def _module_origin(path: Path) -> str:
    # LoadLibraryEx also appends dependency names to the resolved DLL directory.
    # Keep the public path and file identity independent of the Windows prefix.
    name = str(path)
    if sys.platform != 'win32' or name.startswith(('\\\\?\\', '\\\\.\\')):
        return name
    if name.startswith('\\\\'):
        return '\\\\?\\UNC\\' + name[2:]
    return '\\\\?\\' + name


def _identity(path: Path) -> _Identity:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

def _record(stage: str, path: Path, digest: str) -> dict | None:
    sidecar = path.with_name('build.json' if stage == 'solver' else f'{stage}-build.json')
    try:
        record = json.loads(sidecar.read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get('sha256') == digest else None

def load(stage: str, path: str | Path | None = None) -> Loaded:
    version = _VERSIONS[stage]
    with _LOCK:
        if stage in _changed:
            raise RuntimeError(_changed[stage])
        selected = _path(stage, path)
        try:
            identity = _identity(selected)
        except FileNotFoundError as problem:
            raise FileNotFoundError(
                problem.errno, f'prebuilt native {stage} extension is missing', str(selected)
            ) from problem
        pair = selected, identity
        previous = _loaded.get(stage)
        if previous and pair in previous.identities:
            return previous
        with selected.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if previous:
            if digest != previous.sha256:
                raise RuntimeError(f'loaded {stage} extension {previous.path} differs from {selected}; use a new process')
            previous.identities.add(pair)
            return previous
        name = f'{__package__}._tm1_{stage}'
        try:
            spec = importlib.util.spec_from_file_location(name, _module_origin(selected))
            if spec is None or spec.loader is None:
                raise ImportError(f'cannot import {stage} extension at {selected}')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            actual = getattr(module, 'INTERFACE_VERSION', None)
            if actual != version:
                raise RuntimeError(f'unsupported {stage} interface {actual} in {selected}; expected {version}')
            published = _record(stage, selected, digest)
        finally:
            current: _Identity | None
            try:
                current = _identity(selected)
            except FileNotFoundError:
                current = None
            if identity != current:
                _changed[stage] = f'{stage} extension changed during load of {selected}; use a new process'
                raise RuntimeError(_changed[stage])
        sys.modules[name] = module
        result = Loaded(module, selected, digest, published, {pair})
        _loaded[stage] = result
        return result


def require_desktop_hx_capability(
    *,
    preparation_path: str | Path | None = None,
    solver_path: str | Path | None = None,
    result_path: str | Path | None = None,
) -> dict[str, int]:
    """Verify that loaded preparation, solver, and result extensions support desktop_hx_v1."""
    paths = {
        'preparation': preparation_path,
        'solver': solver_path,
        'result': result_path,
    }
    versions: dict[str, int] = {}
    for stage, path in paths.items():
        loaded = load(stage, path)
        actual = getattr(loaded.module, 'A1_INTERFACE_VERSION', None)
        if actual != A1_INTERFACE_VERSION:
            raise RuntimeError(
                f'native {stage} extension at {loaded.path} lacks desktop_hx_v1 capability '
                f'(A1_INTERFACE_VERSION={actual!r}, expected {A1_INTERFACE_VERSION}); '
                'rebuild or reinstall the matching native libraries'
            )
        versions[stage] = int(actual)
    return versions


def _adjoint_solver(solver_path: str | Path | None) -> ModuleType:
    selected = solver_path if solver_path is not None else os.environ.get('TPMSHX_NATIVE_SOLVER_EXTENSION')
    loaded = load('solver', selected)
    version = getattr(loaded.module, 'ADJOINT_INTERFACE_VERSION', None)
    if (type(version) is not int or version != ADJOINT_INTERFACE_VERSION
            or not callable(getattr(loaded.module, 'adjoint_v1', None))
            or not callable(getattr(loaded.module, 'AdjointCancel', None))):
        raise RuntimeError(
            f'native solver at {loaded.path} lacks adjoint_v1 '
            f'(ADJOINT_INTERFACE_VERSION={version!r}, expected {ADJOINT_INTERFACE_VERSION})'
        )
    return loaded.module


def require_adjoint_capability(solver_path: str | Path | None = None) -> int:
    """Require the independent adjoint API in a version 3 solver."""
    return int(_adjoint_solver(solver_path).ADJOINT_INTERFACE_VERSION)


def adjoint_capabilities(path: str | Path | None = None) -> dict:
    """Query the selected solver. Limit older ABI 1 builds to the common feature set."""
    module = _adjoint_solver(path)
    if hasattr(module, 'adjoint_capabilities'):
        caps = module.adjoint_capabilities()
        if (not isinstance(caps, dict) or type(caps.get('interface_version')) is not int
                or caps['interface_version'] != ADJOINT_INTERFACE_VERSION):
            raise RuntimeError('native adjoint capabilities disagree with the solver interface')
        return caps
    return dict(
        interface_version=1, dimensions=(2, 3), fluids=('air', 'water'),
        energy_models=('integral_cp_T',), flow_pressure_modes=('inlet', 'local'),
        df_policies=('cfd_smooth', 'experimental'), momentum_orders=('fou', 'sou'),
        preconditioners=('frozen',), objectives=ADJOINT_METRICS,
        limits=dict(cell_limit=3456, flow_dof_limit=14000, total_dof_limit=38000, memory_bytes=2 << 30),
        supports_cancel=True,
    )


def require_phase_capability(geometry_path: str | Path | None = None) -> int:
    """Verify that the loaded geometry extension supports Route 2 phase and QC kernels."""
    loaded = load('geometry', geometry_path)
    actual = getattr(loaded.module, 'PHASE_INTERFACE_VERSION', None)
    if actual != PHASE_INTERFACE_VERSION:
        raise RuntimeError(
            f'native geometry extension at {loaded.path} lacks Route 2 phase capability '
            f'(PHASE_INTERFACE_VERSION={actual!r}, expected {PHASE_INTERFACE_VERSION}); '
            'rebuild or reinstall the matching native libraries'
        )
    missing = [name for name in _PHASE_REQUIRED_SYMBOLS if not callable(getattr(loaded.module, name, None))]
    if missing:
        raise RuntimeError(
            f'native geometry extension at {loaded.path} is missing required Route 2 symbols: '
            f'{", ".join(missing)}'
        )
    return int(actual)
