"""Classify changed repository paths for fast CI routing and verify repository hygiene."""
from __future__ import annotations

import argparse
import ast
import fnmatch
import importlib.util
import json
from pathlib import Path
import posixpath
import re
import shlex
import subprocess
import sys
import tomllib
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BO_PACKAGES = frozenset({'botorch', 'gpytorch', 'torch'})
_MINIMAL_POSTPROCESS_FORBIDDEN_ROOTS = frozenset({
    'CoolProp',
    'botorch',
    'gpytorch',
    'matplotlib',
    'pandas',
    'pyvista',
    'scipy',
    'torch',
    'vtk',
})
_MINIMAL_POSTPROCESS_FORBIDDEN_MODULES = frozenset({
    'tm1.cpp_interface._native_geometry',
    'tm1.physical_models.tpms_phase',
    'tm1.postprocess.lattice_mesh',
    'tm1.postprocess.lattice_qc',
})

_DOC_EXACT = frozenset({
    'README.md',
    'AGENTS.md',
    'CLAUDE.md',
    'LICENSE',
    'desktop/README.md',
})

_BACKEND_PREFIXES = (
    'src/',
    'tests/python/',
    'tests/cpp/',
    'native/',
    'engineering/',
    'examples/',
    'desktop/fixtures/',
)
_BACKEND_EXACT = frozenset({
    'desktop/scripts/templates.py',
    'desktop/scripts/run_worker_integration.py',
    'desktop/tests/test_engine.py',
    'desktop/tests/study_flow.py',
    'desktop/tests/ntop_build.py',
    'desktop/tests/verify_kit.py',
    'main.py',
    'pyproject.toml',
    'requirements.txt',
    'MANIFEST.in',
    'data-revision.txt',
    '.github/workflows/ci.yml',
    '.github/workflows/native.yml',
})

_WORKER_EXTRA_PREFIXES = (
    'src/tm1/applications/worker/',
    'src/tm1/applications/ntop/',
    'src/tm1/mcp/',
    'tests/python/worker/',
    'tests/python/mcp/',
)

_FRONTEND_PREFIXES = (
    'desktop/frontend/',
)
_FRONTEND_EXACT = frozenset({
    'desktop/index.html',
    'desktop/tsconfig.json',
    'desktop/package.json',
    'desktop/pnpm-lock.yaml',
    'src/tm1/model_configs/model_parameters_v1.json',
    '.github/workflows/desktop.yml',
    '.github/workflows/ci.yml',
})

_RUST_PREFIXES = (
    'desktop/src-tauri/',
    'desktop/packaging/',
    'desktop/fixtures/',
    'examples/cases/',
    'src/tm1/applications/protocol/',
    'src/tm1/applications/worker/',
    'src/tm1/applications/ntop/',
    'tests/python/worker/fixtures/',
)
_RUST_EXACT = frozenset({
    'desktop/scripts/make_icons.py',
    'desktop/scripts/templates.py',
    'desktop/scripts/run_worker_integration.py',
    'desktop/tests/test_engine.py',
    'desktop/tests/study_flow.py',
    'desktop/tests/ntop_build.py',
    'desktop/tests/verify_kit.py',
    'desktop/package.json',
    'desktop/pnpm-lock.yaml',
    '.github/workflows/desktop.yml',
    '.github/workflows/ci.yml',
    '.github/workflows/native.yml',
})

_INTEGRATION_PREFIXES = (
    'desktop/src-tauri/',
    'desktop/packaging/',
    'desktop/fixtures/',
    'desktop/tests/fixtures/',
    'src/tm1/applications/protocol/',
    'src/tm1/applications/worker/',
    'src/tm1/applications/ntop/',
    'src/tm1/mcp/',
    'tests/python/worker/fixtures/',
    'tests/python/mcp/',
    'native/',
    'engineering/native_build/',
    'engineering/scripts/',
    'engineering/requirements/',
    '.github/actions/',
)
_INTEGRATION_EXACT = frozenset({
    'src/tm1/applications/optimization/phase_bundle.py',
    'src/tm1/file_io/vtk_export.py',
    'desktop/frontend/bridge.ts',
    'desktop/frontend/study/api.ts',
    'desktop/frontend/study/designFields.ts',
    'desktop/frontend/study/projection.ts',
    'desktop/frontend/study/NtopBuild.tsx',
    'desktop/frontend/study/GeometryQuality.tsx',
    'desktop/frontend/report/protocol.ts',
    'desktop/frontend/report/useReport.ts',
    'desktop/scripts/templates.py',
    'desktop/scripts/run_worker_integration.py',
    'desktop/tests/test_engine.py',
    'desktop/tests/study_flow.py',
    'desktop/tests/ntop_build.py',
    'desktop/tests/verify_kit.py',
    'desktop/tests/check_embedded.py',
    '.github/workflows/ci.yml',
    '.github/workflows/desktop.yml',
    '.github/workflows/native.yml',
})

_NON_DOC_KNOWN_PREFIXES = (
    'desktop/tests/',
    '.github/',
)
_NON_DOC_KNOWN_EXACT = frozenset({
    '.gitignore',
    '.gitattributes',
    '.worktreeinclude',
})

_ABI_STAGES = ('geometry', 'preparation', 'solver', 'result')
_CPP_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/')
_NB_MODULE_RE = re.compile(r'\bNB_MODULE\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,')
_CPP_INTERFACE_ATTR_RE = re.compile(
    r'\b[A-Za-z_][A-Za-z0-9_]*\s*\.\s*attr\s*\(\s*"([^"]*INTERFACE_VERSION)"\s*\)\s*=\s*([^;]+);'
)


