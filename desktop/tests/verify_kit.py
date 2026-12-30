"""Install and check the desktop kit in a new local sandbox with a restricted PATH."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from time import perf_counter
import sys

from workspace_lab import Lab

HERE = Path(__file__).resolve().parent
PACKAGING = HERE.parent / 'packaging'
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))
import packaging_inputs  # noqa: E402
REPO_ROOT = Path(os.environ.get('TM1_ROOT', HERE.parents[1])).resolve()
TAG = os.environ.get('TM1_DESKTOP_TAG', 'local')
OUTPUT = Path(os.environ.get('TM1_DESKTOP_OUT', HERE.parent / 'tmp/kits')).resolve() / TAG
SETUP = OUTPUT / f'TM1-Next-{TAG}-x64.exe'
SOURCE = OUTPUT / 'stage'
REPORTS = OUTPUT / 'reports'


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def inventory(root):
    return {p.relative_to(root): sha(p) for p in root.rglob('*') if p.is_file()}


def copy_stage(label):
    dest = Lab.create(OUTPUT, label).app
    shutil.copytree(SOURCE, dest)
    source = inventory(SOURCE)
    assert inventory(dest) == source
    print('Copied', len(source), 'files to', dest, flush=True)
    return dest


def verify_ntop_resources(dest, env):
    engine = dest / 'engine'
    hashes = json.loads((engine / 'ntop-hashes.json').read_text(encoding='utf-8'))
    prefix = 'src/tm1/applications/'
    names = {'__init__.py', 'bridge.py', 'probes.py', 'build.py', 'exe_trust.py', 'policy.json'}
    assert set(hashes) == {prefix + 'ntop/' + name for name in names} | {prefix + 'worker/study_v1.json'}
    assert all(sha(engine / name) == digest for name, digest in hashes.items())
    for path in dest.rglob('*'):
        assert path.suffix.lower() not in {'.ntop', '.token'}, path
        assert path.name.lower() not in {'ntop_remote.py', 'ntop_audit.py', 'generate_ntop_remote.py',
                                         'token.json', 'token.txt'}, path
        assert 'engineering' not in path.relative_to(dest).parts, path
    probe = """
