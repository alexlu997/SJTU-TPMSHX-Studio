"""Run with the installed interpreter in the sandbox root, without developer imports."""
import hashlib
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from time import perf_counter

import numpy as np

from tm1.applications.optimization.ntop_mapping import field as control_field
from tm1.compute import compute
from tm1.data_types.compute_config import ComputeConfig
from tm1.file_io.config_io import load_config
from tm1.physical_models.tpms_phase import from_control_field
from tm1.preprocess.desktop_hx import desktop_config, resources_sha256
from tm1.run_control.module_ports import RunControl
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.field_exchange import FieldExchange
from tm1.applications.worker.surface_mesh import (
    GeometryCache, _extract_cached, export_lattice_mesh, export_surface_mesh,
)
from tm1.cpp_interface import extensions
from tm1.file_io.metrics_io import load_metrics


root = Path.cwd().resolve()
v1 = Path(sys.argv[1]).resolve()
assert v1 == root.parent / 'data/v1' and root.name == 'app'
probe = '''
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('CREATE TABLE checks (value INTEGER)')
with conn:
    conn.execute('INSERT INTO checks VALUES (1)')
conn.execute('INSERT INTO checks VALUES (2)')
conn.rollback()
conn.close()
conn = sqlite3.connect(sys.argv[1])
assert conn.execute('SELECT * FROM checks').fetchall() == [(1,)]
conn.close()
print(sqlite3.sqlite_version)
'''
sqlite = subprocess.check_output([sys.executable, '-I', '-B', '-c', probe, v1 / 'tmp/sqlite-probe.db'],
                                 text=True, timeout=15).strip()
assert Path(sys.executable).resolve().is_relative_to(root)
assert all(Path(p).resolve().is_relative_to(root) for p in sys.path), sys.path
absent = ['pyvista', 'vtk', 'vtkmodules', 'CoolProp', 'pandas']
assert all(importlib.util.find_spec(name) is None for name in absent)
expected = json.loads((root / 'engine/python-packages.json').read_text(encoding='utf-8'))
assert {d.name.lower().replace('-', '_'): d.version for d in importlib.metadata.distributions()} == expected
for package in ('scipy.optimize', 'scipy.interpolate', 'h5py', 'numpy', 'yaml'):
    importlib.import_module(package)
if 'torch' in expected:
    assert importlib.import_module('torch').version.cuda is None
    for package in ('gpytorch', 'linear_operator', 'botorch.acquisition.multi_objective.logei', 'botorch.acquisition.logei'):
        importlib.import_module(package)
else:
    assert all(importlib.util.find_spec(pkg) is None for pkg in ('torch', 'botorch', 'gpytorch'))
packages = sorted(f'{d.name}=={d.version}' for d in importlib.metadata.distributions())
native_dir = root / 'engine/native/lib/windows-x64'
native_hashes = json.loads((root / 'native-hashes.json').read_text(encoding='utf-8'))
sidecar_keys = {'component', 'platform', 'source_commit', 'source_changes', 'sha256'}
for stage, expected_abi in extensions._VERSIONS.items():
    lib_name = f'_tm1_{stage}.pyd'
    meta_name = 'build.json' if stage == 'solver' else f'{stage}-build.json'
    loaded = extensions.load(stage)
    assert loaded.path.resolve() == (native_dir / lib_name).resolve()
    assert loaded.module.INTERFACE_VERSION == expected_abi
    if stage == 'geometry':
        assert callable(getattr(loaded.module, 'lattice_surface', None))
    if stage == 'solver':
        assert callable(getattr(loaded.module, 'adjoint_v2', None))
    sidecar = json.loads((native_dir / meta_name).read_text(encoding='utf-8'))
    assert set(sidecar.keys()) == sidecar_keys, (stage, sidecar.keys())
    assert sidecar['component'] == stage and sidecar['platform'] == 'windows-x64'
    assert sidecar['source_changes'] == [] and sidecar['sha256'] == loaded.sha256
    assert loaded.published == sidecar
    recorded = native_hashes[lib_name]
    assert recorded['sha256'] == loaded.sha256 and recorded['abi'] == expected_abi
    assert recorded['verified_source_commit'] == sidecar['source_commit'] and recorded['source_changes'] == 0