def _is_doc(path: str) -> bool:
    return path.startswith('docs/') or path in _DOC_EXACT or path.endswith('.md')


def _is_frontend_test(path: str) -> bool:
    return path.startswith('desktop/tests/') and path.endswith('.mjs')


def _is_desktop_python_test(path: str) -> bool:
    return path.startswith('desktop/tests/') and path.endswith('.py')


def classify_paths(paths: list[str] | None) -> dict[str, bool]:
    """Return CI lane flags for a list of changed repo-relative paths.

    Pass None when the base diff is unavailable to run all core lanes safely.
    """
    if paths is None:
        return {
            'backend': True,
            'worker_extra': True,
            'frontend': True,
            'rust': True,
            'linux_postprocess': True,
            'integration': True,
        }

    flags = {
        'backend': False,
        'worker_extra': False,
        'frontend': False,
        'rust': False,
        'linux_postprocess': False,
        'integration': False,
    }
    for raw in paths:
        path = raw.strip().replace('\\', '/')
        if not path or _is_doc(path):
            continue
        matched = False
        if path in _BACKEND_EXACT or path.startswith(_BACKEND_PREFIXES):
            flags['backend'] = True
            flags['linux_postprocess'] = True
            matched = True
        if path.startswith(_WORKER_EXTRA_PREFIXES):
            flags['worker_extra'] = True
            matched = True
        if path in _FRONTEND_EXACT or path.startswith(_FRONTEND_PREFIXES) or _is_frontend_test(path):
            flags['frontend'] = True
            matched = True
        if path in _RUST_EXACT or path.startswith(_RUST_PREFIXES):
            flags['rust'] = True
            matched = True
        if path in _INTEGRATION_EXACT or path.startswith(_INTEGRATION_PREFIXES) or _is_desktop_python_test(path):
            flags['integration'] = True
            flags['backend'] = True
            flags['rust'] = True
            if path.startswith('.github/actions/'):
                flags['linux_postprocess'] = True
                flags['frontend'] = True
            matched = True
        if not matched:
            if path in _NON_DOC_KNOWN_EXACT or path.startswith(_NON_DOC_KNOWN_PREFIXES):
                if path.startswith('.github/workflows/') or path.startswith('.github/actions/'):
                    flags['backend'] = True
                    flags['linux_postprocess'] = True
                    flags['frontend'] = True
                    flags['rust'] = True
                    flags['integration'] = True
                elif path.startswith('desktop/tests/'):
                    flags['backend'] = True
                    flags['linux_postprocess'] = True
                    flags['rust'] = True
                    flags['integration'] = True
            else:
                # Fail closed on unrecognized paths so new directories are never silently skipped.
                flags['backend'] = True
                flags['linux_postprocess'] = True
                flags['frontend'] = True
                flags['rust'] = True
                flags['integration'] = True
    return flags


def changed_paths_from_git(base: str, head: str) -> list[str] | None:
    """Return changed file paths between base and head, or None if unavailable."""
    if not base or set(base) == {'0'}:
        return None
    check = subprocess.run(
        ['git', 'cat-file', '-e', f'{base}^{{commit}}'],
        capture_output=True,
        check=False,
    )
    if check.returncode != 0:
        return None
    diff = subprocess.run(
        ['git', 'diff', '--name-only', '--no-renames', '-z', base, head],
        capture_output=True,
        check=False,
    )
    if diff.returncode != 0:
        return None
    raw = diff.stdout.decode('utf-8', errors='strict')
    return [entry for entry in raw.split('\0') if entry]