import json, re, sys
from pathlib import Path
from tm1.applications.ntop import bridge, build, probes
policy = build.load_policy()
assert len(policy['templates']) == 4 and policy['format'] == 'tm1.ntop-policy/1'
assert not re.search(r'(?i)https?://|[.]ts[.]net|(?:[0-9]{1,3}[.]){3}[0-9]{1,3}|token|bearer|endpoint', json.dumps(policy))
assert Path(bridge.__file__).resolve().is_relative_to(Path('engine/src').resolve())
assert not any(k in sys.modules for k in ('scipy', 'torch', 'tm1.applications.worker'))
assert bridge.PROTOCOL_VERSION == 'tm1.ntop-remote/1' and probes.MAX_PHASE == 0.01
values = [{'val': n, 'isFinite': True, 'units': {}} for n in (2, 3, 3)]
data = [{'name': 'Volumes_mm3', 'type': 'list<real>', 'value': {'dim': {}, 'version': [1,0,0], 'value': values}}]
assert bridge.validate_volumes(data, strict=True, stage='phase_ntop', domain_mm=[2,2,2])['closure_rel'] == 0
"""
    subprocess.run([engine / 'python/python.exe', '-I', '-B', '-c', probe], cwd=dest, env=env,
                   check=True, timeout=60)


def main():
    from test_engine import DIGESTS, HX, check_webview, reference_hx_v1, _shanghai_config

    parser = argparse.ArgumentParser()
    parser.add_argument('--stage-only', action='store_true')
    portable = parser.parse_args().stage_only
    dest = copy_stage('免安装 验收') if portable else Lab.create(OUTPUT, '本机测试').app
    lab = Lab(dest)
    env = lab.env
    if not portable:
        print('Install:', dest, flush=True)
        subprocess.run(f'"{SETUP}" /S /D={dest}', cwd=HERE, env=env, check=True, timeout=90)
    source = inventory(SOURCE)
    assert source and inventory(dest) == source
    for member in source:
        parts = member.parts
        if parts[:2] == ('engine', 'python'):
            assert not parts[2].lower().startswith(('coolprop', 'pyvista', 'vtk', 'pandas')), member
        else:
            assert not any(p.lower().startswith('native-deps') or p in {'pack.py', 'tables', 'runs', 'webview'}
                           for p in parts), member
        assert '__pycache__' not in parts, member
    verify_ntop_resources(dest, env)
    deps = json.loads((dest / 'engine/python-packages.json').read_text(encoding='utf-8'))
    expected_wheels = packaging_inputs.resolve_wheel_specs(REPO_ROOT, include_bo='torch' in deps)
    assert deps == {name: ver for name, (ver, _) in expected_wheels.items()}
    expected_pins = packaging_inputs.load_native_pins(PACKAGING / 'native-pins.json')
    expected_abis, _, _ = packaging_inputs.read_expected_abis_ast(REPO_ROOT / 'src/tm1/cpp_interface/extensions.py')
    native_hashes = json.loads((dest / 'native-hashes.json').read_text(encoding='utf-8'))
    for comp, expected_commit in expected_pins.items():
        lib_name = f'_tm1_{comp}.pyd'
        meta_name = 'build.json' if comp == 'solver' else f'{comp}-build.json'
        lib_path = dest / 'engine/native/lib/windows-x64' / lib_name
        meta_path = dest / 'engine/native/lib/windows-x64' / meta_name
        actual_sha = sha(lib_path)
        sidecar = packaging_inputs.load_strict_json_object(meta_path)
        packaging_inputs.validate_sanitized_build_record(
            sidecar, component=comp, platform=packaging_inputs.PLATFORM_WINDOWS, digest=actual_sha, commit=expected_commit
        )
        assert native_hashes[lib_name] == {
            'sha256': actual_sha,
            'matched_manifest': True,
            'verified_source_commit': expected_commit,
            'source_changes': 0,
            'abi': expected_abis[comp],
        }
    hashes = json.loads((dest / 'engine/wheel-hashes.json').read_text(encoding='utf-8'))
    assert {p.relative_to('engine/python').as_posix(): digest for p, digest in source.items()
            if p.is_relative_to('engine/python')} == hashes
    if 'torch' in deps:
        assert deps['torch'].endswith('+cpu') and {'botorch', 'gpytorch', 'linear_operator'} <= deps.keys()
    print('All installed files match the stage:', len(source), flush=True)
    exe = lab.command[0]
    start = perf_counter()
    check = subprocess.run([*lab.command, '--self-check'], cwd=dest, env=env, timeout=300)
    elapsed = perf_counter() - start
    report = json.loads((lab.v1 / 'self-check.json').read_text(encoding='utf-8'))
    print('WebView:', report.get('error', 'PASS'), 'exit:', check.returncode, 'elapsed:', elapsed, flush=True)
    lab.check(report)
    assert inventory(dest) == source
    assert report['passed'] and check.returncode == 0
    assert len(list((lab.v1 / 'runs').glob('*/run-*/results.h5'))) == 5
    assert not any((lab.v1 / 'exchange').iterdir())
    fixed = [dict(config=config.to_dict(), digest=digest) for i in (5, 6) for config, digest in (
        (_shanghai_config(is_3d=i == 6), DIGESTS[i]), (reference_hx_v1(i), HX[i]['field_sha256']))]
    audit = subprocess.check_output([dest / 'engine/python/python.exe', '-I', '-B', '-c',
                                     (HERE / 'check_embedded.py').read_text(encoding='utf-8'), lab.v1],
                                    cwd=dest, env=env, text=True, input=json.dumps(fixed), timeout=300)
    embedded = json.loads(audit)
    assert embedded['fixed'] == [f['digest'] for f in fixed]
    assert embedded['resources_sha256'] == HX[0]['resources_sha256']
    assert all(c['wire']['nuOnlyApplicability'] is False and
               c['wire']['calibration_evidence']['resources_sha256'] == embedded['resources_sha256']
               for c in report['cases'])
    print('Embedded checks:', embedded, flush=True)
    rows, meshes = check_webview(lab.v1)
    assert len(rows) == 5 and len(meshes) == 27
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / 'comparison.json').write_text(json.dumps(dict(rows=rows, meshes=meshes), indent=2), encoding='utf-8')
    print('History: Air 2D and 3D reloaded with new handles, identical fields, metrics, grids and pixels. Draft retained.')
    print('Mesh wire hashes matched:', len(meshes), 'bytes:', sum(meshes))
    print('Local recolor hashes and probes matched: Air, Shanghai and Air Diamond 3D; no mesh requests or rebuilds.')
    (REPORTS / 'embedded.json').write_text(json.dumps(embedded, indent=2) + '\n')
    (REPORTS / 'inventory.json').write_text(json.dumps({k.as_posix(): v for k, v in source.items()},
                                                          sort_keys=True, indent=2) + '\n')
    lines = [f'# TM1 Next {TAG} — local Windows x64 verification', '',
             'Local workflow verification only. Do not redistribute or use these results for design decisions.', '',
             '## Installed artifacts', '']
    for path in ([exe] if portable else [SETUP, exe]):
        line = f'`{path}` — {path.stat().st_size:,} bytes — SHA-256 `{sha(path)}`'
        lines.append('- ' + line)
        print(line)
    commit = (dest / 'engine-commit.txt').read_text().strip()
    lines.extend(['', f'Worker `{commit}`. All {len(source)} installed files matched `stage` before launch.',
                  'The child environment used only Windows System32 on PATH, without PYTHONPATH or library overrides.',
                  'See `inventory.json` for SHA-256 of every staged file.', '', '### Published libraries', ''])
    for name, info in json.loads((dest / 'native-hashes.json').read_text()).items():
        lines.append(f"- `{name}`: `{info['verified_source_commit']}`, ABI {info['abi']}, "
                     f"source changes {info['source_changes']}, SHA-256 `{info['sha256']}`")
    lines.extend(['', f"Geometry ABI {embedded['geometry_abi']}. Embedded distributions: " + ', '.join(embedded['packages']) + '.',
                  'No import spec or staged package for ' + ', '.join(embedded['absent']) + '.',
                  'The embedded interpreter imports SciPy. See engine/python-packages.json for the CPU optimizer dependencies.',
                  'No preset property tables. All session table folders and the exchange directory were empty after exit.',
                  '', '## Checks', '',
                  f'Hidden WebView2 self-check: {elapsed:.2f} s. Raw data: `{lab.v1 / "self-check.json"}`.',
                  'The installed self-check ran real solves. Separate direct API calls on the host at each recorded thread limit verified every',
                  'saved field, design array, grid entry, run status, metric and design qualification, and the exact field bytes.', '',
                  '| Case | Fields + design arrays | Metrics | Converged | Design | Field SHA-256 |',
                  '|---|---:|---:|---|---|---|'])
    labels = ['Air 2D', 'Air 3D', 'Shanghai 2D', 'Shanghai 3D', 'Air Diamond 3D']
    for label, row in zip(labels, rows, strict=True):
        lines.append(f"| {label} | {row['fields']} + {row['design_fields']} | {row['metrics']} | "
                     f"{row['converged']} | {row['qualification']} | `{row['digest']}` |")
    transfers = report['transfers']
    lines.extend(['', 'The desktop uses desktop_hx_v1. All five runs retain the full solver decision and solved evidence.', '',
                  'The embedded CPU ran both fixed Shanghai grids under both policies with one thread.',
                  'See embedded.json for the four field digests and the calibration resource digest.', '',
                  '## Session history', '',
                  'After five solves, the WebView edited the Diamond draft and reopened Air 2D and Air 3D.',
                  'Both field exports had fresh handles and identical SHA-256, metrics, qualification and grid data.',
                  'All three 2D plots, the 3D exterior and the Ts and Ta lattice frames matched the first view.',
                  'The draft retained all numeric inputs and its topology. No extra solve ran.', '',
                  '## 3D rendering and transport', '',
                  f"All {len(meshes)} consumed mesh blocks ({sum(meshes):,} bytes) matched direct geometry and HDF5-based scalar SHA-256 digests.",
                  f"Of {transfers['opened']} nonempty mesh handles, {transfers['discarded']} late reply was deliberately superseded and discarded; "
                  'none remained outstanding. Each read or discard required a positive release acknowledgement.',
                  'Both 2D presets refused a 3D lattice. Setup tested Gyroid and Diamond plus S/A/B changes. Fixed isometric',
                  'same-frame readPixels verified nonblank surfaces and differences between modes, phases and fields.',
                  'The table shows occupied pixels and framebuffer checksums, not portable golden image hashes.', '',
                  '| Case | Exterior | S/Ts | S/Ta | B/Ta | Y cut | X cut | Z cut |', '|---|---|---|---|---|---|---|---|'])
    for i in (1, 3, 4):
        scene = report[report['cases'][i]['label'] + ' scene']
        shots = [scene[key] for key in ('shell', 'solid', 'recolored', 'b')]
        shots.extend(cut['half'] for cut in scene['clip']['cuts'])
        data = [f"{shot['occupied']} / {shot['hash']:08x}" for shot in shots]
        lines.append('| ' + labels[i] + ' | ' + ' | '.join(data) + ' |')
    lines.extend(['', 'All fifteen ray picks matched the saved HDF5 cell indices and three original float64 temperatures.',
                  'All twelve lattice picks matched the hit triangle, position and barycentric interpolation.',
                  'Each Y cut exposed the nearest retained back face. The X cut removed all hits on the same ray.',
                  'Each axis changed the framebuffer and restored its checksum without new mesh requests or builds.',
                  'Ts to Ta to Ts to Ta used no extra mesh requests or geometry builds. The wire digest stayed fixed.',
                  'The displayed float32 vertex digests matched Python sampling and the next independent Ta mesh export.',
                  'Three.js reported zero live geometries and textures after each 3D view closed. The shared renderer remained available.', '',
                  '## Embedded cache and quota probes', '',
                  f"Air Gyroid S medium, {embedded['geometry_bytes']:,} geometry bytes: cold {embedded['cold_ms']:.3f} ms, "
                  f"hot {embedded['hot_ms']:.3f} ms. One local sample per path, excluding publication, IPC and rendering.",
                  'The hot lookup returned the same object. A separate saved-result Ts to Ta switch added one miss and one hit.',
                  'Verified busy quota, oversize rejection, empty phase without a file, repeat release and cache clearing.',
                  'These checks use the installed Python runtime (`embedded.json`).', '',
                  'These are same-machine integration checks, not independent physical validation, a clean OS test, or a release audit.'])
    (REPORTS / 'verification.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
