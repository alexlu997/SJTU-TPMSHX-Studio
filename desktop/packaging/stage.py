"""Build a local Windows kit from clean sources and verified native images."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import zipfile

PACKAGING = Path(__file__).resolve().parent
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))
import packaging_inputs  # noqa: E402

DESKTOP = PACKAGING.parent
ROOT = Path(os.environ.get('TM1_ROOT', DESKTOP.parent)).resolve()
TOOLS = Path(os.environ.get('TM1_DESKTOP_TOOLS_DIR', DESKTOP / 'tools')).resolve()
OUTPUT = Path(os.environ.get('TM1_DESKTOP_OUT', DESKTOP / 'tmp/kits')).resolve()
NATIVE = Path('native/lib/windows-x64')
PUBLISHED = Path(os.environ.get('TM1_NATIVE_DIR', ROOT / NATIVE))
PYTHON_SHA256 = '76f238f606250c87c6beac75dccd35ee99070a13490555936abb6cb64ecce3d0'
RUST_TARGET = 'x86_64-pc-windows-msvc'
PINS_FILE = PACKAGING / 'native-pins.json'


def sha(file):
    with file.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def place(src, dest):
    dest.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(src, dest)


def find_nsis():
    if 'TM1_MAKENSIS' in os.environ:
        return Path(os.environ['TM1_MAKENSIS']).resolve()
    local = list(TOOLS.glob('nsis/*/makensis.exe'))
    if (TOOLS / 'nsis/makensis.exe').is_file():
        return TOOLS / 'nsis/makensis.exe'
    if len(local) == 1:
        return local[0]
    if not local:
        if exe := shutil.which('makensis.exe'):
            return Path(exe)
        for key in ('ProgramFiles(x86)', 'ProgramFiles'):
            exe = Path(os.environ[key]) / 'NSIS/makensis.exe'
            if exe.is_file():
                return exe
    raise ValueError('Set TM1_MAKENSIS to one NSIS compiler executable')


def find_crt():
    if 'TM1_VC_CRT_DIR' in os.environ:
        return Path(os.environ['TM1_VC_CRT_DIR'])
    dirs = [path for key in ('ProgramFiles', 'ProgramFiles(x86)')
            for path in Path(os.environ[key]).glob(
                'Microsoft Visual Studio/*/*/VC/Redist/MSVC/*/x64/Microsoft.VC*.CRT')
            if re.fullmatch(r'\d+(\.\d+)+', path.parents[1].name)]
    if not dirs:
        raise ValueError('Set TM1_VC_CRT_DIR to the x64 CRT directory')
    return max(dirs, key=lambda path: tuple(map(int, path.parents[1].name.split('.'))))


def find_cargo():
    candidate = TOOLS / 'rust/bin/cargo.exe'
    if candidate.is_file():
        return candidate
    if exe := shutil.which('cargo'):
        return Path(exe)
    raise FileNotFoundError('cargo executable not found in TM1_DESKTOP_TOOLS_DIR/rust/bin or PATH')


def stage_wheels(site, target, wheels):
    versions = {}
    for name, (version, roots) in wheels.items():
        info = site / f'{name}-{version}.dist-info'
        dist = importlib.metadata.Distribution.at(info)
        if dist.version != version or dist.name.lower().replace('-', '_') != name:
            raise ValueError(f'Expected {name}=={version}')
        allow = {info.name, *roots.split()}
        seen = set()
        for row in dist.files:
            rel = Path(row)
            # pyre_extensions imports its test package at module load.
            if ('tests' in rel.parts and name != 'pyre_extensions') or '__pycache__' in rel.parts:
                continue
            if rel.parts[0] not in allow:
                continue
            if rel.suffix in ('.pyc', '.pyi'):
                continue
            src = site / rel
            if '..' in rel.parts or ':' in str(rel) or src.resolve(strict=True) != src.absolute():
                raise ValueError(f'Unsafe wheel member {rel}')
            place(src, target / rel)
            seen.add(rel.parts[0])
        if seen != allow or not license_files(target / info.name):
            raise ValueError(f'Incomplete wheel or missing license for {name}')
        versions[name] = version
    return versions


def license_files(info):
    return [p for p in info.rglob('*') if p.is_file() and
            (p.name.lower().startswith(('copying', 'license', 'notice')) or 'licenses' in p.parts)]


def stage_python(python):
    archive = TOOLS / 'python.zip'
    if sha(archive) != PYTHON_SHA256:
        raise ValueError('Unexpected embedded Python archive')
    with zipfile.ZipFile(archive) as z:
        z.extractall(python)
    stem = f'python{sys.version_info.major}{sys.version_info.minor}'
    config = python / f'{stem}._pth'
    if not config.is_file():
        raise ValueError('Use the same Python minor version as the embedded runtime')
    config.write_text(f'{stem}.zip\n.\n..\\src\n..\n', encoding='ascii')
    site = Path(sys.prefix) / 'Lib/site-packages'
    bo_site = Path(os.environ.get('TM1_BO_SITE_PACKAGES', site)).resolve(strict=True)
    include_bo = 'TM1_BO_SITE_PACKAGES' in os.environ or (bo_site / 'torch').exists()
    all_specs = packaging_inputs.resolve_wheel_specs(ROOT, include_bo=include_bo)
    base_specs = {k: all_specs[k] for k in packaging_inputs.BASE_WHEEL_ROOTS}
    versions = stage_wheels(site, python, base_specs)
    if include_bo:
        bo_specs = {k: all_specs[k] for k in packaging_inputs.BO_WHEEL_ROOTS}
        versions.update(stage_wheels(bo_site, python, bo_specs))
    (python.parent / 'python-packages.json').write_text(
        json.dumps(versions, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    crt = find_crt()
    for dll in ('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll'):
        place(crt / dll, python / dll)
    hashes = {p.relative_to(python).as_posix(): sha(p) for p in sorted(python.rglob('*')) if p.is_file()}
    (python.parent / 'wheel-hashes.json').write_text(
        json.dumps(hashes, sort_keys=True, indent=2) + '\n', encoding='utf-8')


def stage_native(engine):
    pins = packaging_inputs.load_native_pins(PINS_FILE)
    expected_abis, _ = packaging_inputs.read_expected_abis_ast(
        ROOT / 'src/tm1/cpp_interface/extensions.py'
    )
    records = {}
    staged_paths = {}
    for component in packaging_inputs.COMPONENTS:
        commit = pins[component]
        abi = expected_abis[component]
        name = f'_tm1_{component}.pyd'
        metadata = 'build.json' if component == 'solver' else f'{component}-build.json'
        src_lib = PUBLISHED / name
        src_meta = PUBLISHED / metadata
        dest = engine / NATIVE
        src_digest = sha(src_lib)
        raw_record = packaging_inputs.load_strict_json_object(src_meta)
        place(src_lib, dest / name)
        digest = sha(dest / name)
        if digest != src_digest:
            raise ValueError(f'Copied native image digest mismatch: {name}')
        sanitized = packaging_inputs.sanitize_build_record(
            raw_record,
            component=component,
            platform=packaging_inputs.PLATFORM_WINDOWS,
            commit=commit,
            digest=digest,
        )
        (dest / metadata).write_text(
            json.dumps(sanitized, sort_keys=True, indent=2) + '\n',
            encoding='utf-8',
            newline='\n',
        )
        records[name] = dict(
            sha256=digest,
            matched_manifest=True,
            verified_source_commit=commit,
            source_changes=0,
            abi=abi,
        )
        staged_paths[component] = str((dest / name).resolve())
    probe = '''
import json, sys
from pathlib import Path
from tm1.cpp_interface import extensions

engine_native = Path('native/lib/windows-x64').resolve()
paths = json.loads(sys.argv[1])
actual = {}
for stage, path_str in paths.items():
    loaded = extensions.load(stage, path_str)
    if loaded.path.resolve().parent != engine_native:
        raise ValueError(f'Loaded {stage} outside staged engine: {loaded.path}')
    if loaded.published is None or loaded.published.get('source_changes') != []:
        raise ValueError(f'Missing or dirty staged sidecar for {stage}')
    if stage == 'geometry' and not callable(getattr(loaded.module, 'lattice_surface', None)):
        raise ValueError('Missing lattice_surface')
    if stage == 'solver' and not callable(getattr(loaded.module, 'adjoint_v2', None)):
        raise ValueError('Missing adjoint_v2')
    actual[stage] = loaded.module.INTERFACE_VERSION
extensions.require_phase_capability(paths['geometry'])
extensions.require_desktop_hx_capability(
    preparation_path=paths['preparation'],
    solver_path=paths['solver'],
    result_path=paths['result'],
)
if extensions.require_adjoint_capability(paths['solver']) != 2:
    raise ValueError('Expected adjoint interface 2')
print(json.dumps(actual))
'''
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith('TPMSHX_')}
    actual = subprocess.check_output(
        [engine / 'python/python.exe', '-I', '-B', '-c', probe, json.dumps(staged_paths)],
        cwd=engine,
        env=clean_env,
        text=True,
    )
    if json.loads(actual) != expected_abis:
        raise ValueError(f'Unexpected native interfaces: {actual}')
    return records


def _validated_crate_file(root: Path, candidate: Path, *, label: str) -> Path:
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        raise ValueError(f'Unsafe license path outside {root.name}: {label}') from None
    if not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
        raise ValueError(f'Unsafe license path outside {root.name}: {label}')
    cur = root
    for idx, part in enumerate(rel.parts):
        cur = cur / part
        info = cur.lstat()
        if (getattr(info, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(info.st_mode):
            raise ValueError(f'Unsafe reparse point in crate {root.name}: {label}')
        if idx < len(rel.parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'Non-directory component in crate {root.name}: {label}')
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Non-regular license file in crate {root.name}: {label}')
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f'Unsafe license path outside {root.name}: {label}')
    return resolved


def _crate_license_files(crate_dir: Path, license_file: str | None) -> tuple[list[Path], list[Path]]:
    root = crate_dir.resolve()
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    license_texts: list[Path] = []
    notices: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path, label: str) -> None:
        resolved = _validated_crate_file(root, path, label=label)
        if resolved in seen or not resolved.read_bytes().strip():
            return
        seen.add(resolved)
        if resolved.name.lower().startswith('notice'):
            notices.append(resolved)
        else:
            license_texts.append(resolved)

    if license_file:
        rel_spec = Path(license_file)
        if rel_spec.is_absolute() or any(part == '..' for part in rel_spec.parts):
            raise ValueError(f'Unsafe license_file path outside {root.name}: {license_file}')
        clean_parts = [part for part in rel_spec.parts if part not in ('', '.')]
        if not clean_parts:
            raise ValueError(f'Unsafe license_file path outside {root.name}: {license_file}')
        cur = root
        missing = False
        for idx, part in enumerate(clean_parts):
            cur = cur / part
            try:
                info = cur.lstat()
            except FileNotFoundError:
                missing = True
                break
            if (getattr(info, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(info.st_mode):
                raise ValueError(f'Unsafe reparse point in crate {root.name}: {license_file}')
            if idx < len(clean_parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'Non-directory component in crate {root.name}: {license_file}')
        if not missing:
            _add(cur, license_file)
    if not license_texts:
        for entry in sorted(root.iterdir()):
            low = entry.name.lower()
            info = entry.lstat()
            is_reparse = bool(getattr(info, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(info.st_mode)
            if low in {'licenses', 'licences'}:
                if is_reparse:
                    raise ValueError(f'Unsafe reparse directory in crate {root.name}: {entry.name}')
                if stat.S_ISDIR(info.st_mode):
                    for child in sorted(entry.rglob('*')):
                        cinfo = child.lstat()
                        if (getattr(cinfo, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(cinfo.st_mode):
                            raise ValueError(
                                f'Unsafe reparse point in crate {root.name}: {child.relative_to(root).as_posix()}'
                            )
                        if not stat.S_ISDIR(cinfo.st_mode):
                            _add(child, child.relative_to(root).as_posix())
                else:
                    _add(entry, entry.name)
            elif low.startswith(('license', 'licence', 'copying')):
                if is_reparse or not stat.S_ISDIR(info.st_mode):
                    _add(entry, entry.name)
    # Always collect non-empty NOTICE* files (root and inside licenses/ or licences/ subtrees)
    # alongside explicit, discovered, or supplemented license texts.
    # A NOTICE file (root or nested) never substitutes for a missing license text.
    for entry in sorted(root.iterdir()):
        low = entry.name.lower()
        info = entry.lstat()
        is_reparse = bool(getattr(info, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(info.st_mode)
        if low.startswith('notice'):
            if is_reparse or not stat.S_ISDIR(info.st_mode):
                _add(entry, entry.name)
        elif low in {'licenses', 'licences'}:
            if is_reparse:
                raise ValueError(f'Unsafe reparse directory in crate {root.name}: {entry.name}')
            if stat.S_ISDIR(info.st_mode):
                for child in sorted(entry.rglob('*')):
                    cinfo = child.lstat()
                    if (getattr(cinfo, 'st_file_attributes', 0) & reparse_flag) or stat.S_ISLNK(cinfo.st_mode):
                        raise ValueError(
                            f'Unsafe reparse point in crate {root.name}: {child.relative_to(root).as_posix()}'
                        )
                    if not stat.S_ISDIR(cinfo.st_mode) and child.name.lower().startswith('notice'):
                        _add(child, child.relative_to(root).as_posix())
    return license_texts, notices


def collect_rust_licenses(
    manifest_path: Path,
    cargo_lock_path: Path,
    packaging_dir: Path,
    *,
    cargo_exe: Path | None = None,
    cargo_home: Path | None = None,
) -> tuple[list[tuple[Path, str]], list[dict[str, object]]]:
    exe = cargo_exe or find_cargo()
    env = dict(os.environ)
    if cargo_home is not None:
        env['CARGO_HOME'] = str(cargo_home)
    else:
        env.setdefault('CARGO_HOME', str(TOOLS / 'cargo'))
    raw = subprocess.check_output(
        [
            str(exe),
            'metadata',
            '--manifest-path', str(manifest_path),
            '--locked',
            '--offline',
            '--format-version', '1',
            '--filter-platform', RUST_TARGET,
            '--features', 'portable',
        ],
        env=env,
        text=True,
    )
    meta = json.loads(raw)
    resolve = meta['resolve']
    root_id = resolve['root']
    nodes = {node['id']: node for node in resolve['nodes']}
    packages = {pkg['id']: pkg for pkg in meta['packages']}

    # Traverse normal (kind=None) and build dependencies; skip pure dev-only edges.
    dep_kinds_by_pkg: dict[str, set[str]] = {}
    queue = [root_id]
    visited = {root_id}
    while queue:
        current = queue.pop(0)
        for dep in nodes[current].get('deps', []):
            kinds = set()
            for dk in dep.get('dep_kinds', []):
                kind = dk.get('kind')
                if kind is None:
                    kinds.add('normal')
                elif kind == 'build':
                    kinds.add('build')
            if not kinds:
                continue
            pkg_id = dep['pkg']
            dep_kinds_by_pkg.setdefault(pkg_id, set()).update(kinds)
            if pkg_id not in visited:
                visited.add(pkg_id)
                queue.append(pkg_id)

    supplements = packaging_inputs.load_rust_license_supplements(packaging_dir, cargo_lock_path)
    used_supplements: set[tuple[str, str]] = set()
    archived_files: list[tuple[Path, str]] = []
    index_rows: list[dict[str, object]] = []

    external_ids = sorted(
        (pid for pid in dep_kinds_by_pkg if pid != root_id),
        key=lambda pid: (packages[pid]['name'], packages[pid]['version'], pid),
    )
    seen_slugs: dict[tuple[str, str], int] = {}
    for pid in external_ids:
        pkg = packages[pid]
        name, version = pkg['name'], pkg['version']
        count = seen_slugs.get((name, version), 0)
        seen_slugs[(name, version)] = count + 1
        slug = f'{name}-{version}' if count == 0 else f'{name}-{version}-{count}'
        crate_dir = Path(pkg['manifest_path']).resolve().parent
        license_texts, notices = _crate_license_files(crate_dir, pkg.get('license_file'))
        entry_archived: list[str] = []
        supplemented = False
        if license_texts:
            for src in (*license_texts, *notices):
                rel = src.relative_to(crate_dir).as_posix()
                dest = f'rust/{slug}/{rel}'
                archived_files.append((src, dest))
                entry_archived.append(dest)
        else:
            key = (name, version)
            if key not in supplements:
                raise FileNotFoundError(
                    f'Missing license file for Rust crate {name} {version} (no supplement in rust-licenses.json)'
                )
            supp = supplements[key]
            if pkg.get('source') and supp['source'] != pkg['source']:
                raise ValueError(
                    f'Rust license supplement source mismatch for {name} {version}: '
                    f'{supp["source"]!r} != {pkg["source"]!r}'
                )
            supp_path = supp['resolved_path']
            dest = f'rust/{slug}/{supp_path.name}'
            archived_files.append((supp_path, dest))
            entry_archived.append(dest)
            for src in notices:
                rel = src.relative_to(crate_dir).as_posix()
                n_dest = f'rust/{slug}/{rel}'
                archived_files.append((src, n_dest))
                entry_archived.append(n_dest)
            used_supplements.add(key)
            supplemented = True
        index_rows.append({
            'name': name,
            'version': version,
            'license': pkg.get('license'),
            'dep_kinds': sorted(dep_kinds_by_pkg[pid]),
            'supplemented': supplemented,
            'files': entry_archived,
        })

    unused = set(supplements) - used_supplements
    if unused:
        raise ValueError(f'Unused or stale entries in rust-licenses.json: {sorted(unused)}')
    return archived_files, index_rows


def stage_runtime_licenses(kit, archive):
    runtime = kit / 'engine/python'
    for info in sorted(runtime.glob('*.dist-info')):
        for path in sorted(license_files(info)):
            archive.write(path, f'python/{path.relative_to(runtime).as_posix()}')
    rust_files, rust_index = collect_rust_licenses(
        DESKTOP / 'src-tauri/Cargo.toml',
        DESKTOP / 'src-tauri/Cargo.lock',
        PACKAGING,
    )
    for src, arcname in rust_files:
        archive.write(src, arcname)
    archive.writestr(
        'rust/INDEX.json',
        json.dumps(
            {'format': 'tm1.rust-license-index/1', 'target': RUST_TARGET, 'packages': rust_index},
            indent=2,
            sort_keys=True,
        ) + '\n',
    )


def stage_notices(kit):
    place(DESKTOP / 'THIRD_PARTY_NOTICES.md', kit / 'THIRD_PARTY_NOTICES.md')
    manifest = ROOT / 'engineering/native_build/notice-files.tsv'
    with zipfile.ZipFile(
        kit / 'third-party-licenses.zip', 'x', zipfile.ZIP_DEFLATED, strict_timestamps=False
    ) as archive:
        for entry in manifest.read_text(encoding='utf-8').splitlines():
            source, _ = entry.split('\t')
            archive.write(ROOT / source, source)
        stage_runtime_licenses(kit, archive)
        modules = DESKTOP / 'node_modules'
        dependencies = json.loads((DESKTOP / 'package.json').read_text(encoding='utf-8'))['dependencies']
        packages = {name: modules / name for name in dependencies}
        packages['scheduler'] = packages['react-dom'].resolve().parent / 'scheduler'
        for package, directory in packages.items():
            licenses = sorted(directory.glob('LICENSE*'))
            if not licenses:
                raise FileNotFoundError(f'Missing license for {package}')
            for path in licenses:
                archive.write(path, f'web/{package}/{path.name}')


def stage_ntop_resources(engine):
    apps = engine / 'src/tm1/applications'
    names = {'__init__.py', 'bridge.py', 'probes.py', 'build.py', 'exe_trust.py', 'policy.json'}
    if {p.name for p in (apps / 'ntop').iterdir()} != names:
        raise ValueError('Unexpected notebook payload')
    members = [apps / 'ntop' / name for name in sorted(names)] + [apps / 'worker/study_v1.json']
    hashes = {}
    for path in members:
        rel = path.relative_to(engine)
        hashes[rel.as_posix()] = sha(path)
        if hashes[rel.as_posix()] != sha(ROOT / rel):
            raise ValueError('Staged resource differs from source')
    policy = (apps / 'ntop/policy.json').read_text(encoding='utf-8')
    if re.search(r'(?i)https?://|\.ts\.net|(?:\d{1,3}\.){3}\d{1,3}|token|bearer|endpoint|[a-z]:\\', policy):
        raise ValueError('Do not ship credentials, endpoints or local paths')
    for path in (engine / 'src').rglob('*'):
        if (path.suffix.lower() in {'.ntop', '.token'} or path.name.lower() in
                {'ntop_remote.py', 'ntop_audit.py', 'generate_ntop_remote.py', 'token.json', 'token.txt'}
                or 'engineering' in path.relative_to(engine).parts):
            raise ValueError('Unexpected workstation file')
    (engine / 'ntop-hashes.json').write_text(json.dumps(hashes, sort_keys=True, indent=2) + '\n', encoding='utf-8')


def stage(*, stage_only=False):
    tag = os.environ.get('TM1_DESKTOP_TAG', 'local')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', tag):
        raise ValueError('Invalid kit tag')
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    if revision != os.environ.get('TM1_SOURCE_REVISION'):
        raise ValueError('Set TM1_SOURCE_REVISION to the expected full Worker commit ID')
    subprocess.run(
        [
            'git', 'diff', '--quiet', revision, '--',
            'src/tm1', 'main.py', 'examples/cases', 'LICENSE',
            'engineering/requirements/base.txt', 'engineering/requirements/bo-windows.txt',
        ],
        cwd=ROOT,
        check=True,
    )
    desktop_repo = DESKTOP.parent
    subprocess.run(
        [
            'git', 'diff', '--quiet', 'HEAD', '--',
            'desktop/packaging', 'desktop/src-tauri/Cargo.toml', 'desktop/src-tauri/Cargo.lock',
        ],
        cwd=desktop_repo,
        check=True,
    )
    nsis = None if stage_only else find_nsis()
    output = OUTPUT / tag
    # Offline tests can create the isolated lab before the first staging run.
    if not (stage_only and output.is_dir() and not output.is_junction() and not output.is_symlink()
            and list(output.iterdir()) == [output / 'sandbox'] and (output / 'sandbox').is_dir()):
        output.mkdir(parents=True, exist_ok=False)
    kit = output / 'stage'
    engine = kit / 'engine'
    stage_python(engine / 'python')
    tracked = subprocess.check_output(['git', 'ls-files', '-z', 'src/tm1'], cwd=ROOT, encoding='utf-8')
    for name in tracked.split('\0'):
        if '/gui/' not in name and name.endswith(('.py', '.csv', '.json')):
            place(ROOT / name, engine / name)
    for name in ('main.py', 'examples/cases/air_2d.json', 'examples/cases/air_3d.json'):
        place(ROOT / name, engine / name)
    (kit / 'engine-commit.txt').write_text(revision + '\n')
    for name in ('postprocess/lattice_mesh.py', 'applications/worker/surface_mesh.py'):
        if not (engine / 'src/tm1' / name).is_file():
            raise FileNotFoundError(name)
    stage_ntop_resources(engine)
    place(ROOT / 'LICENSE', kit / 'LICENSE.txt')
    records = stage_native(engine)
    place(DESKTOP / 'src-tauri/target/release/tm1-next.exe', kit / 'TM1.exe')
    (kit / 'native-hashes.json').write_text(json.dumps(records, indent=2))
    (kit / 'LOCAL-TEST-ONLY.txt').write_text(
        'Local workflow test only. Do not redistribute.\n'
        'Do not use the results for engineering decisions.\n'
        'Requires Windows x64 with WebView2. See engine/python-packages.json for local optimization dependencies.\n')
    print('Worker:', revision, 'Native:', records, flush=True)
    stage_notices(kit)
    if stage_only:
        print('Run:', kit / 'TM1.exe', flush=True)
        return
    subprocess.run([nsis, '/V3', '/INPUTCHARSET', 'UTF8', f'/DOUTPUT={output}', f'/DTAG={tag}',
                    DESKTOP / 'packaging/kit.nsi'], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage-only', action='store_true', help='Create the runnable folder without NSIS.')
    stage(stage_only=parser.parse_args().stage_only)