extensions.require_phase_capability()
extensions.require_desktop_hx_capability()
adjoint_abi = extensions.require_adjoint_capability()
assert adjoint_abi == 2
mcp_ws = root.parent / 'mcp-embedded-smoke'
mcp_ws.mkdir(parents=True, exist_ok=True)
mcp_req = '\n'.join([
    json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-11-25', 'clientInfo': {'name': 'verify_kit', 'version': '1'}, 'capabilities': {},
    }}),
    json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
    json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}}),
    json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'tm1_capabilities', 'arguments': {}}}),
]) + '\n'
try:
    mcp_proc = subprocess.run(
        [sys.executable, '-I', '-B', '-m', 'tm1.mcp', '--workspace', str(mcp_ws)],
        input=mcp_req,
        text=True,
        encoding='utf-8',
        capture_output=True,
        cwd=root,
        timeout=60,
    )
    assert mcp_proc.returncode == 0, mcp_proc.stderr
    mcp_lines = [json.loads(line) for line in mcp_proc.stdout.splitlines() if line.strip()]
    assert [m['id'] for m in mcp_lines] == [1, 2, 3]
    assert mcp_lines[0]['result']['protocolVersion'] == '2025-11-25'
    mcp_tools = [t['name'] for t in mcp_lines[1]['result']['tools']]
    assert len(mcp_tools) == 14 and 'tm1_capabilities' in mcp_tools
    mcp_caps = mcp_lines[2]['result']['structuredContent']['data']
    assert mcp_caps['bo'] is ('torch' in expected) and mcp_caps['ntop_mode'] == 'none'
finally:
    shutil.rmtree(mcp_ws, ignore_errors=True)
abi = extensions.load('geometry').module.INTERFACE_VERSION
fixed = []
for item in json.load(sys.stdin):
    control = RunControl(cpu_threads=1, native_table_directory=str(v1 / 'tmp'))
    _, result, _ = compute(ComputeConfig.from_dict(item['config']), case_id='reference', control=control)
    arrays = [result.grid[axis + '_edges'] for axis in result.grid['axis_order']]
    arrays.extend(result.fields[k] for k in ('Ta', 'Tb', 'Ts'))
    digest = hashlib.sha256(b''.join(np.asarray(a, dtype='<f8').tobytes(order='C') for a in arrays)).hexdigest()
    assert result.metadata['runtime_resources']['cpu_thread_limit'] == 1 and digest == item['digest']
    fixed.append(digest)
legacy = load_config(Path('engine/examples/cases/air_3d.json'))
cfg = desktop_config(legacy).to_dict()
controls = control_field(cfg)
plan = from_control_field(controls, depth_mm=30 if controls.ctrl_z is None else None, delta=0.)
cache = GeometryCache()
params = dict(topology='Gyroid', domain_m=(.06, .03, .03), L_mm=7., t_mm=.6, delta=0., phase='S', detail='medium',
              phase_plan=plan)