def tracked_repo_files(repo_root: Path) -> set[str]:
    """Return case-sensitive repo-relative POSIX paths tracked by Git."""
    proc = subprocess.run(
        ['git', '-C', str(repo_root), 'ls-files', '-z'],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode('utf-8', errors='replace').strip()
        raise RuntimeError(f'git ls-files failed for {repo_root}: {stderr}')
    raw = proc.stdout.decode('utf-8', errors='strict')
    return {entry.replace('\\', '/') for entry in raw.split('\0') if entry}


def _tracked_dirs(tracked_files: set[str]) -> set[str]:
    dirs = {''}
    for rel in tracked_files:
        cur = posixpath.dirname(rel)
        while cur and cur not in dirs:
            dirs.add(cur)
            cur = posixpath.dirname(cur)
    return dirs


def _markdown_parser():
    try:
        from markdown_it import MarkdownIt
    except ImportError as exc:
        raise RuntimeError(
            'markdown-it-py is required for check-hygiene; install via '
            'pip install -c engineering/requirements/base.txt markdown-it-py'
        ) from exc
    return MarkdownIt('commonmark', {'html': False}).enable('table')


def verify_junit(xml_path: Path, *, min_tests: int = 1, allow_skipped: int = 0) -> tuple[int, int, int, int]:
    """Validate a pytest JUnit XML report and raise SystemExit on policy violation."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    suites = [root] if root.tag == 'testsuite' else list(root.findall('testsuite'))
    if not suites:
        raise SystemExit(f'JUnit report {xml_path} contains no testsuite elements')
    tests = sum(int(s.attrib.get('tests', '0')) for s in suites)
    failures = sum(int(s.attrib.get('failures', '0')) for s in suites)
    errors = sum(int(s.attrib.get('errors', '0')) for s in suites)
    skipped = sum(int(s.attrib.get('skipped', '0')) for s in suites)
    if tests < min_tests:
        raise SystemExit(f'Expected at least {min_tests} tests in {xml_path}, found {tests}')
    if failures > 0 or errors > 0:
        raise SystemExit(f'JUnit report {xml_path} has {failures} failures and {errors} errors')
    if skipped > allow_skipped:
        raise SystemExit(
            f'Unexpected skipped tests in {xml_path}: {skipped} (allowed {allow_skipped})'
        )
    return tests, failures, errors, skipped


def _has_bo_marker(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for deco in node.decorator_list:
        target = deco.func if isinstance(deco, ast.Call) else deco
        if (
            isinstance(target, ast.Attribute)
            and target.attr == 'bo'
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == 'mark'
        ):
            return True
    return False


def _uses_optional_bo(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            if any(alias.name.split('.')[0] in _BO_PACKAGES for alias in child.names):
                return True
        elif isinstance(child, ast.ImportFrom) and child.module:
            if child.module.split('.')[0] in _BO_PACKAGES:
                return True
        elif isinstance(child, ast.Call):
            fn = child.func
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr == 'importorskip'
                and child.args
                and isinstance(child.args[0], ast.Constant)
                and isinstance(child.args[0].value, str)
                and child.args[0].value.split('.')[0] in _BO_PACKAGES
            ):
                return True
    return False


def check_test_hygiene(tests_root: Path) -> list[str]:
    """Check CI test isolation rules: BO tests carry @pytest.mark.bo and postprocess stays minimal."""
    violations: list[str] = []
    for path in sorted(tests_root.rglob('*.py')):
        rel = path.relative_to(tests_root).as_posix()
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        if rel.startswith('postprocess/'):
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                else:
                    continue
                for mod in names:
                    root = mod.split('.')[0]
                    if (
                        root in _MINIMAL_POSTPROCESS_FORBIDDEN_ROOTS
                        or mod in _MINIMAL_POSTPROCESS_FORBIDDEN_MODULES
                        or any(mod.startswith(f'{m}.') for m in _MINIMAL_POSTPROCESS_FORBIDDEN_MODULES)
                    ):
                        violations.append(
                            f'{rel}:{node.lineno}: forbidden non-minimal import {mod!r} in tests/python/postprocess'
                        )
        if path.name.startswith('test_'):
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test_'):
                    if _uses_optional_bo(node) and not _has_bo_marker(node):
                        violations.append(
                            f'{rel}:{node.lineno}: {node.name} uses optional BoTorch/PyTorch without @pytest.mark.bo'
                        )
    return violations


def _top_level_bindings(tree: ast.Module) -> list[tuple[str, ast.expr | None, int]]:
    bindings: list[tuple[str, ast.expr | None, int]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings.append((target.id, node.value, node.lineno))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bindings.append((node.target.id, node.value, node.lineno))
    return bindings


def _int_constant(node: ast.expr | None) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    return None


def _read_python_version(version_path: Path) -> tuple[str | None, list[str]]:
    if not version_path.is_file():
        return None, [f'{version_path.as_posix()}: missing version module']
    tree = ast.parse(version_path.read_text(encoding='utf-8'), filename=str(version_path))
    matches = [
        (value, lineno)
        for name, value, lineno in _top_level_bindings(tree)
        if name == '__version__'
    ]
    if len(matches) != 1:
        return None, [f'src/tm1/_version.py: expected exactly one __version__ binding, found {len(matches)}']
    value, lineno = matches[0]
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value.strip()):
        return None, [f'src/tm1/_version.py:{lineno}: __version__ must be a non-empty string literal']
    return value.value, []


def check_version_parity(repo_root: Path, *, release_tag: str = '') -> list[str]:
    """Verify product version parity across Python, desktop manifests, Cargo.lock, and optional tag."""
    violations: list[str] = []
    py_ver, err = _read_python_version(repo_root / 'src/tm1/_version.py')
    violations.extend(err)
    if py_ver is None:
        return violations

    pyproject_path = repo_root / 'pyproject.toml'
    if not pyproject_path.is_file():
        violations.append('pyproject.toml: missing file')
    else:
        pyproject = tomllib.loads(pyproject_path.read_text(encoding='utf-8'))
        project = pyproject.get('project', {})
        dynamic = project.get('dynamic', [])
        if 'version' in project:
            violations.append(f'pyproject.toml: static project.version {project["version"]!r} duplicates src/tm1/_version.py')
        if not isinstance(dynamic, list) or 'version' not in dynamic:
            violations.append('pyproject.toml: project.dynamic must include "version"')
        attr = pyproject.get('tool', {}).get('setuptools', {}).get('dynamic', {}).get('version', {}).get('attr')
        if attr != 'tm1._version.__version__':
            violations.append(
                f'pyproject.toml: tool.setuptools.dynamic.version.attr is {attr!r}, expected "tm1._version.__version__"'
            )

    for rel in ('desktop/package.json', 'desktop/src-tauri/tauri.conf.json'):
        path = repo_root / rel
        if not path.is_file():
            violations.append(f'{rel}: missing file')
            continue
        data = json.loads(path.read_text(encoding='utf-8'))
        actual = data.get('version') if isinstance(data, dict) else None
        if not isinstance(actual, str) or actual != py_ver:
            violations.append(f'{rel}: version is {actual!r}, expected {py_ver!r} (from src/tm1/_version.py)')

    cargo_toml_path = repo_root / 'desktop/src-tauri/Cargo.toml'
    cargo_name: str | None = None
    if not cargo_toml_path.is_file():
        violations.append('desktop/src-tauri/Cargo.toml: missing file')
    else:
        cargo_data = tomllib.loads(cargo_toml_path.read_text(encoding='utf-8'))
        pkg = cargo_data.get('package', {})
        cargo_name = pkg.get('name') if isinstance(pkg, dict) else None
        actual = pkg.get('version') if isinstance(pkg, dict) else None
        if not isinstance(cargo_name, str) or not cargo_name.strip():
            violations.append('desktop/src-tauri/Cargo.toml: missing package.name')
            cargo_name = None
        if not isinstance(actual, str) or actual != py_ver:
            violations.append(
                f'desktop/src-tauri/Cargo.toml: version is {actual!r}, expected {py_ver!r} (from src/tm1/_version.py)'
            )

    cargo_lock_path = repo_root / 'desktop/src-tauri/Cargo.lock'
    if not cargo_lock_path.is_file():
        violations.append('desktop/src-tauri/Cargo.lock: missing file')
    elif cargo_name is not None:
        lock_data = tomllib.loads(cargo_lock_path.read_text(encoding='utf-8'))
        packages = lock_data.get('package', [])
        local_pkgs = [
            entry
            for entry in packages
            if isinstance(entry, dict) and entry.get('name') == cargo_name and 'source' not in entry
        ]
        if len(local_pkgs) != 1:
            violations.append(
                f'desktop/src-tauri/Cargo.lock: expected 1 local package entry for {cargo_name!r} without source, '
                f'found {len(local_pkgs)}'
            )
        else:
            actual = local_pkgs[0].get('version')
            if not isinstance(actual, str) or actual != py_ver:
                violations.append(
                    f'desktop/src-tauri/Cargo.lock: local package {cargo_name!r} version is {actual!r}, '
                    f'expected {py_ver!r} (from src/tm1/_version.py)'
                )

    if release_tag:
        expected_tag = f'v{py_ver}'
        if release_tag != expected_tag:
            violations.append(
                f'release tag {release_tag!r} does not match expected {expected_tag!r} from src/tm1/_version.py'
            )

    return violations


def _read_expected_abis(extensions_path: Path) -> tuple[dict[str, dict[str, int]] | None, list[str]]:
    if not extensions_path.is_file():
        return None, ['src/tm1/cpp_interface/extensions.py: missing file']
    tree = ast.parse(extensions_path.read_text(encoding='utf-8'), filename=str(extensions_path))
    found: dict[str, list[tuple[ast.expr | None, int]]] = {}
    for name, value, lineno in _top_level_bindings(tree):
        if name in ('_VERSIONS', 'A1_INTERFACE_VERSION', 'PHASE_INTERFACE_VERSION', 'ADJOINT_INTERFACE_VERSION'):
            found.setdefault(name, []).append((value, lineno))

    violations: list[str] = []
    for key in ('_VERSIONS', 'A1_INTERFACE_VERSION', 'PHASE_INTERFACE_VERSION', 'ADJOINT_INTERFACE_VERSION'):
        entries = found.get(key, [])
        if len(entries) != 1:
            violations.append(f'src/tm1/cpp_interface/extensions.py: expected one {key} binding, found {len(entries)}')
    if violations:
        return None, violations

    versions_node, versions_line = found['_VERSIONS'][0]
    a1_ver = _int_constant(found['A1_INTERFACE_VERSION'][0][0])
    phase_ver = _int_constant(found['PHASE_INTERFACE_VERSION'][0][0])
    adjoint_ver = _int_constant(found['ADJOINT_INTERFACE_VERSION'][0][0])
    if a1_ver is None:
        violations.append('src/tm1/cpp_interface/extensions.py: A1_INTERFACE_VERSION must be an integer literal')
    if phase_ver is None:
        violations.append('src/tm1/cpp_interface/extensions.py: PHASE_INTERFACE_VERSION must be an integer literal')
    if adjoint_ver is None:
        violations.append('src/tm1/cpp_interface/extensions.py: ADJOINT_INTERFACE_VERSION must be an integer literal')
    if not isinstance(versions_node, ast.Dict):
        violations.append(f'src/tm1/cpp_interface/extensions.py:{versions_line}: _VERSIONS must be a dict literal')
        return None, violations

    stage_versions: dict[str, int] = {}
    for k_node, v_node in zip(versions_node.keys, versions_node.values, strict=True):
        if not (isinstance(k_node, ast.Constant) and isinstance(k_node.value, str)):
            violations.append(f'src/tm1/cpp_interface/extensions.py:{versions_line}: _VERSIONS keys must be strings')
            continue
        v_int = _int_constant(v_node)
        if v_int is None:
            violations.append(
                f'src/tm1/cpp_interface/extensions.py:{versions_line}: _VERSIONS[{k_node.value!r}] must be an integer'
            )
            continue
        if k_node.value in stage_versions:
            violations.append(
                f'src/tm1/cpp_interface/extensions.py:{versions_line}: duplicate _VERSIONS key {k_node.value!r}'
            )
            continue
        stage_versions[k_node.value] = v_int

    if set(stage_versions) != set(_ABI_STAGES):
        violations.append(
            f'src/tm1/cpp_interface/extensions.py:{versions_line}: _VERSIONS keys {sorted(stage_versions)} '
            f'do not match expected {sorted(_ABI_STAGES)}'
        )
    if violations or a1_ver is None or phase_ver is None or adjoint_ver is None:
        return None, violations

    return {
        '_tm1_geometry': {'INTERFACE_VERSION': stage_versions['geometry'], 'PHASE_INTERFACE_VERSION': phase_ver},
        '_tm1_preparation': {'INTERFACE_VERSION': stage_versions['preparation'], 'A1_INTERFACE_VERSION': a1_ver},
        '_tm1_solver': {
            'INTERFACE_VERSION': stage_versions['solver'],
            'A1_INTERFACE_VERSION': a1_ver,
            'ADJOINT_INTERFACE_VERSION': adjoint_ver,
        },
        '_tm1_result': {'INTERFACE_VERSION': stage_versions['result'], 'A1_INTERFACE_VERSION': a1_ver},
    }, []


def _strip_cpp_comments(source: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith(('"', "'")):
            return token
        if token.startswith('//'):
            return ''
        return '\n' * token.count('\n')

    return _CPP_TOKEN_RE.sub(_replace, source)


def _check_cpp_binding_abi(
    repo_root: Path,
    stage: str,
    expected_attrs: dict[str, int],
) -> list[str]:
    rel = f'native/bindings/{stage}_module.cpp'
    path = repo_root / rel
    if not path.is_file():
        return [f'{rel}: missing binding source']
    stripped = _strip_cpp_comments(path.read_text(encoding='utf-8'))
    violations: list[str] = []

    module_name = f'_tm1_{stage}'
    nb_modules = _NB_MODULE_RE.findall(stripped)
    if nb_modules != [module_name]:
        violations.append(f'{rel}: expected NB_MODULE({module_name}, ...), found {nb_modules!r}')

    actual: dict[str, int] = {}
    for match in _CPP_INTERFACE_ATTR_RE.finditer(stripped):
        attr_name = match.group(1)
        rhs = match.group(2).strip()
        lineno = stripped.count('\n', 0, match.start()) + 1
        if not re.fullmatch(r'\d+', rhs):
            violations.append(f'{rel}:{lineno}: {attr_name} assignment {rhs!r} must be a decimal integer literal')
            continue
        if attr_name in actual:
            violations.append(f'{rel}:{lineno}: duplicate {attr_name} binding')
            continue
        actual[attr_name] = int(rhs)

    if actual != expected_attrs:
        violations.append(f'{rel}: ABI attributes {actual!r} do not match expected {expected_attrs!r}')
    return violations


def _check_stub_abi(repo_root: Path, stage: str, expected_attrs: dict[str, int]) -> list[str]:
    rel = f'src/tm1/cpp_interface/_tm1_{stage}.pyi'
    path = repo_root / rel
    if not path.is_file():
        return [f'{rel}: missing stub file']
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    violations: list[str] = []
    actual: dict[str, int] = {}
    for name, value, lineno in _top_level_bindings(tree):
        if name == 'INTERFACE_VERSION' or name.endswith('_INTERFACE_VERSION'):
            parsed = _int_constant(value)
            if parsed is None:
                violations.append(f'{rel}:{lineno}: {name} must be an integer literal')
                continue
            if name in actual:
                violations.append(f'{rel}:{lineno}: duplicate {name} declaration')
                continue
            actual[name] = parsed
    if actual != expected_attrs:
        violations.append(f'{rel}: ABI declarations {actual!r} do not match expected {expected_attrs!r}')
    return violations


def _check_native_stages_doc_abi(repo_root: Path, expected: dict[str, dict[str, int]]) -> list[str]:
    rel = 'docs/native-stages.md'
    path = repo_root / rel
    if not path.is_file():
        return [f'{rel}: missing file']
    md = _markdown_parser()
    tokens = md.parse(path.read_text(encoding='utf-8'))
    toml_blocks = [
        tok
        for tok in tokens
        if tok.type == 'fence' and (tok.info.strip().split() or [''])[0].lower() == 'toml'
    ]
    if len(toml_blocks) != 1:
        return [f'{rel}: expected exactly one ```toml ABI block, found {len(toml_blocks)}']
    block = toml_blocks[0]
    line = (block.map[0] + 1) if block.map else 1
    try:
        parsed = tomllib.loads(block.content)
    except tomllib.TOMLDecodeError as exc:
        return [f'{rel}:{line}: invalid TOML ABI block: {exc}']

    violations: list[str] = []
    if set(parsed.keys()) != set(expected.keys()):
        violations.append(
            f'{rel}:{line}: TOML ABI modules {sorted(parsed.keys())} do not match expected {sorted(expected.keys())}'
        )
    for mod_name, exp_attrs in expected.items():
        if mod_name not in parsed:
            continue
        raw_entry = parsed[mod_name]
        if not isinstance(raw_entry, dict) or any(
            not isinstance(v, int) or isinstance(v, bool) for v in raw_entry.values()
        ):
            violations.append(f'{rel}:{line}: {mod_name} must map interface names to integers')
            continue
        if raw_entry != exp_attrs:
            violations.append(f'{rel}:{line}: {mod_name} has {raw_entry!r}, expected {exp_attrs!r}')
    return violations


def check_abi_parity(repo_root: Path) -> list[str]:
    """Verify native ABI and capability versions across loader, bindings, stubs, and docs/native-stages.md."""
    expected, violations = _read_expected_abis(repo_root / 'src/tm1/cpp_interface/extensions.py')
    if expected is None:
        return violations
    for stage in _ABI_STAGES:
        exp_attrs = expected[f'_tm1_{stage}']
        violations.extend(_check_cpp_binding_abi(repo_root, stage, exp_attrs))
        violations.extend(_check_stub_abi(repo_root, stage, exp_attrs))
    violations.extend(_check_native_stages_doc_abi(repo_root, expected))
    return violations


def _iter_markdown_tokens(tokens: list, parent_line: int = 1):
    for tok in tokens:
        line = (tok.map[0] + 1) if tok.map else parent_line
        yield tok, line
        if tok.children:
            yield from _iter_markdown_tokens(tok.children, line)


def _normalize_repo_path(base_dir: str, rel_target: str) -> tuple[str | None, bool]:
    expects_dir = rel_target.endswith('/') or rel_target in ('.', './') or rel_target.endswith('/.')
    if rel_target.startswith('/'):
        stack: list[str] = []
        raw_parts = rel_target.lstrip('/').split('/')
    else:
        stack = [part for part in base_dir.split('/') if part]
        raw_parts = rel_target.split('/')
    for part in raw_parts:
        if not part or part == '.':
            continue
        if part == '..':
            if not stack:
                return None, expects_dir
            stack.pop()
            continue
        stack.append(part)
    return '/'.join(stack), expects_dir


def check_markdown_links(repo_root: Path, tracked_files: set[str] | None = None) -> list[str]:
    """Verify that all relative links and images in tracked Markdown files resolve to tracked repo paths."""
    tracked = tracked_files if tracked_files is not None else tracked_repo_files(repo_root)
    dirs = _tracked_dirs(tracked)
    md = _markdown_parser()
    violations: list[str] = []

    for rel_md in sorted(path for path in tracked if path.endswith('.md')):
        md_path = repo_root / rel_md
        if not md_path.is_file():
            violations.append(f'{rel_md}: tracked Markdown file is missing on disk')
            continue
        base_dir = posixpath.dirname(rel_md)
        tokens = md.parse(md_path.read_text(encoding='utf-8'))
        for tok, line in _iter_markdown_tokens(tokens):
            if tok.type == 'link_open':
                raw_target = tok.attrGet('href') or ''
            elif tok.type == 'image':
                raw_target = tok.attrGet('src') or ''
            else:
                continue
            target = raw_target.strip()
            if not target or target.startswith('#') or target.startswith('//'):
                continue
            parts = urlsplit(target)
            if parts.scheme:
                continue
            decoded = unquote(parts.path)
            if not decoded:
                continue
            if '\\' in decoded:
                violations.append(f'{rel_md}:{line}: relative link {target!r} must use POSIX slashes')
                continue
            norm, expects_dir = _normalize_repo_path(base_dir, decoded)
            if norm is None:
                violations.append(f'{rel_md}:{line}: link {target!r} escapes repository root')
                continue
            if expects_dir:
                if norm not in dirs:
                    violations.append(
                        f'{rel_md}:{line}: directory link {target!r} (resolved {norm or "."!r}) is not a tracked directory'
                    )
            elif norm not in tracked and norm not in dirs:
                violations.append(
                    f'{rel_md}:{line}: broken relative link {target!r} (resolved {norm!r})'
                )
    return violations


def check_manifest_paths(repo_root: Path, tracked_files: set[str] | None = None) -> list[str]:
    """Verify tracked paths listed in tests/python/ci_daily.txt and engineering/native_build/notice-files.tsv."""
    tracked = tracked_files if tracked_files is not None else tracked_repo_files(repo_root)
    dirs = _tracked_dirs(tracked)
    violations: list[str] = []

    daily_rel = 'tests/python/ci_daily.txt'
    daily_path = repo_root / daily_rel
    if not daily_path.is_file():
        violations.append(f'{daily_rel}: missing file')
    else:
        for lineno, raw in enumerate(daily_path.read_text(encoding='utf-8').splitlines(), start=1):
            entry = raw.strip()
            if not entry or entry.startswith('#'):
                continue
            if '\\' in entry:
                violations.append(f'{daily_rel}:{lineno}: entry {entry!r} must use POSIX slashes')
                continue
            has_selector = '::' in entry
            path_part = entry.split('::', 1)[0].rstrip('/')
            if has_selector:
                if path_part not in tracked:
                    violations.append(f'{daily_rel}:{lineno}: test file {path_part!r} is not a tracked file')
            elif path_part not in tracked and path_part not in dirs:
                violations.append(f'{daily_rel}:{lineno}: test path {path_part!r} is not tracked')

    notices_rel = 'engineering/native_build/notice-files.tsv'
    notices_path = repo_root / notices_rel
    if not notices_path.is_file():
        violations.append(f'{notices_rel}: missing file')
    else:
        seen_dests: dict[str, int] = {}
        for lineno, raw in enumerate(notices_path.read_text(encoding='utf-8').splitlines(), start=1):
            if not raw.strip():
                continue
            cols = raw.split('\t')
            if len(cols) != 2 or not cols[0].strip() or not cols[1].strip():
                violations.append(f'{notices_rel}:{lineno}: expected two non-empty tab-separated columns')
                continue
            src_rel, dst_rel = cols[0].strip(), cols[1].strip()
            if '\\' in src_rel or '\\' in dst_rel:
                violations.append(f'{notices_rel}:{lineno}: paths must use POSIX slashes')
                continue
            if src_rel not in tracked:
                violations.append(f'{notices_rel}:{lineno}: notice source {src_rel!r} is not a tracked file')
            dst_norm, _ = _normalize_repo_path('', dst_rel)
            if dst_rel.startswith('/') or dst_norm is None or not dst_norm:
                violations.append(f'{notices_rel}:{lineno}: invalid notice destination {dst_rel!r}')
                continue
            if dst_norm in seen_dests:
                violations.append(
                    f'{notices_rel}:{lineno}: duplicate notice destination {dst_norm!r} '
                    f'(first seen on line {seen_dests[dst_norm]})'
                )
            else:
                seen_dests[dst_norm] = lineno

    return violations


def _load_packaging_inputs_module(repo_root: Path):
    mod_path = repo_root / 'desktop/packaging/packaging_inputs.py'
    spec = importlib.util.spec_from_file_location('_tm1_packaging_inputs_hygiene', mod_path)
    if spec is None or spec.loader is None:
        raise ValueError(f'Unable to load {mod_path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_packaging_hygiene(
    repo_root: Path,
    *,
    tracked_files: set[str] | None = None,
) -> list[str]:
    """Verify desktop packaging pins, requirement locks, rust license supplements, and templates JSON."""
    tracked = tracked_files if tracked_files is not None else tracked_repo_files(repo_root)
    violations: list[str] = []

    packaging_dir = repo_root / 'desktop/packaging'
    inputs_rel = 'desktop/packaging/packaging_inputs.py'
    if not (repo_root / inputs_rel).is_file():
        return [f'{inputs_rel}: missing packaging inputs module']
    try:
        pkg_inputs = _load_packaging_inputs_module(repo_root)
    except Exception as exc:
        return [f'{inputs_rel}: failed to import cleanly: {exc}']

    pins_rel = 'desktop/packaging/native-pins.json'
    pins_path = repo_root / pins_rel
    if not pins_path.is_file():
        violations.append(f'{pins_rel}: missing native pins file')
    else:
        try:
            pkg_inputs.load_native_pins(pins_path)
        except Exception as exc:
            violations.append(f'{pins_rel}: {exc}')

    for include_bo in (False, True):
        try:
            pkg_inputs.resolve_wheel_specs(repo_root, include_bo=include_bo)
        except Exception as exc:
            violations.append(f'desktop/packaging/packaging_inputs.py: wheel lock check failed: {exc}')

    cargo_lock = repo_root / 'desktop/src-tauri/Cargo.lock'
    try:
        pkg_inputs.load_rust_license_supplements(packaging_dir, cargo_lock if cargo_lock.is_file() else None)
    except Exception as exc:
        violations.append(f'desktop/packaging/rust-licenses.json: {exc}')

    # Ensure stage.py does not reintroduce hardcoded native commit pins or duplicated wheel version tables.
    stage_rel = 'desktop/packaging/stage.py'
    stage_path = repo_root / stage_rel
    if not stage_path.is_file():
        violations.append(f'{stage_rel}: missing file')
    else:
        tree = ast.parse(stage_path.read_text(encoding='utf-8'), filename=str(stage_path))
        forbidden = {'BASE_NATIVE', 'GEOMETRY_NATIVE', 'BUILDS', 'BASE_WHEELS', 'BO_WHEELS'}
        for name, _, lineno in _top_level_bindings(tree):
            if name in forbidden:
                violations.append(f'{stage_rel}:{lineno}: remove hardcoded {name}; read from packaging_inputs / native-pins.json')

    # Verify generated desktop templates fixture is tracked and valid JSON (full parity runs in base env via --check).
    tpl_rel = 'desktop/fixtures/templates.json'
    tpl_path = repo_root / tpl_rel
    if tpl_rel not in tracked:
        violations.append(f'{tpl_rel}: file is not tracked')
    elif not tpl_path.is_file():
        violations.append(f'{tpl_rel}: missing file')
    else:
        try:
            parsed = json.loads(tpl_path.read_text(encoding='utf-8'))
            if not isinstance(parsed, list) or len(parsed) != 4:
                violations.append(f'{tpl_rel}: expected a JSON list of 4 templates')
        except Exception as exc:
            violations.append(f'{tpl_rel}: invalid JSON: {exc}')

    return violations


def check_manifest_in(
    repo_root: Path,
    *,
    tracked_files: set[str] | None = None,
) -> list[str]:
    """Verify positive include and graft entries in MANIFEST.in match tracked repository files."""
    tracked = tracked_files if tracked_files is not None else tracked_repo_files(repo_root)
    rel = 'MANIFEST.in'
    path = repo_root / rel
    if not path.is_file():
        return [f'{rel}: missing file']
    violations: list[str] = []
    for lineno, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            violations.append(f'{rel}:{lineno}: invalid syntax: {exc}')
            continue
        cmd, args = tokens[0], tokens[1:]
        if not args:
            violations.append(f'{rel}:{lineno}: directive {cmd!r} requires arguments')
            continue
        if cmd == 'include':
            for pattern in args:
                if '\\' in pattern:
                    violations.append(f'{rel}:{lineno}: pattern {pattern!r} must use POSIX slashes')
                    continue
                if any(ch in pattern for ch in '*?['):
                    matched = any(fnmatch.fnmatchcase(f, pattern) for f in tracked)
                else:
                    matched = pattern in tracked
                if not matched:
                    violations.append(f'{rel}:{lineno}: include target {pattern!r} matches no tracked file')
        elif cmd == 'graft':
            if len(args) != 1:
                violations.append(f'{rel}:{lineno}: graft expects one directory, got {args!r}')
                continue
            target = args[0].rstrip('/')
            if '\\' in target:
                violations.append(f'{rel}:{lineno}: graft target {args[0]!r} must use POSIX slashes')
                continue
            prefix = target + '/'
            if not any(f.startswith(prefix) for f in tracked):
                violations.append(f'{rel}:{lineno}: graft directory {args[0]!r} matches no tracked file')
    return violations


def check_repo_hygiene(
    repo_root: Path,
    *,
    tests_root: Path | None = None,
    release_tag: str = '',
    tracked_files: set[str] | None = None,
) -> list[str]:
    """Run all fast static repository hygiene checks."""
    effective_tests = tests_root if tests_root is not None else repo_root / 'tests/python'
    tracked = tracked_files if tracked_files is not None else tracked_repo_files(repo_root)
    violations: list[str] = []
    violations.extend(check_test_hygiene(effective_tests))
    violations.extend(check_version_parity(repo_root, release_tag=release_tag))
    violations.extend(check_abi_parity(repo_root))
    violations.extend(check_markdown_links(repo_root, tracked_files=tracked))
    violations.extend(check_manifest_paths(repo_root, tracked_files=tracked))
    violations.extend(check_manifest_in(repo_root, tracked_files=tracked))
    violations.extend(check_packaging_hygiene(repo_root, tracked_files=tracked))
    generator = repo_root / 'engineering/scripts/generate_ntop_remote.py'
    sync = subprocess.run([sys.executable, '-X', 'utf8', '-B', str(generator), '--check'],
                          capture_output=True, encoding='utf-8', check=False)
    if sync.returncode:
        violations.append(f'ntop_remote.py: {sync.stderr.strip()}')
    return violations


def run_isolated_postprocess(tests_dir: Path) -> int:
    """Run minimal-postprocess tests while blocking non-minimal dependencies via sys.meta_path."""
    blocked = sorted(_MINIMAL_POSTPROCESS_FORBIDDEN_ROOTS)
    script = (
        'import sys, pytest\n'
        f'BLOCKED = {blocked!r}\n'
        'class _MinimalBlocker:\n'
        '    def find_spec(self, fullname, path, target=None):\n'
        '        root = fullname.split(".")[0]\n'
        '        if root in BLOCKED or fullname.endswith("_tm1_geometry"):\n'
        '            raise ModuleNotFoundError(f"Blocked in minimal postprocess check: {fullname}")\n'
        '        return None\n'
        'sys.meta_path.insert(0, _MinimalBlocker())\n'
        f'raise SystemExit(pytest.main(["-q", {str(tests_dir)!r}]))\n'
    )
    proc = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', script], check=False)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_cls = sub.add_parser('classify', help='Classify changed files between git commits')
    p_cls.add_argument('--base', default='', help='Base commit SHA')
    p_cls.add_argument('--head', default='HEAD', help='Head commit SHA')
    p_cls.add_argument('--github-output', default='', help='Path to GITHUB_OUTPUT file')

    p_xml = sub.add_parser('check-junit', help='Verify JUnit XML counts and zero unexpected skips')
    p_xml.add_argument('xml_path', type=Path)
    p_xml.add_argument('--min-tests', type=int, default=1)
    p_xml.add_argument('--allow-skipped', type=int, default=0)

    p_hyg = sub.add_parser(
        'check-hygiene',
        help='Verify CI test isolation, version parity, native ABIs, Markdown links, and manifests',
    )
    p_hyg.add_argument('--tests-root', type=Path, default=None)
    p_hyg.add_argument('--repo-root', type=Path, default=_REPO_ROOT)
    p_hyg.add_argument('--release-tag', default='', help='Optional v* tag name to match against src/tm1/_version.py')

    p_pp = sub.add_parser('check-postprocess', help='Run tests/python/postprocess with non-minimal packages blocked')
    p_pp.add_argument('--tests-dir', type=Path, default=Path('tests/python/postprocess'))

    args = parser.parse_args(argv)
    if args.cmd == 'classify':
        paths = changed_paths_from_git(args.base, args.head)
        flags = classify_paths(paths)
        lines = [f'{key}={"true" if value else "false"}' for key, value in flags.items()]
        if args.github_output:
            with Path(args.github_output).open('a', encoding='utf-8') as stream:
                stream.write('\n'.join(lines) + '\n')
        print('\n'.join(lines))
        return 0

    if args.cmd == 'check-hygiene':
        repo_root = args.repo_root.resolve()
        tests_root = args.tests_root.resolve() if args.tests_root is not None else repo_root / 'tests/python'
        violations = check_repo_hygiene(repo_root, tests_root=tests_root, release_tag=args.release_tag)
        if violations:
            raise SystemExit('Repository hygiene violations:\n' + '\n'.join(violations))
        print(f'Repository hygiene OK: {repo_root}')
        return 0

    if args.cmd == 'check-postprocess':
        return run_isolated_postprocess(args.tests_dir)

    tests, failures, errors, skipped = verify_junit(
        args.xml_path,
        min_tests=args.min_tests,
        allow_skipped=args.allow_skipped,
    )
    print(f'JUnit OK: {tests} passed, {failures} failed, {errors} errors, {skipped} skipped')
    return 0


if __name__ == '__main__':
    sys.exit(main())
