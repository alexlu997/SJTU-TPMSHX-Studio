"""Build a local Windows kit from clean sources and verified native images."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

DESKTOP = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get('TM1_ROOT', DESKTOP.parent)).resolve()
TOOLS = Path(os.environ.get('TM1_DESKTOP_TOOLS_DIR', DESKTOP / 'tools')).resolve()
OUTPUT = Path(os.environ.get('TM1_DESKTOP_OUT', DESKTOP / 'tmp/kits')).resolve()
NATIVE = Path('native/lib/windows-x64')
PUBLISHED = Path(os.environ.get('TM1_NATIVE_DIR', ROOT / NATIVE))
PYTHON_SHA256 = '76f238f606250c87c6beac75dccd35ee99070a13490555936abb6cb64ecce3d0'

# Pin the published builds independently of the checkout that supplies the Worker.
BASE_NATIVE = 'db7d30eebb6c19903cc8ba8f190cfac9370ff010'
GEOMETRY_NATIVE = '2220d265f30bcfc31daa2f760ba2b8fc4cf0e93c'
BUILDS = {
    'geometry': (GEOMETRY_NATIVE, 5),
    'preparation': (BASE_NATIVE, 5),
    'solver': (BASE_NATIVE, 3),
    'result': (BASE_NATIVE, 3),
}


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


# Pin the distribution, its import roots and its wheel metadata. Do not copy site-packages.
BASE_WHEELS = {
    'numpy': ('2.5.4', 'numpy numpy.libs'),
    'scipy': ('1.18.1', 'scipy scipy.libs'),
    'h5py': ('3.16.0', 'h5py'),
    'pyyaml': ('6.0.3', 'yaml _yaml'),
}
BO_WHEELS = {
    'torch': ('2.14.1+cpu', 'torch functorch torchgen'),
    'gpytorch': ('1.15.2', 'gpytorch'),
    'botorch': ('0.18.1', 'botorch botorch_community'),
    'linear_operator': ('0.6.1', 'linear_operator'),
    'fsspec': ('2026.9.0', 'fsspec'),
    'jinja2': ('3.1.6', 'jinja2'),
    'markupsafe': ('3.0.4', 'markupsafe'),
    'networkx': ('3.7', 'networkx'),
    'sympy': ('1.14.0', 'sympy'),
    'mpmath': ('1.3.0', 'mpmath'),
    'setuptools': ('84.0.0', 'setuptools _distutils_hack'),
    'typing_extensions': ('4.16.0', 'typing_extensions.py'),
    'filelock': ('4.0.12', 'filelock'),
    'scikit_learn': ('1.9.1', 'sklearn'),
    'threadpoolctl': ('3.7.0', 'threadpoolctl.py'),
    'narwhals': ('2.26.0', 'narwhals'),
    'joblib': ('1.6.0', 'joblib'),
    'cloudpickle': ('3.1.2', 'cloudpickle'),
    'ninja': ('1.13.2', 'ninja'),
    'multipledispatch': ('1.0.0', 'multipledispatch'),
    'pyre_extensions': ('0.0.32', 'pyre_extensions'),
    'typing_inspect': ('0.9.0', 'typing_inspect.py'),
    'mypy_extensions': ('1.1.0', 'mypy_extensions.py'),
    'packaging': ('26.3', 'packaging'),
}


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
    versions = stage_wheels(site, python, BASE_WHEELS)
    bo_site = Path(os.environ.get('TM1_BO_SITE_PACKAGES', site)).resolve(strict=True)
    if 'TM1_BO_SITE_PACKAGES' in os.environ or (bo_site / 'torch').exists():
        versions.update(stage_wheels(bo_site, python, BO_WHEELS))
    (python.parent / 'python-packages.json').write_text(
        json.dumps(versions, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    crt = find_crt()
    for dll in ('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll'):
        place(crt / dll, python / dll)
    hashes = {p.relative_to(python).as_posix(): sha(p) for p in sorted(python.rglob('*')) if p.is_file()}
    (python.parent / 'wheel-hashes.json').write_text(
        json.dumps(hashes, sort_keys=True, indent=2) + '\n', encoding='utf-8')


def stage_native(engine):
    records = {}
    for component, (commit, abi) in BUILDS.items():
        name = f'_tm1_{component}.pyd'
        metadata = 'build.json' if component == 'solver' else f'{component}-build.json'
        dest = engine / NATIVE
        place(PUBLISHED / metadata, dest / metadata)
        place(PUBLISHED / name, dest / name)
        record = json.loads((dest / metadata).read_text(encoding='utf-8'))
        digest = sha(dest / name)
        if (record['component'] != component or record['platform'] != 'windows-x64'
                or record['source_commit'] != commit or record['source_changes'] != []
                or record['sha256'] != digest):
            raise ValueError(f'Unexpected native image: {name}')
        records[name] = dict(sha256=digest, matched_manifest=True, verified_source_commit=commit,
                             source_changes=0, abi=abi)
    probe = '''
import importlib, json, sys
sys.path.insert(0, 'native/lib/windows-x64')
modules = {name: importlib.import_module('_tm1_' + name) for name in sys.argv[1:]}
geom = modules['geometry']
if not callable(geom.lattice_surface):
    raise ValueError('Missing lattice_surface')
if getattr(geom, 'PHASE_INTERFACE_VERSION', None) != 3:
    raise ValueError(f'Unexpected PHASE_INTERFACE_VERSION: {getattr(geom, "PHASE_INTERFACE_VERSION", None)!r}')
for sym in ('phase_sample', 'phase_surface', 'lattice_cover', 'PhaseCancel', 'Connectivity', 'xy_coefficients', 'tensor_knots', 'axis_coefficients'):
    if not callable(getattr(geom, sym, None)):
        raise ValueError(f'Missing geometry symbol {sym}')
for stage in ('preparation', 'solver', 'result'):
    if getattr(modules[stage], 'A1_INTERFACE_VERSION', None) != 1:
        raise ValueError(f'Unexpected {stage} A1_INTERFACE_VERSION: {getattr(modules[stage], "A1_INTERFACE_VERSION", None)!r}')
print(json.dumps({key: module.INTERFACE_VERSION for key, module in modules.items()}))
'''
    actual = subprocess.check_output([engine / 'python/python.exe', '-B', '-c', probe, *BUILDS],
                                     cwd=engine, text=True)
    if json.loads(actual) != {key: abi for key, (_, abi) in BUILDS.items()}:
        raise ValueError(f'Unexpected native interfaces: {actual}')
    return records


def stage_runtime_licenses(kit, archive):
    runtime = kit / 'engine/python'
    for info in sorted(runtime.glob('*.dist-info')):
        for path in sorted(license_files(info)):
            archive.write(path, f'python/{path.relative_to(runtime).as_posix()}')
    registry = Path(os.environ.get('CARGO_HOME', TOOLS / 'cargo')) / 'registry/src'
    for crate in ('sha2-0.11.3', 'windows-0.62.2'):
        paths = sorted(registry.glob(f'*/{crate}/licen*', case_sensitive=False))
        if not paths:
            raise FileNotFoundError(f'Missing license for {crate}')
        for path in paths:
            archive.write(path, f'rust/{crate}/{path.name}')


def stage_notices(kit):
    place(DESKTOP / 'THIRD_PARTY_NOTICES.md', kit / 'THIRD_PARTY_NOTICES.md')
    manifest = ROOT / 'engineering/native_build/notice-files.tsv'
    with zipfile.ZipFile(kit / 'third-party-licenses.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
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
    subprocess.run(['git', 'diff', '--quiet', revision, '--', 'src/tm1', 'main.py', 'examples/cases', 'LICENSE'],
                   cwd=ROOT, check=True)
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