start = perf_counter()
cold = _extract_cached(cache, **params)
mid = perf_counter()
hot = _extract_cached(cache, **params)
end = perf_counter()
assert cold is hot and cache.hits == cache.misses == 1
assert cache.size_bytes == cold.nbytes and cache.size_bytes > 0
cache.clear()
assert cache.size_bytes == 0
exchange = FieldExchange(v1 / 'exchange', cap_bytes=cold.nbytes)
try:
    desc = export_lattice_mesh(exchange, cache, config=cfg, phase='S', hx=True)
    assert desc['phase_plan_sha256'] == plan.phase_plan_sha256 and desc['wall_rule'] == 'normal_offset_v2'
    assert desc['byte_length'] == cold.nbytes
    huge = dict(cfg, geometry=dict(cfg['geometry'], L_dom_m=10.0))
    for case, code in [(cfg, 'block.busy'), (huge, 'mesh.too_large')]:
        try:
            export_lattice_mesh(exchange, cache, config=case, phase='S', hx=True)
        except ProtocolError as exc:
            assert exc.data['code'] == code, exc.data
        else:
            raise AssertionError(code)
    assert exchange._reserved_bytes == cold.nbytes
    assert exchange.release(desc['resource_id']) == {'released': True}
    assert exchange.release(desc['resource_id']) == {'released': False}
    empty = legacy.to_dict()
    empty['geometry']['delta_levelset'] = 10.
    ed = export_lattice_mesh(exchange, cache, config=empty, phase='B')
    assert ed['resource_id'] is None and ed['bounds_m'] is None and ed['byte_length'] == 0
    assert not any(a['byte_length'] for a in ed['arrays'].values())
    assert exchange._reserved_bytes == 0 and not list(exchange.session_dir.glob('*.bin'))
    cache.clear()
    wire = json.loads((v1 / 'self-check.json').read_text(encoding='utf8'))['cases'][1]['wire']['descriptor']
    metrics = next(p for p in (v1 / 'runs').glob('*/run-*/metrics.json')
                   if load_metrics(p).source_result_id == wire['result_id'])
    job = dict(job_id=wire['job_id'], route='run.full', state='completed',
               outputs=dict(metrics=metrics, result=metrics.with_name('results.h5')))
    before = (cache.hits, cache.misses)
    for field in ('Ts', 'Ta'):
        d = export_surface_mesh(exchange, cache, job_snapshot=job, expected_result_id=wire['result_id'],
                                phase='S', field=field, detail='low')
        assert exchange.release(d['resource_id']) == {'released': True}
    assert (cache.hits, cache.misses) == (before[0] + 1, before[1] + 1)
    for name, code in [('result', 'result.invalid'), ('metrics', 'result.invalid'), ('identity', 'result.identity_mismatch')]:
        broken = exchange.session_dir / 'test-input'
        broken.write_bytes(b'truncated')
        outputs = dict(job['outputs'])
        if name != 'identity':
            outputs[name] = broken
        snapshot = dict(job, outputs=outputs)
        expected = 'wrong-id' if name == 'identity' else wire['result_id']
        for kind in ('field', 'surface'):
            try:
                if kind == 'field':
                    exchange.export_job(snapshot, expected_result_id=expected)
                else:
                    export_surface_mesh(exchange, cache, job_snapshot=snapshot, expected_result_id=expected,
                                        phase='S', field='Ts', detail='low')
            except ProtocolError as exc:
                assert exc.data['code'] == code, exc.data
            else:
                raise AssertionError((name, kind))
            assert exchange._reserved_bytes == 0 and not list(exchange.session_dir.glob('*.bin'))
        broken.unlink()
    d = exchange.export_job(job)
    path = exchange.session_dir / (d['resource_id'] + '.bin')
    with path.open('r+b') as stream:
        stream.truncate(d['byte_length'] - 8)
    assert exchange.release(d['resource_id']) == {'released': True}
    assert exchange._reserved_bytes == 0 and not list(exchange.session_dir.glob('*.bin'))
finally:
    exchange.close()
assert not any((v1 / 'exchange').iterdir())
print(json.dumps(dict(sqlite=sqlite, fixed=fixed, resources_sha256=resources_sha256(), packages=packages, absent=absent, geometry_abi=abi, adjoint_abi=adjoint_abi, mcp_tools=len(mcp_tools), geometry_bytes=cold.nbytes,
                      cold_ms=(mid-start)*1000, hot_ms=(end-mid)*1000, result_cache_hits=1,
                      reserved_bytes=exchange._reserved_bytes,
                      checks=['block.busy', 'mesh.too_large', 'empty', 'repeat release', 'cache clear', 'Ts to Ta',
                              'bad HDF5', 'bad metrics', 'wrong identity', 'truncated block release'])))
